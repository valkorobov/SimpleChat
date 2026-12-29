import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock, call, create_autospec
from uuid import UUID

import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap.journal import ServiceJournal
from simplechat.shared.errors import AppError
from simplechat.sync.api.http import make_router
from simplechat.sync.application.ports.outbound import Grant, ResyncRequired, SocketAccess
from simplechat.sync.application.use_cases import WatchChanges
from simplechat.sync.domain import CallChange, Change, ChatChange, PresenceChange, UserChange
from simplechat.sync.infrastructure.notifications import CHANNEL, encode
from simplechat.sync.infrastructure.redis_runtime import RedisRuntime
from simplechat.sync.infrastructure.runtime import ChangeBuffer
from tests.socket_client import web_socket

CHAT = UUID(int=1)
OTHER = UUID(int=2)
GRANT = Grant(UUID(int=3), UUID(int=4), 1)
ORIGIN = "https://localhost"


class Source:
    def __init__(self) -> None:
        self.buffer = ChangeBuffer()
        self.connected = False

    @contextmanager
    def subscribe(self, account_id: UUID) -> Iterator[ChangeBuffer]:
        assert account_id == GRANT.account_id
        self.connected = True
        try:
            yield self.buffer
        finally:
            self.connected = False


async def test_append_uses_callers_transaction_to_queue_the_change() -> None:
    session = create_autospec(AsyncSession, instance=True)
    journal = ServiceJournal(session, "chat")
    session.in_transaction.return_value = False
    with pytest.raises(RuntimeError):
        await journal.append(CHAT, 7, "message.created", OTHER)
    session.execute.assert_not_awaited()
    session.in_transaction.return_value = True
    await journal.append(CHAT, 7, "message.created", OTHER)
    session.execute.assert_awaited_once()
    statement, params = session.execute.await_args.args
    assert statement.table.name == "service_outbox"
    assert statement.compile().params["kind"] == "chat.changed"
    assert params == {
        "event_topic": "chat.events.v1",
        "chat": CHAT,
        "position": 7,
        "event_kind": "message.created",
        "entity": OTHER,
        "action": None,
        "subject": None,
        "hint": {"seq": 7, "kind": "message.created", "entity_id": str(OTHER)},
    }
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


async def test_user_change_requires_transaction_and_never_appends_a_chat_event() -> None:
    session = create_autospec(AsyncSession, instance=True)
    journal = ServiceJournal(session, "chat")
    session.in_transaction.return_value = False
    with pytest.raises(RuntimeError):
        await journal.user_changed(GRANT.account_id)
    session.execute.assert_not_awaited()

    session.in_transaction.return_value = True
    await journal.user_changed(GRANT.account_id)
    session.execute.assert_awaited_once()
    statement, params = session.execute.await_args.args
    assert statement.table.name == "service_outbox"
    assert params == [
        {"topic": "chat.events.v1", "key": GRANT.account_id, "kind": "user.changed", "payload": {}}
    ]
    session.add.assert_not_called()
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


async def test_buffer_coalesces_by_maximum_and_interrupts_slow_client() -> None:
    buffer = ChangeBuffer()
    for seq in [3, 10, 4, 10]:
        buffer.put(ChatChange(CHAT, seq))
    assert await buffer.get() == ChatChange(CHAT, 10)
    for i in range(257):
        buffer.put(ChatChange(UUID(int=i), 1))
    with pytest.raises(ResyncRequired):
        await buffer.get()


async def test_personal_hints_coalesce_separately_from_chat_with_same_uuid() -> None:
    buffer = ChangeBuffer()
    for seq in range(1, 301):
        buffer.put(UserChange(CHAT))
        buffer.put(PresenceChange(CHAT))
        buffer.put(ChatChange(CHAT, seq))
    buffer.put(UserChange(OTHER))
    assert await buffer.get() == UserChange(CHAT)
    assert await buffer.get() == PresenceChange(CHAT)
    assert await buffer.get() == ChatChange(CHAT, 300)
    assert await buffer.get() == UserChange(OTHER)
    buffer.put(UserChange(CHAT))
    assert await buffer.get() == UserChange(CHAT)


