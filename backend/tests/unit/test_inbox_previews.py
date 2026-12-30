"""Verify that cached message snippets never determine list visibility or metadata."""

from dataclasses import astuple, replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, call, create_autospec
from uuid import uuid4

import pytest
from pydantic import TypeAdapter
from sqlalchemy.exc import OperationalError

from simplechat.bootstrap import inbox, transport
from simplechat.conversations.application.ports.inbound import (
    ChatSnapshot,
    ChatSnapshotV2,
    LastMessage,
    Peer,
    SnapshotEntry,
    SnapshotRow,
    SystemPreview,
    chat_item,
)
from simplechat.conversations.application.ports.outbound import SystemPreviewReader
from simplechat.conversations.domain import DirectEntry, ReadSpan
from simplechat.inbox.application import Cache, InvalidSnapshot
from simplechat.inbox.infrastructure import integrations
from simplechat.inbox.infrastructure.integrations import PreviewCache, resolve_snapshot
from simplechat.shared.errors import AppError

ACTOR, CHAT, MID = uuid4(), uuid4(), uuid4()
NOW = datetime.now(UTC)
PEER = Peer(uuid4(), "alice", "Alice")
ENTRY = SnapshotEntry(*astuple(DirectEntry(CHAT, MID, PEER.account_id, NOW, 4, 1)))
MESSAGE = LastMessage(uuid4(), PEER.account_id, "Hello", NOW, 4)
ROW = SnapshotRow(ENTRY, PEER, None, 2, MESSAGE)
PAGE = ChatSnapshotV2(2, ACTOR, 1, [ROW], None)
HIT = ROW._replace(unread_count=None, last_message="reuse")


def warm(cache, *rows):
    page = replace(PAGE, total=len(rows), items=list(rows))
    _, previous = resolve_snapshot(ACTOR, {}, page, {}, cache)
    return previous


def test_fresh_metadata_and_confirmed_messages_including_explicit_absence():
    cache = PreviewCache()
    empty = SnapshotRow(
        ENTRY._replace(
            chat_id=uuid4(),
            membership_id=uuid4(),
            last_event_seq=0,
            last_read_seq=0,
            saved=True,
            peer_id=None,
            members_count=1,
        ),
        None,
        None,
        0,
        None,
    )
    group = SnapshotRow(
        ENTRY._replace(chat_id=uuid4(), membership_id=uuid4(), title="Group", peer_id=None),
        None,
        None,
        1,
        replace(MESSAGE, author=PEER),
    )
    previous = warm(cache, ROW, empty, group)
    previews = cache.capture(ACTOR, previous)
    assert set(previews) == {MID, empty.entry.membership_id}
    renamed = replace(PEER, display_name="Alicia")
    avatar = uuid4()
    direct = HIT._replace(
        entry=ENTRY._replace(
            muted=True, blocked_by_peer=True, pinned_at=NOW, read_receipts=(ReadSpan(0, 1),)
        ),
        peer=renamed,
        avatar_id=avatar,
    )
    rows = [
        direct,
        empty._replace(unread_count=None, last_message="reuse"),
        group._replace(unread_count=None, last_message=replace(MESSAGE, author=renamed)),
    ]
    page = replace(PAGE, items=rows, total=3)
    adapter = TypeAdapter(ChatSnapshotV2)
    page = adapter.validate_json(adapter.dump_json(page))
    items, counts = resolve_snapshot(ACTOR, previous, page, previews, cache)
    assert counts == previous
    direct_item, saved_item, group_item = items
    assert direct_item.last_message == MESSAGE and direct_item.unread_count == 2
    assert direct_item.muted and direct_item.blocked and direct_item.pinned_at == NOW
    assert direct_item.title == "Alicia" and direct_item.avatar_id == avatar
    assert direct_item.read_receipts == (ReadSpan(0, 1),)
    assert saved_item.saved and saved_item.last_message is None and not saved_item.unread_count
    assert group_item.last_message.author == renamed
    assert group.entry.membership_id not in cache.capture(ACTOR, counts)


