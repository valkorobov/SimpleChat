"""Check the SQL projection, private wire order and the work saved by Inbox reads."""

from contextlib import nullcontext
from dataclasses import astuple, fields, replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, create_autospec
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.dialects.postgresql import Range

from simplechat.conversations.application.ports.inbound import (
    ChatSnapshotV2,
    LastMessage,
    Peer,
    SnapshotEntry,
    SnapshotRow,
    chat_item,
)
from simplechat.conversations.application.ports.outbound import (
    Avatars,
    ChatPreview,
    ConversationRepository,
    PreviewReader,
    ProfileReader,
)
from simplechat.conversations.application.use_cases import ConversationService
from simplechat.conversations.domain import DirectEntry, ReadSpan
from simplechat.conversations.infrastructure.persistence.repository import SqlConversationRepository
from simplechat.shared.errors import AppError

ACTOR = uuid4()
PEER = Peer(uuid4(), "alice", "Алиса")
NOW = datetime.now(UTC)
WIRE = TypeAdapter(ChatSnapshotV2)


def direct():
    return SnapshotEntry(*astuple(DirectEntry(uuid4(), uuid4(), PEER.account_id, NOW, 8, 3)))


def known_for(entries):
    return {e.membership_id: (e.chat_id, e.last_event_seq, e.last_read_seq) for e in entries}


@pytest.fixture
def service():
    profiles = create_autospec(ProfileReader, instance=True)
    profiles.profiles.return_value = {PEER.account_id: PEER}
    media = create_autospec(Avatars, instance=True)
    media.avatars.return_value = {}
    previews = create_autospec(PreviewReader, instance=True)
    previews.previews.return_value = {}
    return ConversationService(
        Mock(transaction=Mock(return_value=nullcontext())),
        create_autospec(ConversationRepository, instance=True),
        profiles,
        previews,
        Mock(),
        Mock(),
        Mock(),
        media=media,
    )


async def test_chat_snapshot_v2_projection_and_wire_order():
    # Keep positional SQL columns and both arrays on the wire stable across releases.
    assert (
        SnapshotEntry._fields
        == tuple(field.name for field in fields(DirectEntry))
        == (
            "chat_id",
            "membership_id",
            "peer_id",
            "created_at",
            "last_event_seq",
            "last_read_seq",
            "title",
            "description",
            "members_count",
            "role",
            "pinned_at",
            "archived",
            "hidden",
            "muted",
            "blocked_by_me",
            "blocked_by_peer",
            "read_receipts",
            "saved",
        )
    )
    assert SnapshotRow._fields == ("entry", "peer", "avatar_id", "unread_count", "last_message")
    entry = direct()._replace(read_receipts=(ReadSpan(0, 3),), blocked_by_peer=True)
    session = AsyncMock()
    session.execute.return_value = [entry._replace(read_receipts=[Range(0, 3)])]
    assert await SqlConversationRepository(session).snapshot_entries(ACTOR) == [entry]
    sql = session.execute.await_args.args[0]
    assert tuple(sql.selected_columns.keys()) == SnapshotEntry._fields

    page = ChatSnapshotV2(2, ACTOR, 1, [SnapshotRow(entry, PEER, uuid4(), None, "reuse")], uuid4())
    app = FastAPI()

    @app.post("/snapshot")
    async def snapshot() -> ChatSnapshotV2:
        return page

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://chat") as client:
        response = await client.post("/snapshot")
    body = response.raise_for_status().json()
    assert body == WIRE.dump_python(page, mode="json")
    assert WIRE.validate_json(response.content) == WIRE.validate_python(body) == page
    assert isinstance(body["items"][0], list)
    body["items"][0][0].pop()
    with pytest.raises(ValidationError):
        WIRE.validate_python(body)