@pytest.mark.parametrize(
    "change",
    [
        ChatChange(CHAT, 1),
        UserChange(GRANT.account_id),
        PresenceChange(GRANT.account_id),
        CallChange(GRANT.account_id),
    ],
)
async def test_revoked_session_receives_no_further_signal(change: Change) -> None:
    source = Source()
    access = create_autospec(SocketAccess, instance=True)
    access.consume.return_value = GRANT
    access.active.side_effect = [True, False]
    stream = WatchChanges(source, access).stream("test-ticket", False)
    assert await anext(stream) is None
    assert source.connected
    source.buffer.put(change)
    with pytest.raises(AppError, match="session_expired"):
        await anext(stream)
    assert not source.connected
    access.member.assert_not_called()


async def test_websocket_filters_nonmembers_and_sends_only_decimal_cursor() -> None:
    source = Source()
    source.buffer.put(ChatChange(OTHER, 5))
    source.buffer.put(ChatChange(CHAT, 9007199254740993))
    access = create_autospec(SocketAccess, instance=True)
    access.consume.return_value = GRANT
    access.active.return_value = True
    access.member.side_effect = [False, True]
    app = FastAPI()
    app.include_router(make_router(source, access, ORIGIN))

    async with web_socket(app, "test-ticket", path="/events", headers={"origin": ORIGIN}) as events:
        assert json.loads((await events.get())["text"]) == {"v": 1, "type": "ready"}
        assert json.loads((await events.get())["text"]) == {
            "v": 1,
            "type": "chat.changed",
            "chat_id": str(CHAT),
            "last_event_seq": "9007199254740993",
        }
    access.consume.assert_awaited_once_with("test-ticket", True)
    assert access.member.await_args_list == [call(GRANT, OTHER), call(GRANT, CHAT)]
    assert not source.connected


@pytest.mark.parametrize("requested,eligible", [(True, True), (True, False), (False, True)])
@pytest.mark.parametrize("video,pilot", [(True, True), (True, False), (False, True)])
async def test_call_hint_requires_private_subscription_and_pilot_access(
    requested: bool,
    eligible: bool,
    video: bool,
    pilot: bool,
) -> None:
    source = Source()
    access = create_autospec(SocketAccess, instance=True)
    access.consume.return_value = GRANT
    access.active.return_value = True
    app = FastAPI()
    allowed = GRANT.account_id if eligible else OTHER
    app.include_router(
        make_router(
            source,
            access,
            ORIGIN,
            calls=lambda uid: uid == allowed,
            video=lambda uid: pilot and uid == GRANT.account_id,
        )
    )
    async with web_socket(
        app, "test-ticket", path="/events", calls=requested, video=video
    ) as events:
        ready = json.loads((await events.get())["text"])
        enabled = requested and eligible
        assert ready == {
            "v": 1,
            "type": "ready",
            **({"calls": True} if enabled else {}),
            **({"video": True} if enabled and video and pilot else {}),
        }
        for uid in (OTHER, GRANT.account_id):
            source.buffer.put(CallChange(uid))
        source.buffer.put(UserChange(GRANT.account_id))
        if enabled:
            assert json.loads((await events.get())["text"]) == {"v": 1, "type": "call.changed"}
        assert json.loads((await events.get())["text"]) == {"v": 1, "type": "user.changed"}
    access.member.assert_not_called()


async def test_personal_hint_is_private_and_contains_no_id_position_or_chat() -> None:
    source = Source()
    # Even if the source misroutes a private notification, the use case must drop it.
    source.buffer.put(UserChange(OTHER))
    source.buffer.put(ChatChange(CHAT, 42))
    source.buffer.put(UserChange(GRANT.account_id))
    access = create_autospec(SocketAccess, instance=True)
    access.consume.return_value = GRANT
    access.active.return_value = True
    access.member.return_value = True
    app = FastAPI()
    app.include_router(make_router(source, access, ORIGIN))

    async with web_socket(app, "test-ticket", path="/events", headers={"origin": ORIGIN}) as events:
        assert json.loads((await events.get())["text"]) == {"v": 1, "type": "ready"}
        assert json.loads((await events.get())["text"])["type"] == "chat.changed"
        assert json.loads((await events.get())["text"]) == {"v": 1, "type": "user.changed"}
    access.member.assert_awaited_once_with(GRANT, CHAT)
    assert not source.connected


