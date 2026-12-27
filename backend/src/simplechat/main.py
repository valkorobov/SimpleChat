import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import UUID

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.base import RequestResponseEndpoint

from simplechat.bootstrap import (
    dead_letters,
    directory,
    observability,
    push_queries,
    realtime,
    transport,
)
from simplechat.bootstrap import media as media_process
from simplechat.bootstrap import notifications as push
from simplechat.bootstrap.limits import RateLimited, RequestLimits
from simplechat.bootstrap.maintenance import _purge, _purge_journal
from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import Settings
from simplechat.conversations.api import http as conversations
from simplechat.conversations.api.http import groups
from simplechat.conversations.application.use_cases import ConversationService
from simplechat.conversations.application.use_cases.groups import GroupService
from simplechat.identity.api import http as identity
from simplechat.identity.api.http import approvals, recovery, security, sessions
from simplechat.identity.application.use_cases import AccountService
from simplechat.identity.application.use_cases.approvals import ApprovalService
from simplechat.identity.application.use_cases.factors import FactorService
from simplechat.identity.application.use_cases.recovery import RecoveryService
from simplechat.identity.application.use_cases.security import SecurityService
from simplechat.identity.application.use_cases.sessions import SessionService
from simplechat.identity.domain.sessions import Session
from simplechat.identity.infrastructure.persistence.security import SqlSecurityStore
from simplechat.media.api import http as media
from simplechat.media.application.use_cases import MediaService
from simplechat.media.infrastructure.storage import Storage
from simplechat.messaging.api import http as messaging
from simplechat.messaging.application.use_cases import MessagingService
from simplechat.notifications.api import http as notifications
from simplechat.notifications.application.use_cases import NotificationService
from simplechat.notifications.infrastructure.apns import APNs
from simplechat.shared.errors import AppError


def create_service() -> FastAPI:
    """Compose entry point. An absent or misspelled role must not expose every API."""
    return create_app(Settings.from_env(os.environ["SIMPLECHAT_SERVICE"]))


async def _verify_database(database: transport.Database, service: str) -> None:
    async with database() as session:
        binding = (
            await session.execute(
                text(
                    "SELECT current_user,current_database(),current_setting('simplechat.service', true)"
                )
            )
        ).one()
        if tuple(binding) != ("sc_" + service, service + "_db", service):
            raise RuntimeError("Database login does not match SIMPLECHAT_SERVICE")


