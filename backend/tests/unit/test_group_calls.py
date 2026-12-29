"""Limits, visibility, admission windows and media credentials for group calls."""

import base64
import hashlib
from time import time
from uuid import uuid4

import jwt
import pytest
from pydantic import ValidationError

from simplechat.bootstrap.group_calls import view
from simplechat.calls.api.group_models import GroupGuest
from simplechat.calls.domain.groups import (
    DAY,
    QUEUE,
    RESERVE,
    WAIT,
    AccessRecord,
    Invitation,
    Meeting,
    Principal,
    digest,
)
from simplechat.calls.infrastructure.livekit import GroupPolicy, LiveKit
from simplechat.shared.errors import AppError


@pytest.fixture
def meeting():
    host = Principal(uuid4(), uuid4())
    now = time()
    room = Meeting(
        uuid4(),
        host.account,
        host.account,
        None,
        "guests",
        "audio",
        False,
        now,
        8,
        digest("link"),
        now + DAY,
        started=now,
    )
    seat = room.join(host, AccessRecord("Host"), uuid4(), "", now)
    return room, seat


def test_seats_and_orphan_timeout(meeting):
    room, host = meeting
    peers = []
    for _ in range(7):
        actor = Principal(uuid4(), uuid4())
        endpoint = uuid4()
        seat = room.join(actor, AccessRecord("Peer"), endpoint, room.link, room.created)
        assert room.join(actor, AccessRecord("Peer"), endpoint, room.link, room.created) is seat
        assert seat.expires == room.created + RESERVE
        seat.expires += WAIT
        peers.append(seat)
    with pytest.raises(AppError, match="room_full"):
        room.join(Principal(uuid4(), uuid4()), AccessRecord("9"), uuid4(), room.link, room.created)
    room.remove(host.key)
    room.expire(room.created)
    assert room.orphaned
    with pytest.raises(AppError, match="room_locked"):
        room.join(Principal(uuid4(), uuid4()), AccessRecord("9"), uuid4(), room.link, room.created)
    room.expire(room.created + WAIT - 1)
    assert not room.ended
    room.expire(room.created + WAIT)
    assert room.ended and len(room.connected()) == 7


def test_guest_always_needs_approval_and_gets_no_roster(meeting):
    room, host = meeting
    info = AccessRecord("Visitor")
    actor = Principal(None, uuid4(), info.name, room.link)
    endpoint = uuid4()
    seat = room.join(actor, info, endpoint, room.link, room.created)
    assert seat.state == "waiting"
    assert not view(room, actor, info, endpoint).participants
    assert not view(room, actor, info, endpoint).waiting
    room.moderate("approve", seat.id, None, room.created)
    assert seat.state == "approved" and len(room.connected()) == 1
    assert not view(room, actor, info, endpoint).participants
    assert room.join(actor, info, endpoint, room.link, room.created).id == seat.id
    assert len(view(room, actor, info, endpoint).participants) == 2
    assert not view(room, actor, info, uuid4()).participants
    room.cancel_pending(links_only=True)
    assert seat in room.connected()
    with pytest.raises(AppError, match="room_denied"):
        room.moderate("transfer", seat.id, None, room.created)
    with pytest.raises(AppError, match="room_denied"):
        room.moderate("kick", host.id, None, room.created)


def test_lobby_size_expiry_and_rejection(meeting):
    room, host = meeting
    host.expires += WAIT
    info = AccessRecord("Waiting")
    people = [Principal(None, uuid4(), info.name, room.link) for _ in range(QUEUE + 1)]
    for actor in people[:-1]:
        room.join(actor, info, uuid4(), room.link, room.created)
    with pytest.raises(AppError, match="room_limited"):
        room.join(people[-1], info, uuid4(), room.link, room.created)
    room.moderate("reject", room.seats[people[0].key].id, None, room.created)
    with pytest.raises(AppError, match="room_denied"):
        room.join(people[0], info, uuid4(), room.link, room.created)
    room.expire(room.created + WAIT)
    assert list(room.seats) == [host.key] and not room.declined


@pytest.mark.parametrize("linked", [True, False])
def test_admission_is_private_and_never_extends_access(meeting, linked):
    room, host = meeting
    room.approval = True
    actor = Principal(uuid4(), uuid4())
    endpoint = uuid4()
    access = AccessRecord("Visitor")
    deadline = int(room.created) + 10
    if linked:
        room.link_until = deadline
    else:
        room.invited[actor.key] = Invitation(host.account, None, deadline)
    seat = room.join(actor, access, endpoint, room.link if linked else "", room.created)
    for state in ("waiting", "approved"):
        if state == "approved":
            room.moderate("approve", seat.id, None, room.created)
        snapshot = view(room, actor, access, endpoint)
        assert snapshot.status == state and snapshot.admission_expires_at.timestamp() == deadline
        assert view(room, actor, access, uuid4()).admission_expires_at is None
        other = Principal(actor.account, uuid4())
        assert view(room, other, access, endpoint).admission_expires_at is None