async def test_ios_socket_with_automatic_origin_still_requires_native_ticket() -> None:
    source = Source()
    access = create_autospec(SocketAccess, instance=True)
    access.consume.return_value = GRANT
    access.active.return_value = True
    app = FastAPI()
    app.include_router(make_router(source, access, ORIGIN))
    headers = {"origin": "https://api.chat.test", "x-simplechat-client": "ios"}

    async with web_socket(app, "native-ticket", path="/events", headers=headers) as events:
        assert json.loads((await events.get())["text"]) == {"v": 1, "type": "ready"}
    headers["x-simplechat-client"] = "web"
    async with web_socket(app, None, path="/events", headers=headers) as events:
        assert (await events.get())["code"] == 1008
    access.consume.assert_awaited_once_with("native-ticket", False)
    assert not source.connected


async def test_rejects_bad_origin_oversized_frame_and_invalid_ticket() -> None:
    source = Source()
    access = create_autospec(SocketAccess, instance=True)
    access.consume.side_effect = AppError("invalid_ticket", 401)
    app = FastAPI()
    app.include_router(make_router(source, access, ORIGIN))

    async with web_socket(
        app, None, path="/events", headers={"origin": ORIGIN + ".invalid"}
    ) as events:
        assert (await events.get())["code"] == 1008
    async with web_socket(app, None, path="/events", headers={}, raw="x" * 4097) as events:
        assert (await events.get())["code"] == 1009
    access.consume.assert_not_called()
    async with web_socket(app, "already-used", path="/events", headers={}) as events:
        assert (await events.get())["code"] == 1008
    access.consume.assert_awaited_once_with("already-used", False)
    assert not source.connected


async def test_runtime_shares_one_listener_and_releases_it_on_shutdown() -> None:
    redis = Mock()
    frames = asyncio.Queue()
    bus = AsyncMock()
    bus.__aenter__.return_value = bus
    redis.pubsub.return_value = bus

    async def receive(**kwargs):
        return await frames.get()

    bus.get_message.side_effect = receive
    frames.put_nowait({"type": "subscribe"})
    runtime = RedisRuntime(redis)
    await runtime.start()
    await runtime.start()
    redis.pubsub.assert_called_once()
    bus.subscribe.assert_awaited_once_with(CHANNEL)

    def notify(payload):
        frames.put_nowait({"type": "message", "data": payload})

    async with asyncio.timeout(3):
        try:
            with (
                runtime.subscribe(GRANT.account_id) as first,
                runtime.subscribe(GRANT.account_id) as second,
                runtime.subscribe(OTHER) as peer,
            ):
                notify("not-a-change")
                notify("user:invalid")
                notify("presence:invalid")
                # Traffic for other accounts must not overflow any of these queues.
                for i in range(1000, 1300):
                    notify(encode(UserChange(UUID(int=i))))
                    notify(encode(PresenceChange(UUID(int=i))))
                private = UserChange(GRANT.account_id)
                notify(encode(private))
                notify(encode(private))
                presence = PresenceChange(GRANT.account_id)
                notify(encode(presence))
                notify(encode(presence))
                change = ChatChange(CHAT, 123)
                notify(encode(change))
                assert await first.get() == private
                assert await second.get() == private
                assert await first.get() == presence
                assert await second.get() == presence
                assert await first.get() == change
                assert await second.get() == change
                assert await peer.get() == change
                await runtime.stop()
                with pytest.raises(ResyncRequired):
                    await first.get()
        finally:
            await runtime.stop()
        bus.__aexit__.assert_awaited_once()
        with pytest.raises(ResyncRequired), runtime.subscribe(GRANT.account_id):
            pytest.fail("subscribed to a stopped runtime")