def create_app(config: Settings) -> FastAPI:
    service = config.service
    observe = bool(os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))
    engine = create_async_engine(config.database_url, pool_pre_ping=True, hide_parameters=True)
    database = async_sessionmaker(engine, expire_on_commit=False)
    storage = Storage.from_env() if service in {"chat", "media"} else None
    apns = APNs.from_env() if service == "notifications" else None
    limits = RequestLimits(failure_threshold=config.failed_logins, social_limit=config.social_limit)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(engine.dispose)
            if observe:
                await stack.enter_async_context(observability.running(engine, database, service))
            await _verify_database(database, service)
            if service != "media":
                await stack.enter_async_context(transport.http_pool())
            if service != "identity":
                dead_letters.key_from_env()
            if service == "realtime":
                await stack.enter_async_context(realtime_lifespan)
            if service == "notifications":
                await stack.enter_async_context(push.running(database, apns, config.push_key))
            async with asyncio.TaskGroup() as group:
                workers: list[asyncio.Task[None]] = []
                if service in {"identity", "chat", "media"}:
                    workers.append(group.create_task(transport.publish(database)))
                if service in {"identity", "chat"}:
                    workers.append(group.create_task(_purge(database, service)))
                if service == "identity":
                    workers.append(group.create_task(_purge_journal(database, SqlSecurityStore)))
                if service == "chat":
                    workers.append(group.create_task(_purge_journal(database)))
                    workers.append(group.create_task(media_process.run_chat(database)))
                    workers.append(
                        group.create_task(
                            transport.consume_once(
                                database,
                                "chat.profiles.v1",
                                ["identity.events.v1"],
                                directory.project,
                            )
                        )
                    )
                if service == "media":
                    if not storage:
                        raise ValueError("Media requires S3")
                    workers.append(group.create_task(media_process.run_media(database, storage)))
                try:
                    yield
                finally:
                    for task in workers:
                        task.cancel()

    app = FastAPI(title="SimpleChat", version="0.1.0", lifespan=lifespan)

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        async with database() as session:
            await session.execute(text("SELECT 1"))
        return {"service": service}

    async def association() -> dict[str, dict[str, list[str]]]:
        apps = [config.apple_app_id] if config.apple_app_id else []
        return {"webcredentials": {"apps": apps}}

    if service == "identity":
        app.add_api_route(
            "/.well-known/apple-app-site-association", association, include_in_schema=False
        )

    @app.middleware("http")
    async def private_responses(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response: Response
        try:
            limits.check_peer(
                request.method, request.scope["path"], request.client.host if request.client else ""
            )
        except RateLimited as error:
            response = await app_error(request, error)
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(AppError)
    async def app_error(_: Request, error: AppError) -> JSONResponse:
        response = JSONResponse({"code": error.code}, status_code=error.status)
        if error.status == 429:
            wait = error.retry_after if isinstance(error, RateLimited) else 1
            response.headers["Retry-After"] = str(wait)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, error: RequestValidationError) -> JSONResponse:
        # FastAPI's default response includes the rejected input, including secrets.
        return JSONResponse({"code": "invalid_request"}, status_code=422)

    async def graph() -> AsyncIterator[Services]:
        async with database() as session:
            yield Services(session, config, storage, apns)

    async def get_notifications(services: Services = Depends(graph)) -> NotificationService:
        return services.notifications

    async def get_accounts(services: Services = Depends(graph)) -> AccountService:
        return services.accounts

    async def get_sessions(services: Services = Depends(graph)) -> SessionService:
        return services.sessions

    async def get_factors(services: Services = Depends(graph)) -> FactorService:
        return services.factors

    async def get_approvals(services: Services = Depends(graph)) -> ApprovalService:
        return services.approvals

    async def get_recovery(services: Services = Depends(graph)) -> RecoveryService:
        return services.recovery

    async def get_security(services: Services = Depends(graph)) -> SecurityService:
        return services.security

    async def get_conversations(services: Services = Depends(graph)) -> ConversationService:
        return services.conversations

    async def get_media(services: Services = Depends(graph)) -> MediaService:
        return services.media

    async def get_groups(services: Services = Depends(graph)) -> GroupService:
        return services.groups

    async def get_messaging(services: Services = Depends(graph)) -> MessagingService:
        return services.messaging

    async def remote_sessions() -> directory.RemoteSessions:
        return directory.RemoteSessions()

    resolver = get_sessions if service == "identity" else remote_sessions
    current = sessions.make_current(resolver, config.web_origin)
    passive = sessions.make_current(resolver, config.web_origin, allow_activity=False)

    async def actor(request: Request, session: Session = Depends(current)) -> UUID:
        limits.check_account(request.scope["path"], session.account_id)
        return session.account_id

    public = []
    internal = []
    if service == "identity":
        public.extend(
            [
                sessions.make_router(
                    get_accounts,
                    get_factors,
                    get_sessions,
                    current,
                    config.web_origin,
                    limits.failed,
                ),
                security.make_router(get_security, current),
                approvals.make_router(get_approvals, current, config.web_origin),
                recovery.make_router(get_recovery, current, config.web_origin, limits.check_social),
                identity.make_router(get_accounts, actor),
            ]
        )
        internal.extend(
            [
                directory.router(graph),
                realtime.identity_router(graph),
                push_queries.identity_router(database),
            ]
        )
    elif service == "chat":
        public.extend(
            [
                conversations.make_router(get_conversations, actor),
                media.make_router(
                    get_media, actor, sessions.make_viewer(resolver, config.web_origin)
                ),
                groups.make_router(get_groups, actor),
                messaging.make_router(get_messaging, actor),
                messaging.actions_router(get_messaging, actor),
            ]
        )
        internal.extend([realtime.chat_router(graph), push_queries.chat_router(database)])
    elif service == "notifications":
        public.append(notifications.make_router(get_notifications, current))
    elif service == "realtime":
        realtime_lifespan = realtime.install(
            app, database, passive, config.web_origin, config.redis_url
        )

    for router in public:
        app.include_router(router, prefix="/v1")
    for router in internal:
        app.include_router(
            router, dependencies=[Depends(transport.internal_auth)], include_in_schema=False
        )
    if observe:
        app.add_middleware(observability.HttpTelemetry)
    return app
