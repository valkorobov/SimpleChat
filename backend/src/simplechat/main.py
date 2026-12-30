import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import UUID

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from simplechat.bootstrap import (
    dead_letters,
    directory,
    files,
    inbox,
    inbox_metrics,
    observability,
    presence,
    profile,
    push_queries,
    realtime,
    transport,
)
from simplechat.bootstrap.call_health import Availability, CallHealth
from simplechat.bootstrap.limits import RateLimited, RequestLimits, SendAdmission
from simplechat.bootstrap.services import Services
from simplechat.bootstrap.settings import DATABASES, Settings
from simplechat.conversations.application.use_cases import ConversationService
from simplechat.conversations.application.use_cases.groups import GroupService
from simplechat.identity.api.http import approvals, recovery, security, sessions
from simplechat.identity.application.use_cases import AccountService
from simplechat.identity.application.use_cases.approvals import ApprovalService
from simplechat.identity.application.use_cases.factors import FactorService
from simplechat.identity.application.use_cases.recovery import RecoveryService
from simplechat.identity.application.use_cases.security import SecurityService
from simplechat.identity.application.use_cases.sessions import SessionService
from simplechat.identity.domain.sessions import Session
from simplechat.media.application.use_cases import MediaService
from simplechat.messaging.application.use_cases import MessagingService
from simplechat.notifications.application.use_cases import NotificationService
from simplechat.shared.errors import AppError


def _error_response(error: AppError) -> JSONResponse:
    response = JSONResponse({"code": error.code}, status_code=error.status)
    if error.status == 429:
        wait = error.retry_after if isinstance(error, RateLimited) else 1
        response.headers["Retry-After"] = str(wait)
    return response