@pytest.mark.parametrize(
    "row",
    [
        HIT._replace(entry=ENTRY._replace(chat_id=uuid4())),
        HIT._replace(entry=ENTRY._replace(membership_id=uuid4())),
        HIT._replace(entry=ENTRY._replace(last_event_seq=5), unread_count=1),
        HIT._replace(entry=ENTRY._replace(last_read_seq=3), unread_count=0),
        HIT._replace(entry=ENTRY._replace(peer_id=None), peer=None),
        HIT._replace(peer=None),
        HIT._replace(peer=replace(PEER, account_id=uuid4())),
        HIT._replace(entry=ENTRY._replace(read_receipts=(ReadSpan(0, 5),))),
        HIT._replace(unread_count=0),
        HIT._replace(last_message=None),
        HIT._replace(last_message=MESSAGE),
    ],
)
def test_reuse_requires_exact_confirmation_of_request(row):
    cache = PreviewCache()
    previous = warm(cache, ROW)
    previews = cache.capture(ACTOR, previous)
    with pytest.raises(InvalidSnapshot):
        resolve_snapshot(ACTOR, previous, replace(PAGE, items=[row]), previews, cache)
    assert cache.capture(ACTOR, previous) == previews


def test_isolated_accounts_and_replica_miss():
    cache = PreviewCache()
    previous = warm(cache, ROW)
    other = uuid4()
    page = replace(PAGE, account_id=other, items=[HIT])
    assert not cache.capture(other, previous)
    with pytest.raises(InvalidSnapshot):
        resolve_snapshot(other, previous, page, cache.capture(ACTOR, previous), cache)
    replica = PreviewCache()
    with pytest.raises(InvalidSnapshot):
        resolve_snapshot(ACTOR, previous, replace(page, account_id=ACTOR), {}, replica)
    # A cold replica may have the persistent count but no snippet.
    page = replace(PAGE, items=[ROW._replace(unread_count=None)])
    items, counts = resolve_snapshot(ACTOR, previous, page, {}, replica)
    assert items[0].last_message == MESSAGE and counts == previous
    assert MID in replica.capture(ACTOR, counts)


@pytest.mark.parametrize(
    "bad",
    [
        ROW._replace(last_message=replace(MESSAGE, created_seq=5)),
        ROW._replace(last_message=replace(MESSAGE, deleted_at=NOW)),
        ROW._replace(last_message=replace(MESSAGE, author=PEER)),
        ROW._replace(last_message=replace(MESSAGE, sender_id=uuid4())),
        ROW._replace(last_message=None),
        ROW._replace(unread_count=0, last_message=None),
        ROW._replace(entry=ENTRY._replace(created_at=NOW.replace(tzinfo=None))),
        ROW._replace(entry=ENTRY._replace(pinned_at=NOW.replace(tzinfo=None))),
        ROW._replace(last_message=replace(MESSAGE, created_at=NOW.replace(tzinfo=None))),
        ROW._replace(entry=ENTRY._replace(saved=True, peer_id=None), peer=None),
        ROW._replace(entry=ENTRY._replace(saved=True)),
        ROW,
    ],
)
def test_invalid_tail_cannot_populate_first_preview(bad):
    cache = PreviewCache()
    if bad != ROW:
        bad = bad._replace(entry=bad.entry._replace(chat_id=uuid4(), membership_id=uuid4()))
    with pytest.raises(InvalidSnapshot):
        warm(cache, ROW, bad)
    previous = warm(None, ROW)
    assert not cache.capture(ACTOR, previous)


