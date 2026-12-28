"""Compatibility of the cross-process Redis contract with existing reservations."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, call
from uuid import UUID, uuid4

import pytest

from simplechat.calls.domain import Endpoint, Room
from simplechat.calls.infrastructure.redis import CallStore, serialized
from simplechat.shared import telemetry
from simplechat.shared.errors import AppError

# Redis scripts compare the complete value with the one read before authorization.
# These fixtures preserve field order, nulls and fractional seconds from Realtime.
AUDIO = (
    '{"id":"00000000-0000-0000-0000-000000000001",'
    '"chat":"00000000-0000-0000-0000-000000000002",'
    '"membership":"00000000-0000-0000-0000-000000000003",'
    '"caller":{"account":"00000000-0000-0000-0000-000000000004",'
    '"session":"00000000-0000-0000-0000-000000000005","client":"web","binding":"x"},'
    '"recipient":"00000000-0000-0000-0000-000000000006","callee":null,'
    '"expires_at":"2020-01-01T12:30:31.100000Z","started":"2020-01-01T12:30:01.100000Z",'
    '"accepted":null}'
)
VIDEO = AUDIO[:-1] + (
    ',"caller_video":true,"requested_media":"video","video_enabled":false,"answered_media":"audio"}'
)


def ringing():
    now = datetime(2020, 1, 1, 12, 30, 1, 100000, UTC)
    return Room(
        id=UUID(int=1),
        chat=UUID(int=2),
        membership=UUID(int=3),
        caller=Endpoint(UUID(int=4), UUID(int=5), "web", "x"),
        recipient=UUID(int=6),
        started=now,
        expires_at=now + timedelta(seconds=30),
    )


@pytest.mark.parametrize("video,wire", [(False, AUDIO), (True, VIDEO)])
async def test_reservation_bytes_are_stable(video, wire):
    redis = AsyncMock()
    redis.get.return_value = wire
    store = CallStore(redis, "channel")
    expected = replace(ringing(), caller_video=video, requested_media="video" if video else "audio")
    assert await store.get(expected.id) == expected
    assert serialized(expected) == wire


def test_only_the_selected_device_can_repeat_an_answer():
    room = replace(ringing(), caller_video=True, requested_media="video")
    phone = Endpoint.bind(room.recipient, uuid4(), False, uuid4())
    now = room.started + timedelta(seconds=2)
    accepted = room.answered(phone, now, True, False)
    assert accepted.video_enabled and accepted.answered_media == "audio"
    assert accepted.expires_at == now + timedelta(seconds=25)
    assert accepted.answered(phone, now, True, True) is accepted
    with pytest.raises(AppError, match="call_gone"):
        accepted.answered(replace(phone, binding="another"), now, True, True)


@pytest.mark.parametrize("trace", [None, "parent"])
async def test_notifications_only_expose_the_recipient_to_realtime(monkeypatch, trace):
    redis = AsyncMock()
    store = CallStore(redis, "channel")
    room = ringing()
    monkeypatch.setattr(telemetry, "parent", lambda: trace)
    await store.notify(room, "created")
    suffix = "|parent" if trace else ""
    assert redis.publish.await_args_list == [
        call("channel", f"call:{uid}{suffix}") for uid in (room.caller.account, room.recipient)
    ]


async def test_private_subscription_is_fenced_before_join_and_after_any_gap():
    redis, subscriptions = MagicMock(), MagicMock()
    bus = subscriptions.pubsub.return_value.__aenter__.return_value
    bus.get_message = AsyncMock(
        side_effect=[
            {"type": "subscribe"},
            {"type": "message", "data": "payload"},
            {"type": "subscribe"},
        ]
    )
    store = CallStore(redis, "channel", subscriptions)
    room = ringing()
    async with store.listen(room) as stream:
        bus.subscribe.assert_awaited_once_with(f"channel:{{calls}}:signal:{room.id}")
        bus.get_message.assert_awaited_once_with(timeout=2)
        assert await anext(stream) == "payload"
        with pytest.raises(TimeoutError):
            await anext(stream)
    redis.pubsub.assert_not_called()
    subscriptions.pubsub.return_value.__aexit__.assert_awaited_once()