class PrivateResponses:
    """Apply admission and privacy headers without buffering or relaying response bodies."""

    def __init__(self, app: ASGIApp, limits: RequestLimits) -> None:
        self.app = app
        self.limits = limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def respond(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["X-Content-Type-Options"] = "nosniff"
            await send(message)

        peer = scope.get("client")
        try:
            self.limits.check_peer(scope["method"], scope["path"], peer[0] if peer else "")
        except RateLimited as error:
            await _error_response(error)(scope, receive, respond)
        else:
            await self.app(scope, receive, respond)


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
        expected = (
            ("sc_chat_read", "chat_db", "chat-read")
            if service == "chat-read"
            else ("sc_" + service, service + "_db", service)
        )
        if tuple(binding) != expected:
            raise RuntimeError("Database login does not match SIMPLECHAT_SERVICE")
        if service == "chat-read":
            from simplechat.bootstrap.databases import CHAT_READ_GRANTS_SQL

            if not await session.scalar(text(CHAT_READ_GRANTS_SQL)):
                raise RuntimeError("Unexpected Chat Read database grants")


def create_app(config: Settings) -> FastAPI:
    service = config.service
    observe = bool(os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))
    owner = DATABASES[service]
    engine = (
        # Two Chat processes and Chat + Chat Read both allow up to 30 connections.
        create_async_engine(
            config.database_url,
            pool_pre_ping=True,
            hide_parameters=True,
            pool_size=5,
            max_overflow=10,
        )
        if owner
        else None
    )
    database = async_sessionmaker(engine, expire_on_commit=False) if engine is not None else None
    storage = None
    if service in {"chat", "media"}:
        from simplechat.media.infrastructure.storage import Storage

        storage = Storage.from_env()
    apns = None
    web_push = None
    if service == "notifications":
        from simplechat.bootstrap import group_push
        from simplechat.bootstrap import notifications as push
        from simplechat.bootstrap.call_activities import CallActivities
        from simplechat.bootstrap.web_calls import WebInvitations
        from simplechat.notifications.api import http as notifications
        from simplechat.notifications.infrastructure.apns import APNs
        from simplechat.notifications.infrastructure.webpush import WebPush

        apns = APNs.from_env()
        web_push = WebPush.from_env()
    limits = RequestLimits(failure_threshold=config.failed_logins, social_limit=config.social_limit)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            if engine is not None:
                stack.push_async_callback(engine.dispose)
                if inbox_metrics.enabled:
                    await stack.enter_async_context(inbox_metrics.running(engine))
            if observe:
                await stack.enter_async_context(observability.running(engine, database, service))
            if service != "media":
                await stack.enter_async_context(transport.http_pool())
            if any(name == service for name, _ in dead_letters.OWNERS.values()):
                dead_letters.key_from_env()
            if owner is not None:
                assert database is not None
                await _verify_database(database, service if service == "chat-read" else owner)
            if service in {"realtime", "presence"}:
                await stack.enter_async_context(socket_lifespan)
            if service == "realtime":
                await stack.enter_async_context(availability.running())
            if service == "calls":
                await stack.enter_async_context(call_runtime.running())
            if database is None or service == "chat-read":
                yield
                return
            if service == "profile":
                await stack.enter_async_context(profile.running(database))
            if service == "inbox":
                await stack.enter_async_context(inbox.running(database, preview_cache))
            if service == "notifications":
                await stack.enter_async_context(
                    push.running(database, apns, config.push_key, web_push)
                )
                stack.push_async_callback(web_invitations.close)
                stack.push_async_callback(call_activities.close)
            async with asyncio.TaskGroup() as group:
                workers: list[asyncio.Task[None]] = []
                if service in {"identity", "chat", "media"}:
                    workers.append(group.create_task(transport.publish(database)))
                if service in {"identity", "chat"}:
                    from simplechat.bootstrap.maintenance import _purge, _purge_journal

                    workers.append(group.create_task(_purge(database, service)))
                if service == "identity":
                    from simplechat.identity.infrastructure.persistence.security import (
                        SqlSecurityStore,
                    )

                    workers.append(group.create_task(_purge_journal(database, SqlSecurityStore)))
                if service in {"chat", "media"}:
                    from simplechat.bootstrap import media as media_process

                if service == "chat":
                    workers.append(group.create_task(_purge_journal(database)))
                    workers.append(group.create_task(media_process.run_chat(database)))
                    workers.append(group.create_task(directory.run(database)))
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
    async def health() -> dict[str, str] | CallHealth:
        if service == "calls":
            return await call_runtime.health()
        if database is not None and service not in {"profile", "inbox"}:
            async with database() as session:
                await session.execute(text("SELECT 1"))
        if service == "realtime" and not app.state.runtime.available:
            raise AppError("realtime_unavailable", 503)
        if service == "presence":
            try:
                await app.state.redis.ping()
            except (RedisError, OSError, TimeoutError):
                raise AppError("presence_unavailable", 503) from None
        return {"service": service}

    async def association() -> dict[str, object]:
        apps = [config.apple_app_id] if config.apple_app_id else []
        return {
            "webcredentials": {"apps": apps},
            "applinks": {
                "details": [
                    {"appID": app, "paths": ["/@*", "/invite/*", "/call/*"]} for app in apps
                ]
            },
        }

    if service == "identity":
        app.add_api_route(
            "/.well-known/apple-app-site-association", association, include_in_schema=False
        )

    app.add_middleware(PrivateResponses, limits=limits)

    @app.exception_handler(AppError)
    async def app_error(_: Request, error: AppError) -> JSONResponse:
        return _error_response(error)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, error: RequestValidationError) -> JSONResponse:
        # FastAPI's default response includes the rejected input, including secrets.
        return JSONResponse({"code": "invalid_request"}, status_code=422)

    async def graph() -> AsyncIterator[Services]:
        assert database is not None
        async with database() as session:
            yield Services(session, config, storage, apns, web_push)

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
        from simplechat.bootstrap import call_queries
        from simplechat.identity.api import http as identity

        assert database is not None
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
                identity.make_router(get_accounts, actor, include_profiles=config.legacy_profiles),
                identity.editor_router(get_accounts, actor, passive),
                identity.management_router(get_accounts, actor, passive),
            ]
        )
        internal.extend(
            [
                directory.router(graph),
                profile.identity_router(graph),
                realtime.identity_router(graph),
                call_queries.identity_router(database),
                push_queries.identity_router(database),
            ]
        )
    elif service == "chat":
        from simplechat.bootstrap import call_queries
        from simplechat.conversations.api import http as conversations
        from simplechat.conversations.api.http import groups
        from simplechat.media.api import http as media
        from simplechat.messaging.api import http as messaging

        assert database is not None
        capacity = config.chat_send_concurrency
        admission = SendAdmission(capacity).enter if capacity else None
        public.extend(
            [
                conversations.make_router(
                    get_conversations, actor, include_list=config.legacy_list
                ),
                media.make_router(get_media, actor),
                groups.make_router(get_groups, actor),
                messaging.make_router(get_messaging, actor, admit_send=admission),
                messaging.read_router(get_messaging, actor),
                messaging.actions_router(get_messaging, actor),
            ]
        )
        if config.legacy_files:
            from simplechat.file_delivery import api as delivery
            from simplechat.file_delivery.application import Resolve

            async def local_files(media_service: MediaService = Depends(get_media)) -> Resolve:
                return files.local_resolver(media_service)

            viewer = sessions.make_viewer(resolver, config.web_origin)
            public.append(delivery.make_router(storage, local_files, actor, viewer))
        internal.extend(
            [
                realtime.chat_router(graph),
                call_queries.chat_router(database),
                push_queries.chat_router(database),
                files.chat_router(get_media),
                inbox.chat_router(graph),
            ]
        )
    elif service == "chat-read":
        from simplechat.messaging.api import http as messaging

        public.append(messaging.read_router(get_messaging, actor))
        internal.append(inbox.chat_router(graph))
    elif service == "profile":
        assert database is not None
        public.append(profile.router(database, actor))
    elif service == "inbox":
        from simplechat.inbox.infrastructure.integrations import PreviewCache

        assert database is not None
        mode = os.getenv("SIMPLECHAT_INBOX_SNAPSHOT", "v1")
        if mode not in {"v1", "v2", "v2-preview"}:
            raise ValueError("Invalid SIMPLECHAT_INBOX_SNAPSHOT")
        snapshot_owner = os.getenv("SIMPLECHAT_INBOX_SNAPSHOT_OWNER", "chat")
        if snapshot_owner not in {"chat", "chat-read"}:
            raise ValueError("Invalid SIMPLECHAT_INBOX_SNAPSHOT_OWNER")
        preview_cache = PreviewCache() if mode == "v2-preview" else None
        public.append(inbox.router(database, actor, mode != "v1", preview_cache, snapshot_owner))
    elif service == "notifications":
        assert database is not None
        call_activities = CallActivities(database, apns, config.push_key)
        public.append(call_activities.public(passive))
        internal.append(call_activities.router)
        web_invitations = WebInvitations(database, web_push, config.push_key)
        internal.append(web_invitations.router)
        internal.append(
            group_push.router(database, web_push, apns, config.push_key, web_invitations.pending)
        )
        internal.append(push.voip_router(database, apns, config.push_key))
        public.append(notifications.make_router(get_notifications, passive))
    elif service == "realtime":
        from simplechat.calls.infrastructure.config import CallPilot

        availability = Availability(CallPilot.load())
        socket_lifespan = realtime.install(
            app,
            config.web_origin,
            config.redis_url,
            calls=availability.supports,
            video=availability.supports_video,
        )
    elif service == "calls":
        from simplechat.bootstrap import calls, group_api, group_push
        from simplechat.bootstrap.call_runtime import CallRuntime

        call_runtime = CallRuntime(config.redis_url)
        app.state.calls = call_runtime
        public.append(group_api.public(call_runtime.groups, current, config.web_origin))
        app.include_router(group_api.private(call_runtime.groups))
        internal.append(group_push.verifier(call_runtime.groups))
        public.append(calls.router(call_runtime.service, current, config.web_origin, passive))
        internal.append(calls.web_push_router(call_runtime.service))

        @app.exception_handler(RedisError)
        async def redis_unavailable(request: Request, error: RedisError) -> JSONResponse:
            return await app_error(request, AppError("realtime_unavailable", 503))
    elif service == "presence":
        assert database is not None
        socket_lifespan = presence.install(app, database, passive, config.redis_url)

    for router in public:
        app.include_router(router, prefix="/v1")
    for router in internal:
        app.include_router(
            router, dependencies=[Depends(transport.internal_auth)], include_in_schema=False
        )
    if observe:
        app.add_middleware(observability.HttpTelemetry)
    if inbox_metrics.enabled:
        app.add_middleware(inbox_metrics.ListTiming)
    return app