def test_older_snapshot_cannot_overwrite_edit_or_remove_rejoined_chat():
    cache = PreviewCache()
    original = warm(cache, ROW)
    captured = cache.capture(ACTOR, original)
    deleted = replace(MESSAGE, deleted_at=NOW, text="")
    changed = ROW._replace(
        entry=ENTRY._replace(last_event_seq=5),
        last_message=deleted,
        unread_count=1,
    )
    newer = warm(cache, changed)
    # An already confirmed response reads the original version it sent, never a later one.
    items, _ = resolve_snapshot(ACTOR, original, replace(PAGE, items=[HIT]), captured, cache)
    assert items[0].last_message == MESSAGE
    warm(cache, ROW)
    removed = replace(PAGE, total=0, items=[])
    resolve_snapshot(ACTOR, original, removed, captured, cache)
    assert cache.capture(ACTOR, newer)[MID].message == deleted
    new_mid = uuid4()
    rejoined = warm(cache, ROW._replace(entry=ENTRY._replace(membership_id=new_mid)))
    resolve_snapshot(ACTOR, newer, removed, cache.capture(ACTOR, newer), cache)
    assert not cache.capture(ACTOR, newer)
    assert new_mid in cache.capture(ACTOR, rejoined)


def test_preview_expiry_does_not_slide_and_idle_sweep_reclaims_rows(monkeypatch):
    now = 0.0
    monkeypatch.setattr(integrations, "monotonic", lambda: now)
    cache = PreviewCache()
    previous = warm(cache, ROW)
    now = 119.9
    resolve_snapshot(
        ACTOR, previous, replace(PAGE, items=[HIT]), cache.capture(ACTOR, previous), cache
    )
    now = 120
    assert not cache.capture(ACTOR, previous)
    warm(cache, ROW)
    now += 121
    cache.prune()
    assert not cache._rows and not cache._bytes


def test_lru_capacity_and_serialized_byte_limit():
    second, third = (
        ROW._replace(entry=ENTRY._replace(chat_id=uuid4(), membership_id=uuid4())) for _ in range(2)
    )
    size = len(TypeAdapter(LastMessage).dump_json(MESSAGE))
    for cache in [PreviewCache(capacity=2), PreviewCache(max_bytes=2 * size)]:
        previous = warm(cache, ROW, second)
        assert MID in cache.capture(ACTOR, {MID: previous[MID]})
        newest = warm(cache, third)
        assert set(cache.capture(ACTOR, previous | newest)) == {MID, third.entry.membership_id}
    tiny = PreviewCache(max_bytes=size - 1)
    assert not tiny.capture(ACTOR, warm(tiny, ROW))


def test_large_list_reuses_only_unchanged_previews(monkeypatch):
    cache = PreviewCache()
    rows = [
        ROW._replace(entry=ENTRY._replace(chat_id=uuid4(), membership_id=uuid4()))
        for _ in range(501)
    ]
    previous = warm(cache, *rows)
    captured = cache.capture(ACTOR, previous)
    assert len(captured) == len(rows)
    received = [HIT._replace(entry=row.entry) for row in rows]
    changed = rows[-1]
    edit = replace(MESSAGE, text="Edited")
    received[-1] = changed._replace(
        entry=changed.entry._replace(last_event_seq=5), last_message=edit
    )
    # Even cache accounting must not serialize unchanged previews again.
    serialized = []
    dump = cache._message.dump_json

    def observe(message):
        serialized.append(message)
        return dump(message)

    monkeypatch.setattr(cache._message, "dump_json", observe)
    page = replace(PAGE, total=len(received), items=received)
    items, current = resolve_snapshot(ACTOR, previous, page, captured, cache)
    assert len(items) == 501 and len(cache.capture(ACTOR, current)) == 501
    assert items[-1].last_message == edit
    assert serialized == [edit]


@pytest.fixture
def reader():
    previews = PreviewCache()
    cache = create_autospec(Cache, instance=True)
    cache.read.return_value = warm(previews, ROW)
    security = create_autospec(SystemPreviewReader, instance=True)
    security.preview.return_value = SystemPreview(3, "login", NOW, 1, 0)
    return inbox.InboxService(cache, security, use_v2=True, previews=previews)


