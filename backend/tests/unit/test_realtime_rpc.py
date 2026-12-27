import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import async_sessionmaker

import simplechat.bootstrap.realtime as realtime
from simplechat.bootstrap import presence, transport
from simplechat.identity.domain.sessions import Session
from simplechat.shared.errors import AppError
from simplechat.sync.application.ports.outbound import Grant, ResyncRequired
from simplechat.sync.domain import ChatChange, UserChange
from simplechat.sync.infrastructure.redis_runtime import RedisRuntime


def _app() -> FastAPI:
    app = FastAPI()

    @app.exception_handler(AppError)
    async def errors(_: Request, error: AppError) -> JSONResponse:
        return JSONResponse({"code": error.code}, status_code=error.status)

    return app


async def test_remote_active_sessions_readers_and_peers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMPLECHAT_PRESENCE_RPC_KEY", "p" * 64)
    token = "x" * 32
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", token)
    current, other = Grant(uuid4(), uuid4(), 3), Grant(uuid4(), uuid4(), 1)
    stale = Grant(current.account_id, current.session_id, 2)
    chat_id = uuid4()
    sessions = AsyncMock()
    sessions.consume.return_value = current
    sessions.active_batch.return_value = {(current.account_id, current.session_id, 3)}
    conversations = AsyncMock()
    conversations.readers.return_value = {current.account_id}
    conversations.presence_peers.return_value = {chat_id: other.account_id}

    async def graph() -> SimpleNamespace:
        return SimpleNamespace(
            sessions=sessions,
            conversations=conversations,
            uow=SimpleNamespace(transaction=lambda *, snapshot: nullcontext()),
        )

    app = _app()
    for router in (realtime.chat_router, realtime.identity_router):
        app.include_router(router(graph), dependencies=[Depends(transport.internal_auth)])
    async with AsyncClient(transport=ASGITransport(app=app)) as client:
        denied = await client.post("http://identity/internal/realtime/active", json={"ids": []})
        assert denied.status_code == 403
        client.headers.update({"X-Internal-Token": token})
        monkeypatch.setattr(transport, "_http", client)
        access = realtime.RemoteAccess()
        assert await access.consume("ticket", True) == current
        assert await access.consume("native", False) == current
        assert sessions.consume.await_args_list == [call("ticket", "web"), call("native", "ios")]

        assert await asyncio.gather(
            *(access.active(grant) for grant in (current, stale, other))
        ) == [True, False, False]
        sessions.active_batch.assert_awaited_once_with({current.session_id, other.session_id})
        membership = await asyncio.gather(
            access.member(current, chat_id), access.member(other, chat_id)
        )
        assert list(membership) == [True, False]
        conversations.readers.assert_awaited_once_with(chat_id)
        assert await presence.RemoteContacts().presence_peers(current.account_id) == {
            chat_id: other.account_id
        }
        conversations.presence_peers.assert_awaited_once_with(current.account_id)

        # A later event must check membership and session generation again.
        conversations.readers.return_value = set()
        sessions.active_batch.return_value = set()
        assert not await access.member(current, chat_id)
        assert not await access.active(current)
        sessions.consume.side_effect = AppError("invalid_ticket", 401)
        with pytest.raises(AppError, match="invalid_ticket"):
            await access.consume("expired", False)


async def test_remote_outage_or_malformed_grant_requires_resync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post = AsyncMock(side_effect=AppError("service_unavailable", 503))
    monkeypatch.setattr(realtime, "post", post)
    access = realtime.RemoteAccess()
    grant = Grant(uuid4(), uuid4(), 2)
    with pytest.raises(ResyncRequired):
        await access.consume("secret", True)
    with pytest.raises(ResyncRequired):
        await access.active(grant)
    with pytest.raises(ResyncRequired):
        await access.member(grant, uuid4())
    post.side_effect = None
    post.return_value = {"id": 42}
    with pytest.raises(ResyncRequired):
        await access.consume("secret", True)


async def test_presence_preserves_authentication_failure() -> None:
    async def passive() -> Session:
        raise AppError("unauthorized", 401)

    app = _app()
    presence.install(app, async_sessionmaker(), passive, "redis://redis")
    async with AsyncClient(transport=ASGITransport(app=app)) as client:
        response = await client.get("https://chat.test/v1/presence")
        assert response.status_code == 401
        assert response.json() == {"code": "unauthorized"}


async def test_relay_sends_only_hints_and_propagates_publish_failure() -> None:
    redis = AsyncMock()
    target = RedisRuntime(redis, "hints")
    chat_id, account = uuid4(), uuid4()
    now = datetime.now(UTC)
    event = transport.Event(
        uuid4(), "chat.events.v1", chat_id, "chat.changed", {"seq": 22, "kind": "created"}, now
    )
    await realtime.forward(target, event)
    await realtime.forward(
        target, transport.Event(uuid4(), "identity.events.v1", account, "profile.changed", {}, now)
    )
    redis.publish.assert_awaited_once_with("hints", f"{chat_id}:22")
    await realtime.forward(
        target, transport.Event(uuid4(), "chat.events.v1", account, "user.changed", {}, now)
    )
    redis.publish.assert_awaited_with("hints", f"user:{account}")
    redis.publish.side_effect = RedisError()
    with pytest.raises(RedisError):
        await realtime.forward(target, event)