def test_screen_requires_consent_and_revokes_on_exit(meeting):
    room, host = meeting
    peer = room.join(Principal(uuid4(), uuid4()), AccessRecord("B"), uuid4(), "", room.created)
    room.share(host, "screen", True, None)
    with pytest.raises(AppError, match="room_denied"):
        room.share(host, "allow", True, peer.id)
    with pytest.raises(AppError, match="room_conflict"):
        room.share(peer, "screen", True, None)
    room.share(peer, "watch", True, None)
    room.share(host, "allow", True, peer.id)
    assert room.viewers == {peer.id}
    room.remove(peer.key)
    assert not room.viewers and not room.requests
    room.remove(host.key)
    assert room.screen is None


@pytest.mark.parametrize("name", ["   ", "a\u202eb", "a\u0000", "x" * 49])
def test_guest_name_rejects_hidden_marks_and_invalid_length(name):
    with pytest.raises(ValidationError):
        GroupGuest(code="b" * 64, name=name)


def test_policy_is_opt_in_and_fails_closed(monkeypatch):
    creator, group = uuid4(), uuid4()
    for name, value in {
        "GROUP_CALLS": "0",
        "LIVEKIT_KEY": "test-key",
        "LIVEKIT_SECRET": "k" * 40,
        "SFU_SECRET": "g" * 40,
        "LIVEKIT_URL": "wss://sfu.test",
        "LIVEKIT_INTERNAL": "http://livekit",
        "SFU_GATEWAY": "http://gateway",
        "GROUP_ACCOUNTS": str(creator),
        "GROUP_CHATS": str(group),
        "GROUP_LIMIT": "3",
        "GROUP_MAX_ROOMS": "1",
    }.items():
        monkeypatch.setenv("SIMPLECHAT_" + name, value)
    assert not GroupPolicy.load().enabled
    monkeypatch.setenv("SIMPLECHAT_GROUP_CALLS", "1")
    cfg = GroupPolicy.load()
    assert cfg.enabled and cfg.limit == 3 and cfg.creator(creator, group)
    assert not cfg.creator(uuid4(), group) and not cfg.creator(creator, uuid4())
    for name, value in {
        "LIVEKIT_SECRET": "g" * 40,
        "LIVEKIT_KEY": "",
        "SFU_SECRET": "short",
        "LIVEKIT_URL": "ws://sfu.test",
        "LIVEKIT_INTERNAL": "https://u:p@internal",
        "GROUP_LIMIT": "9",
        "GROUP_CHATS": "invalid",
        "GROUP_MAX_ROOMS": "-1",
    }.items():
        with monkeypatch.context() as context:
            context.setenv("SIMPLECHAT_" + name, value)
            assert not GroupPolicy.load().enabled


def test_ticket_and_signed_webhook_have_distinct_scopes(meeting):
    room, host = meeting
    cfg = GroupPolicy(key="key", secret="k" * 40, screen=True)
    sfu = LiveKit(cfg)
    ticket = sfu.ticket(room, host)
    claims = jwt.decode(ticket, cfg.secret, algorithms=["HS256"], issuer=cfg.key)
    assert claims["video"]["canPublishSources"] == ["microphone"]
    assert claims["video"]["room"] == "sc-" + str(room.id)
    assert claims["sub"] == str(host.id)
    assert str(host.account) not in str(claims)
    raw = b'{"event":"participant_joined"}'
    token = jwt.encode(
        {
            "iss": cfg.key,
            "exp": int(time()) + 15,
            "sha256": base64.b64encode(hashlib.sha256(raw).digest()).decode(),
        },
        cfg.secret,
        algorithm="HS256",
    )
    sfu.verify(raw, "Bearer " + token)
    for payload, authorization in [(raw + b" ", token), (raw, ticket), (raw, "")]:
        with pytest.raises(AppError, match="forbidden"):
            sfu.verify(payload, authorization)


@pytest.mark.parametrize(
    ("permission", "allowed"),
    [
        ({"canPublish": False}, False),
        ({"canPublish": True, "canPublishSources": ["MICROPHONE", "CAMERA"]}, False),
        ({"canPublish": True, "canPublishSources": ["SCREEN_SHARE"]}, True),
        ({"can_publish": True, "can_publish_sources": [3]}, True),
        ({"canPublish": True}, True),
    ],
)
def test_reconcile_publisher_permissions(permission, allowed):
    assert LiveKit.screen_permission({"permission": permission}) is allowed
    assert LiveKit.screen_permission({}) is None