@pytest.fixture
def post(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(transport, "post", mock)
    return mock


def wire(page):
    return TypeAdapter(type(page)).dump_python(page, mode="json")


@pytest.mark.parametrize(
    "bad",
    [
        {"version": 1},
        wire(replace(PAGE, account_id=uuid4(), items=[HIT])),
        wire(replace(PAGE, total=2, items=[HIT])),
        wire(replace(PAGE, total=2, items=[HIT, HIT])),
        wire(replace(PAGE, items=[HIT._replace(entry=ENTRY._replace(last_event_seq=5))])),
    ],
)
@pytest.mark.parametrize("owner", ["chat", "chat-read"])
async def test_invalid_v2_retries_once_on_v1_without_offering_cached_data(reader, post, bad, owner):
    reader.snapshot_owner = owner
    card = chat_item(ENTRY._replace(last_event_seq=5), PEER, None, replace(MESSAGE, text="New"), 2)
    latest = ChatSnapshot(ACTOR, 1, [card], uuid4(), ())
    post.side_effect = [bad, wire(latest)]
    result = await reader.chat_list(ACTOR)
    assert result.items == [card] and result.own_avatar_id == latest.own_avatar_id
    assert result.system == reader.security.preview.return_value
    reader.security.preview.assert_awaited_once_with(ACTOR)
    reader.cache.read.assert_awaited_once_with(ACTOR)
    assert post.await_args_list == [
        call(
            owner,
            inbox.PATH_V2,
            {
                "account_id": str(ACTOR),
                "known": {str(MID): [str(CHAT), 4, 1]},
                "previews": [str(MID)],
            },
        ),
        call(owner, inbox.PATH, {"account_id": str(ACTOR), "known": {}}),
    ]
    assert reader.cache.update.await_args.args[2][MID].last_event_seq == 5
    assert not reader.previews.capture(ACTOR, reader.cache.read.return_value)


async def test_fallback_must_recompute_every_count(reader, post):
    card = chat_item(ENTRY, PEER, None, MESSAGE, 0)
    post.side_effect = [{}, wire(ChatSnapshot(ACTOR, 1, [card], None, (MID,)))]
    with pytest.raises(AppError) as error:
        await reader.chat_list(ACTOR)
    assert error.value.status == 503
    assert post.await_count == 2
    reader.cache.update.assert_not_awaited()
    assert MID in reader.previews.capture(ACTOR, reader.cache.read.return_value)


async def test_invalid_fallback_date_cannot_poison_cache(reader, post):
    bad = replace(MESSAGE, created_at=NOW.replace(tzinfo=None))
    card = chat_item(ENTRY, PEER, None, bad, 0)
    post.side_effect = [{}, wire(ChatSnapshot(ACTOR, 1, [card], None, ()))]
    with pytest.raises(AppError) as error:
        await reader.chat_list(ACTOR)
    assert error.value.status == 503
    reader.cache.update.assert_not_awaited()
    assert MID in reader.previews.capture(ACTOR, reader.cache.read.return_value)


@pytest.mark.parametrize("status", [403, 503])
async def test_no_v1_retry_or_cached_response_after_rpc_failure(reader, post, status):
    post.side_effect = AppError("chat_unavailable", status)
    with pytest.raises(AppError) as error:
        await reader.chat_list(ACTOR)
    assert error.value.status == status
    assert post.await_count == 1 and post.await_args.args[1] == inbox.PATH_V2
    reader.cache.update.assert_not_awaited()


@pytest.mark.parametrize("operation", ["read", "update"])
async def test_sql_failure_still_requires_verified_v2_response(reader, post, operation):
    getattr(reader.cache, operation).side_effect = OperationalError(None, None, OSError())
    unavailable = operation == "read"
    post.return_value = wire(PAGE if unavailable else replace(PAGE, items=[HIT]))
    result = await reader.chat_list(ACTOR)
    assert result.items == [chat_item(ENTRY, PEER, None, MESSAGE, 2)]
    assert post.await_count == 1 and post.await_args.args[1] == inbox.PATH_V2
    body = post.await_args.args[2]
    assert bool(body["known"]) == bool(body["previews"]) == (not unavailable)
    assert reader.cache.update.await_count == int(not unavailable)