async def test_unexpected_resubscription_forces_socket_resync() -> None:
    frames: asyncio.Queue[dict[str, str]] = asyncio.Queue()
    frames.put_nowait({"type": "subscribe"})
    redis = MagicMock()
    bus = redis.pubsub.return_value.__aenter__.return_value
    bus.subscribe = AsyncMock()
    bus.get_message = lambda *, timeout: frames.get()
    runtime = RedisRuntime(redis)
    chat, account = uuid4(), uuid4()
    async with asyncio.timeout(2):
        try:
            await runtime.start()
            with runtime.subscribe(account) as stream:
                frames.put_nowait({"type": "message", "data": f"user:{uuid4()}"})
                frames.put_nowait({"type": "message", "data": f"user:{account}"})
                frames.put_nowait({"type": "message", "data": f"{chat}:5"})
                assert await stream.get() == UserChange(account)
                assert await stream.get() == ChatChange(chat, 5)
                frames.put_nowait({"type": "subscribe"})
                with pytest.raises(ResyncRequired):
                    await stream.get()
            with pytest.raises(ResyncRequired), runtime.subscribe(account):
                pytest.fail("No subscription is valid before reconnect")
        finally:
            await runtime.stop()


async def test_presence_private_api_requires_own_credential_and_bounded_renewals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simplechat.presence.api.http import internal_router

    shared, key = "a" * 32, "b" * 32
    monkeypatch.setenv("SIMPLECHAT_INTERNAL_TOKEN", shared)
    monkeypatch.setenv("SIMPLECHAT_HEARTBEAT_RPC_KEY", key)
    service = AsyncMock()
    account, sid, stale = uuid4(), uuid4(), uuid4()
    service.connect.return_value = True
    service.renew.return_value = {sid}
    app = _app()
    app.include_router(
        internal_router(lambda: service), dependencies=[Depends(transport.internal_auth)]
    )
    assert app.openapi()["paths"] == {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://presence") as client:
        monkeypatch.setattr(transport, "_presence_http", client)
        path = "/internal/presence/renew"
        for headers in ({}, {"x-internal-token": shared}):
            denied = await client.post(path, headers=headers, json={"ids": [str(sid)]})
            assert denied.status_code == 403
        for ids in ([], [str(sid)] * 501):
            rejected = await client.post(path, headers={"x-internal-token": key}, json={"ids": ids})
            assert rejected.status_code == 422
        service.renew.assert_not_awaited()

        access = realtime.RemotePresence()
        assert await access.connect(account, sid)
        sent_account, sent_sid, confirmed = service.connect.await_args.args
        assert (sent_account, sent_sid) == (account, sid) and confirmed.tzinfo
        assert await access.renew({sid, stale}) == {sid}
        service.renew.assert_awaited_once_with({sid, stale})
        await access.disconnect(sid, lost=True)
        service.disconnect.assert_awaited_once_with(sid, lost=True)


async def test_presence_outage_keeps_pings_and_a_missing_pong_still_closes_the_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simplechat.sync.application.use_cases import presence as heartbeat

    now = 0.0
    monkeypatch.setattr(heartbeat, "monotonic", lambda: now)
    post = AsyncMock(side_effect=AppError("service_unavailable", 503))
    monkeypatch.setattr(realtime, "post", post)
    access = realtime.RemotePresence()
    actor = uuid4()
    pulse = heartbeat.Heartbeat(heartbeat.Renewals(access))
    async with pulse.online(actor):
        assert post.await_count == 1
        now += heartbeat.PING_INTERVAL
        assert await pulse.ping_due()
        post.side_effect = None
        post.return_value = True
        assert not await pulse.ping_due()
        assert post.await_count == 1
        pulse.pong()
        assert not await pulse.ping_due()
        await asyncio.sleep(0)
        assert post.await_count == 2
        assert post.await_args.args[1] == "/internal/presence/connect"
        now += heartbeat.PING_INTERVAL
        assert await pulse.ping_due()
        now += heartbeat.PING_INTERVAL
        with pytest.raises(ResyncRequired):
            await pulse.ping_due()
    assert post.await_args.args[1] == "/internal/presence/disconnect"
    assert post.await_args.args[2]["lost"] is True


async def test_presence_queue_is_bounded_even_when_the_http_pool_stalls(monkeypatch) -> None:
    waiting = asyncio.Event()
    release = asyncio.Event()
    started = 0

    async def stalled(service, path, body):
        nonlocal started
        started += 1
        if started == 512:
            waiting.set()
        await release.wait()
        return True

    monkeypatch.setattr(realtime, "post", stalled)
    access = realtime.RemotePresence()
    actor = uuid4()
    async with asyncio.timeout(1), asyncio.TaskGroup() as jobs:
        for _ in range(512):
            jobs.create_task(access.connect(actor, uuid4()))
        await waiting.wait()
        assert not await access.connect(actor, uuid4())
        assert started == 512
        release.set()
    assert await access.connect(actor, uuid4())
