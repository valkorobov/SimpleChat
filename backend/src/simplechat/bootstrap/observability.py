"""Trace HTTP by route template and carry the active parent into transactional outbox writes."""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import Connection, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from simplechat.bootstrap import transcription
from simplechat.bootstrap.transport import Database
from simplechat.shared import telemetry


class HttpTelemetry:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/health":
            await self.app(scope, receive, send)
            return
        internal = scope["path"].startswith("/internal/")
        source = Headers(scope=scope).get("traceparent") if internal else None
        method = scope["method"]
        if method not in {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}:
            method = "_OTHER"
        started, status = time.monotonic(), 500
        with telemetry.span("HTTP", SpanKind.SERVER, source=source or "") as current:

            async def respond(message: Message) -> None:
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message["status"]
                    if current.is_recording():
                        MutableHeaders(scope=message)["X-Trace-Id"] = format(
                            current.get_span_context().trace_id, "032x"
                        )
                await send(message)

            try:
                await self.app(scope, receive, respond)
            finally:
                route = getattr(scope.get("route"), "path", "unmatched")
                if (
                    scope["path"].startswith("/v1/")
                    and route.startswith("/")
                    and not route.startswith("/v1/")
                ):
                    route = "/v1" + route
                attributes: dict[str, str | int] = {
                    "http.request.method": method,
                    "http.route": route,
                    "http.response.status_code": status,
                }
                current.update_name(f"{method} {route}")
                current.set_attributes(attributes)
                if status >= 500:
                    current.set_status(StatusCode.ERROR)
                elapsed = time.monotonic() - started
                telemetry.metrics.http.record(elapsed, attributes)
                if status >= 500 or (not internal and current.is_recording()):
                    telemetry.log(
                        "http.request",
                        {**attributes, "duration_ms": round(elapsed * 1000, 2)},
                        failed=status >= 500,
                    )


def _transaction(connection: Connection) -> None:
    parent = telemetry.parent()
    if parent:
        # SET LOCAL is scoped to the current transaction. Unlike SELECT set_config it
        # can precede SET TRANSACTION ISOLATION LEVEL. Only SDK-formatted hex is used.
        connection.exec_driver_sql(f"SET LOCAL simplechat.traceparent = '{parent}'")


async def _observe(database: Database, service: str) -> None:
    while True:
        try:
            async with database() as session:
                if service in {"identity", "chat", "media"}:
                    total, age = (
                        await session.execute(
                            text("""
                        SELECT count(*), coalesce(extract(epoch from now()-min(created_at)),0)
                        FROM service_outbox WHERE owner=current_user
                    """)
                        )
                    ).one()
                    telemetry.metrics.pending.set(total)
                    telemetry.metrics.oldest.set(max(0.0, float(age)))
                    if service == "chat" and transcription.enabled():
                        total, age = (
                            await session.execute(
                                text("""
                                SELECT count(*), coalesce(extract(epoch from now()-min(created_at)),0)
                                FROM voice_transcriptions WHERE state IN ('queued','running')
                            """)
                            )
                        ).one()
                        telemetry.metrics.transcription_depth.set(total)
                        telemetry.metrics.transcription_age.set(max(0.0, float(age)))
                else:
                    await session.execute(text("SELECT 1"))
                telemetry.metrics.up.set(1)
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            telemetry.metrics.up.set(0)
            telemetry.failure("database", exc)
        await asyncio.sleep(5)


@asynccontextmanager
async def running(
    engine: AsyncEngine | None, database: Database | None, service: str
) -> AsyncIterator[None]:
    with telemetry.exporting(service):
        if engine is None or database is None:
            telemetry.metrics.up.set(1)
            try:
                yield
            finally:
                telemetry.metrics.up.set(0)
            return
        event.listen(engine.sync_engine, "begin", _transaction)
        monitor = asyncio.create_task(_observe(database, service))
        try:
            yield
        finally:
            monitor.cancel()
            with suppress(asyncio.CancelledError):
                await monitor
            event.remove(engine.sync_engine, "begin", _transaction)
            telemetry.metrics.up.set(0)