async def test_chat_snapshot_v2_only_reads_previews_for_misses(service):
    entries = [direct() for _ in range(200)]
    service.repository.snapshot_entries.return_value = entries
    known = known_for(entries)
    lookup = service.previews.previews
    cold = await service.snapshot_v2(ACTOR, {}, set())
    assert len(cold.items) == cold.total == 200
    assert all(row.unread_count == 0 and row.last_message is None for row in cold.items)
    lookup.assert_awaited_once_with(ACTOR, {entry.chat_id: 3 for entry in entries})
    lookup.reset_mock()

    warm = await service.snapshot_v2(ACTOR, known, set(known))
    assert len(warm.items) == warm.total == 200
    assert all(row.unread_count is None and row.last_message == "reuse" for row in warm.items)
    lookup.assert_not_awaited()

    entries[0] = entries[0]._replace(last_event_seq=9)
    entries[1] = entries[1]._replace(last_read_seq=4)
    entries[2] = entries[2]._replace(membership_id=uuid4())
    entries[3] = entries[3]._replace(chat_id=uuid4())
    changed = await service.snapshot_v2(ACTOR, known, set(known))
    lookup.assert_awaited_once_with(
        ACTOR, {entry.chat_id: entry.last_read_seq for entry in entries[:4]}
    )
    assert sum(row.last_message == "reuse" for row in changed.items) == 196
    lookup.reset_mock()
    updated = known_for(entries)
    entries[0] = entries[0]._replace(last_event_seq=10)
    await service.snapshot_v2(ACTOR, updated, set(updated))
    lookup.assert_awaited_once_with(ACTOR, {entries[0].chat_id: 3})


async def test_chat_snapshot_v2_keeps_current_metadata_and_group_author(service):
    a = direct()._replace(muted=True, blocked_by_peer=True, read_receipts=(ReadSpan(0, 2),))
    group = direct()._replace(peer_id=None, role="admin", title="Группа")
    saved = direct()._replace(peer_id=None, saved=True, members_count=1)
    entries = [a, group, saved]
    known = known_for(entries)
    service.repository.snapshot_entries.return_value = entries
    own, avatar = uuid4(), uuid4()
    service.media.avatars.return_value = {ACTOR: own, PEER.account_id: avatar}
    author = Peer(uuid4(), "writer", "Автор")
    current = replace(PEER, display_name="Новое имя")
    service.profiles.profiles.return_value = {PEER.account_id: current, author.account_id: author}
    message = LastMessage(uuid4(), author.account_id, "Фото", NOW, 5)
    service.previews.previews.return_value = {group.chat_id: ChatPreview(message, 0)}
    page = await service.snapshot_v2(ACTOR, known, set(known))
    service.uow.transaction.assert_called_once_with(snapshot=True)
    service.previews.previews.assert_awaited_once_with(
        ACTOR, {group.chat_id: 3}, include_unread=False
    )
    assert page.own_avatar_id == own
    assert page.items == [
        SnapshotRow(a, current, avatar, None, "reuse"),
        SnapshotRow(group, None, None, None, replace(message, author=author)),
        SnapshotRow(saved, None, None, None, "reuse"),
    ]
    assert WIRE.validate_json(WIRE.dump_json(page)) == page
    card = chat_item(a, current, avatar, None, 1)
    assert (
        card.title == current.display_name
        and card.muted
        and card.blocked
        and not card.blocked_by_me
    )
    assert card.read_receipts == a.read_receipts
    assert chat_item(saved, None, None, None, 3).unread_count == 0


async def test_chat_snapshot_v2_cold_preview_with_warm_count_and_missing_peer(service):
    entry = direct()
    known = known_for([entry])
    service.repository.snapshot_entries.return_value = [entry]
    page = await service.snapshot_v2(ACTOR, known, set())
    assert page.items == [SnapshotRow(entry, PEER, None, None, None)]
    service.previews.previews.assert_awaited_once_with(
        ACTOR, {entry.chat_id: 3}, include_unread=False
    )
    service.profiles.profiles.return_value = {}
    with pytest.raises(AppError, match="profile_unavailable"):
        await service.snapshot_v2(ACTOR, known, set(known))
    service.repository.snapshot_entries.return_value = []
    assert await service.snapshot_v2(ACTOR, known, set(known)) == ChatSnapshotV2(
        2, ACTOR, 0, [], None
    )
