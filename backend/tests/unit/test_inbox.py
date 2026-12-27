"""Contract, completeness and cost of rebuilding the personal conversation list."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, create_autospec
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from simplechat.bootstrap import inbox, transport
from simplechat.conversations.api.http import make_router
from simplechat.conversations.application.ports.inbound import ChatItem, ChatSnapshot
from simplechat.conversations.application.ports.outbound import (
    ConversationRepository,
    ProfileReader,
    SystemPreviewReader,
)
from simplechat.conversations.application.use_cases import ConversationService
from simplechat.conversations.domain import DirectEntry
from simplechat.conversations.infrastructure.integrations import PreviewAdapter
from simplechat.inbox.application import Cache, Count
from simplechat.messaging.infrastructure.persistence.repository import SqlMessageStore
from simplechat.shared.errors import AppError

ACTOR, CHAT, MID = uuid4(), uuid4(), uuid4()
NOW = datetime.now(UTC)
CARD = ChatItem(
    chat_id=CHAT,
    membership_id=MID,
    peer=None,
    created_at=NOW,
    last_event_seq=5,
    last_read_seq=2,
    last_message=None,
    unread_count=0,
    title="Группа",
    description=None,
    members_count=2,
    role="member",
    pinned_at=None,
    archived=False,
    hidden=False,
    muted=False,
    blocked_by_me=False,
    blocked=False,
)
SAVED = Count(CHAT, MID, 5, 2, 3)
HIT = ChatSnapshot(ACTOR, 1, [CARD], None, (MID,))
FULL = replace(HIT, items=[replace(CARD, unread_count=3)], reuse=())
WIRE = TypeAdapter(ChatSnapshot)


@pytest.fixture
def reader():
    cache = create_autospec(Cache, instance=True)
    cache.read.return_value = {MID: SAVED}
    security = create_autospec(SystemPreviewReader, instance=True)
    security.preview.return_value = None
    return inbox.InboxService(cache, security)


def wire(snapshot):
    return WIRE.dump_python(snapshot, mode="json")


def test_fallback_operation_is_identical_to_inbox():
    def get():
        return None

    def operation(router):
        app = FastAPI()
        app.include_router(router, prefix="/v1")
        return app.openapi()["paths"].get("/v1/chats")

    assert not operation(make_router(get, get))
    old = operation(make_router(get, get, include_list=True))
    assert old and old == operation(inbox.router(Mock(), get))


@pytest.mark.parametrize("value", [0, 3])
async def test_reuses_only_counter_and_keeps_fresh_metadata(reader, monkeypatch, value):
    cached = replace(SAVED, unread_count=value)
    reader.cache.read.return_value = {MID: cached}
    other = replace(
        CARD,
        chat_id=uuid4(),
        membership_id=uuid4(),
        created_at=NOW + timedelta(days=1),
        title="Новый чат",
        unread_count=1,
    )
    pinned = replace(CARD, muted=True, pinned_at=NOW)
    avatar = uuid4()
    raw = wire(replace(HIT, total=2, items=[other, pinned], own_avatar_id=avatar))
    post = AsyncMock(return_value=raw)
    monkeypatch.setattr(transport, "post", post)
    page = await reader.chat_list(ACTOR)
    assert page.items == [replace(pinned, unread_count=value), other]
    assert page.own_avatar_id == avatar
    reader.cache.read.assert_awaited_once_with(ACTOR)
    post.assert_awaited_once_with(
        "chat",
        inbox.PATH,
        {"account_id": str(ACTOR), "known": {str(MID): [str(CHAT), 5, 2]}},
    )


@pytest.mark.parametrize(
    "first",
    [
        wire(replace(HIT, account_id=uuid4())),
        wire(replace(HIT, items=[])),
        wire(replace(HIT, total=2, items=[CARD, replace(CARD, chat_id=uuid4())])),
        wire(replace(HIT, total=2, items=[CARD, replace(CARD, membership_id=uuid4())])),
        wire(replace(HIT, reuse=(uuid4(),))),
        wire(replace(HIT, reuse=(MID, MID))),
        wire(replace(HIT, reuse=())),
        wire(replace(HIT, items=[replace(CARD, last_event_seq=6)])),
        wire(replace(HIT, items=[replace(CARD, last_read_seq=3)])),
        wire(replace(HIT, items=[replace(CARD, chat_id=uuid4())])),
        {"items": []},
    ],
)
async def test_unknown_or_incomplete_snapshot_retried_without_cache(reader, monkeypatch, first):
    post = AsyncMock(side_effect=[first, wire(FULL)])
    monkeypatch.setattr(transport, "post", post)
    page = await reader.chat_list(ACTOR)
    assert page.items == FULL.items
    reader.security.preview.assert_awaited_once_with(ACTOR)
    assert post.await_count == 2
    assert post.await_args.args[2] == {"account_id": str(ACTOR), "known": {}}


async def test_fail_closed_after_second_invalid_snapshot(reader, monkeypatch):
    post = AsyncMock(return_value=wire(replace(HIT, total=2)))
    monkeypatch.setattr(transport, "post", post)
    with pytest.raises(AppError) as error:
        await reader.chat_list(ACTOR)
    assert error.value.status == 503
    assert post.await_count == 2
    reader.cache.update.assert_not_awaited()


async def test_no_cached_list_when_chat_is_down(reader, monkeypatch):
    post = AsyncMock(side_effect=AppError("service_unavailable", 503))
    monkeypatch.setattr(transport, "post", post)
    with pytest.raises(AppError) as error:
        await reader.chat_list(ACTOR)
    assert error.value.status == 503
    reader.cache.update.assert_not_awaited()


@pytest.mark.parametrize("failure", ["read", "update"])
async def test_cache_failure_is_nonfatal(reader, monkeypatch, failure):
    reader.cache.read.return_value = {}
    getattr(reader.cache, failure).side_effect = OperationalError(None, None, OSError())
    post = AsyncMock(return_value=wire(FULL))
    monkeypatch.setattr(transport, "post", post)
    assert (await reader.chat_list(ACTOR)).items == FULL.items
    assert post.await_args.args[2]["known"] == {}
    assert reader.cache.update.await_count == int(failure == "update")


async def test_unread_scans_per_200_chats_on_cold_warm_and_single_change():
    # Let the real preview adapter compile SQL, without requiring PostgreSQL.
    entries = [
        DirectEntry(uuid4(), uuid4(), None, NOW, 20, 2, title=f"Группа {i}") for i in range(200)
    ]
    db = create_autospec(AsyncSession, instance=True)
    db.execute.return_value = []
    repository = create_autospec(ConversationRepository, instance=True)
    repository.entries.return_value = entries
    profiles = create_autospec(ProfileReader, instance=True)
    profiles.profiles.return_value = {}
    service = ConversationService(
        Mock(transaction=Mock(return_value=nullcontext())),
        repository,
        profiles,
        PreviewAdapter(SqlMessageStore(db)),
        Mock(),
        Mock(),
        Mock(),
    )

    def measured():
        recounted, previewed = set(), set()
        for call in db.execute.await_args_list:
            compiled = call.args[0].compile(dialect=postgresql.dialect())
            ids = {v for v in compiled.params.values() if isinstance(v, UUID)} - {ACTOR}
            assert "JOIN LATERAL" in str(compiled)
            previewed.update(ids)
            if "count(*)" in str(compiled):
                recounted.update(ids)
        db.execute.reset_mock()
        assert previewed == {e.chat_id for e in entries}
        return recounted

    cold = await service.snapshot(ACTOR, {})
    assert cold.total == 200 and not cold.reuse and len(measured()) == 200
    known = {e.membership_id: (e.chat_id, 20, 2) for e in entries}
    warm = await service.snapshot(ACTOR, known)
    assert len(warm.reuse) == 200 and not measured()
    entries[0] = replace(entries[0], last_read_seq=4)
    changed = await service.snapshot(ACTOR, known)
    assert len(changed.reuse) == 199 and measured() == {entries[0].chat_id}