async def test_socket_batch_failures_trigger_resync_without_caching_permissions() -> None:
    from simplechat.bootstrap.realtime import RemoteAccess

    adapter = RemoteAccess()
    adapter._valid = AsyncMock(
        return_value={(GRANT.account_id, GRANT.session_id, GRANT.generation)}
    )
    adapter._readers = AsyncMock(return_value={GRANT.account_id})
    for check, mock in (
        (lambda: adapter.active(GRANT), adapter._valid),
        (lambda: adapter.member(GRANT, CHAT), adapter._readers),
    ):
        assert all(await asyncio.gather(*(check() for _ in range(10))))
        assert mock.await_count == 1
        mock.side_effect = OSError()
        results = await asyncio.gather(check(), check(), return_exceptions=True)
        assert all(isinstance(e, ResyncRequired) for e in results)
        mock.side_effect = None
        mock.return_value = set()
        assert not await check()


async def test_slow_renewal_never_pauses_delivery_or_renews_a_stale_connection(monkeypatch) -> None:
    from contextlib import AsyncExitStack

    from simplechat.sync.application.use_cases import presence

    now = 0.0
    monkeypatch.setattr(presence, "monotonic", lambda: now)
    service = AsyncMock()
    entered, finish = asyncio.Event(), asyncio.Event()

    service.connect.return_value = True
    shared = presence.Renewals(service)
    live, stale, closing = [presence.Heartbeat(shared) for _ in range(3)]
    async with AsyncExitStack() as stack:
        for pulse in (live, stale, closing):
            await stack.enter_async_context(pulse.online(GRANT.account_id))
        stack.callback(finish.set)
        ids = [call.args[1] for call in service.connect.await_args_list]

        async def renew(keys: set[UUID]) -> set[UUID]:
            entered.set()
            await finish.wait()
            return keys - {ids[1]}

        service.renew.side_effect = renew
        now += presence.PING_INTERVAL
        for pulse in (live, stale, closing):
            assert await pulse.ping_due()
            pulse.pong()
        # The socket delivery loop must continue while the shared write is pending.
        async with asyncio.timeout(2):
            for pulse in (live, stale, closing):
                assert not await pulse.ping_due()
            await entered.wait()
            assert not await live.ping_due()
        service.renew.assert_awaited_once_with(set(ids))

        now += presence.PING_INTERVAL
        # A slow Presence backend cannot delay the next ping.
        assert await closing.ping_due()
        assert await live.ping_due()
        assert await stale.ping_due()
        finish.set()
        await asyncio.sleep(0)
        assert not await stale.ping_due()
        assert service.connect.await_count == 3

        # No retry on an old pong. Reconnect only the live socket whose lease
        # expired, only after it replies and its session is checked again.
        stale.pong()
        assert not await stale.ping_due()
        await asyncio.sleep(0)
        assert service.connect.await_count == 4
        service.connect.assert_awaited_with(GRANT.account_id, ids[1])
        live.pong()
        assert not await live.ping_due()
        await asyncio.sleep(0)
        service.renew.assert_awaited_with({ids[0]})
    assert service.disconnect.await_count == 3


async def test_renewals_limit_every_request_to_500_ids() -> None:
    from simplechat.sync.application.use_cases.presence import Renewals

    service = AsyncMock()
    service.renew.side_effect = lambda ids: ids
    renewals = Renewals(service)
    ids = {UUID(int=i) for i in range(1001)}
    batches = {renewals.submit(sid) for sid in ids}
    assert set.union(*await asyncio.gather(*batches)) == ids
    assert sorted(len(call.args[0]) for call in service.renew.await_args_list) == [1, 500, 500]


async def test_all_renewals_in_a_batch_share_one_timestamp_and_cutoff() -> None:
    from datetime import UTC, datetime

    from simplechat.presence.application.ports import PresenceStore
    from simplechat.presence.application.use_cases import LEASE, PresenceService

    now = datetime.now(UTC)
    store = create_autospec(PresenceStore, instance=True)
    store.renew_many.return_value = {CHAT}
    service = PresenceService(store, Mock(), Mock(), Mock(now=lambda: now))
    assert await service.renew({CHAT, OTHER}) == {CHAT}
    store.renew_many.assert_awaited_once_with({CHAT, OTHER}, now, now - LEASE)
