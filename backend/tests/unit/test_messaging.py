from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import call, create_autospec
from uuid import UUID

from simplechat.messaging.application.ports.inbound import (
    Author,
    ChatEvent,
    ReplyPreview,
    SendMessage,
)
from simplechat.messaging.application.ports.outbound import (
    ChatState,
    Conversations,
    Journal,
    JournalWindow,
    MessageStore,
    Submission,
    SubmissionCollision,
)
from simplechat.messaging.application.use_cases import MessagingService
from simplechat.messaging.domain import (
    InvalidText,
    Reaction,
    TextMessage,
    normalize_text,
    submission_digest,
)
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids

SENDER = UUID(int=1)
CHAT = UUID(int=2)
MEMBERSHIP = UUID(int=3)
CLIENT_ID = UUID(int=4)
MESSAGE_ID = UUID(int=5)
PEER = UUID(int=6)
NOW = datetime(2026, 12, 13, tzinfo=UTC)
COMMAND = SendMessage(SENDER, CHAT, MEMBERSHIP, CLIENT_ID, " Привет\r\n🌻 ")
MESSAGE = TextMessage(MESSAGE_ID, CHAT, SENDER, CLIENT_ID, " Привет\n🌻 ", 7, 7, 1, NOW)
ORIGINAL = Submission(MESSAGE, submission_digest(CHAT, MESSAGE.text))


class TestText(TestCase):
    def test_normalize_preserves_spaces_and_counts_unicode_code_points(self) -> None:
        self.assertEqual(normalize_text(" a\r\nb\rc "), " a\nb\nc ")
        self.assertEqual(normalize_text("🌻" * 4095 + "\r\n"), "🌻" * 4095 + "\n")
        for value in ("", " \t\r\n\u2003", "🌻" * 4097, "a\x00b", "a\ud800"):
            with self.subTest(value=value), self.assertRaises(InvalidText):
                normalize_text(value)

    def test_fingerprint_includes_chat_and_significant_spaces(self) -> None:
        self.assertNotEqual(ORIGINAL.digest, submission_digest(CHAT, MESSAGE.text.strip()))
        self.assertNotEqual(ORIGINAL.digest, submission_digest(UUID(int=20), MESSAGE.text))


class RecordingTransactions:
    def __init__(self) -> None:
        self.events: list[str] = []

    @asynccontextmanager
    async def transaction(self, *, snapshot: bool = False) -> AsyncIterator[None]:
        self.events.append("snapshot" if snapshot else "write")
        try:
            yield
        except Exception:
            self.events.append("rollback")
            raise
        else:
            self.events.append("commit")


class TestMessaging(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.uow = RecordingTransactions()
        self.chats = create_autospec(Conversations, instance=True)
        self.chats.authorize.return_value = ChatState(MEMBERSHIP, 10)
        self.chats.advance.return_value = 7
        self.messages = create_autospec(MessageStore, instance=True)
        self.messages.find.return_value = None
        self.messages.reactions.return_value = {}
        self.journal = create_autospec(Journal, instance=True)
        clock = create_autospec(Clock, instance=True)
        clock.now.return_value = NOW
        ids = create_autospec(Ids, instance=True)
        ids.new.return_value = MESSAGE_ID
        self.service = MessagingService(
            self.uow, self.chats, self.messages, self.journal, clock, ids
        )

    async def test_send_and_replay_write_one_message_and_one_event(self) -> None:
        initial = await self.service.send(COMMAND)
        self.messages.find.return_value = ORIGINAL
        replay = await self.service.send(replace(COMMAND, text=MESSAGE.text))
        self.assertTrue(initial.created)
        self.assertFalse(replay.created)
        self.assertEqual(initial.message, replay.message)
        self.assertEqual(initial.message.client_message_id, CLIENT_ID)
        self.assertEqual(
            self.chats.authorize.await_args_list,
            [call(SENDER, CHAT, MEMBERSHIP, write=True)] * 2,
        )
        self.messages.find.assert_awaited_with(SENDER, CLIENT_ID)
        self.chats.advance.assert_awaited_once_with(CHAT)
        self.messages.add.assert_awaited_once_with(ORIGINAL)
        self.journal.message_created.assert_awaited_once_with(MESSAGE)
        self.assertEqual(self.uow.events, ["write", "commit", "write", "commit"])

    async def test_same_client_id_different_content_is_a_conflict(self) -> None:
        self.messages.find.return_value = ORIGINAL
        with self.assertRaises(AppError) as error:
            await self.service.send(replace(COMMAND, text="Другой текст"))
        self.assertEqual(error.exception.code, "idempotency_conflict")
        self.assertEqual(error.exception.status, 409)
        self.chats.advance.assert_not_awaited()
        self.journal.message_created.assert_not_awaited()

    async def test_cross_chat_race_rolls_back_before_checking_the_winner(self) -> None:
        self.messages.find.side_effect = [None, ORIGINAL]
        self.messages.add.side_effect = SubmissionCollision
        other = replace(COMMAND, chat_id=UUID(int=20), membership_id=UUID(int=30))
        with self.assertRaises(AppError) as error:
            await self.service.send(other)
        self.assertEqual(error.exception.code, "idempotency_conflict")
        self.assertEqual(self.uow.events, ["write", "rollback", "write", "rollback"])
        self.assertEqual(self.chats.authorize.await_count, 2)
        self.journal.message_created.assert_not_awaited()

    async def test_replay_and_history_never_bypass_membership(self) -> None:
        self.chats.authorize.side_effect = AppError("chat_not_found", 404)
        with self.assertRaisesRegex(AppError, "chat_not_found"):
            await self.service.send(COMMAND)
        with self.assertRaisesRegex(AppError, "chat_not_found"):
            await self.service.history(SENDER, CHAT)
        self.messages.find.assert_not_awaited()
        self.messages.latest.assert_not_awaited()

    async def test_failed_journal_rolls_back_the_send(self) -> None:
        self.journal.message_created.side_effect = RuntimeError("unavailable")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            await self.service.send(COMMAND)
        self.messages.add.assert_awaited_once_with(ORIGINAL)
        self.assertEqual(self.uow.events, ["write", "rollback"])

    async def test_history_orders_each_page_and_hides_other_client_ids(self) -> None:
        newest = replace(MESSAGE, message_id=UUID(int=9), created_seq=9, updated_seq=9)
        oldest = replace(MESSAGE, message_id=UUID(int=2), created_seq=2, updated_seq=2)
        self.messages.latest.side_effect = [[newest, MESSAGE, oldest], [oldest]]
        first = await self.service.history(PEER, CHAT, limit=2)
        self.chats.authorize.assert_awaited_once_with(PEER, CHAT, None, write=False)
        self.messages.latest.assert_awaited_once_with(CHAT, None, 3)
        self.assertEqual(first.membership_id, MEMBERSHIP)
        self.assertEqual(first.snapshot_seq, 10)
        self.assertEqual([item.created_seq for item in first.items], [7, 9])
        self.assertTrue(first.has_more)
        self.assertTrue(all(item.client_message_id is None for item in first.items))
        older = await self.service.history(SENDER, CHAT, before=first.items[0].created_seq, limit=2)
        self.messages.latest.assert_awaited_with(CHAT, 7, 3)
        self.assertEqual(older.items[0].client_message_id, CLIENT_ID)
        self.assertFalse(older.has_more)
        self.assertEqual(self.uow.events, ["snapshot", "commit", "snapshot", "commit"])

    async def test_history_batches_only_off_page_targets_and_their_authors(self) -> None:
        self.chats.authorize.return_value = ChatState(MEMBERSHIP, 10, group=True)
        first_id, second_id = UUID(int=11), UUID(int=12)
        first = replace(MESSAGE, message_id=first_id, sender_id=PEER, created_seq=1, updated_seq=1)
        second = replace(first, message_id=second_id, created_seq=2, updated_seq=2)
        self.messages.by_ids.return_value = {first_id: first, second_id: second}
        author = Author(PEER, "peer", "Друг")
        self.chats.authors.return_value = {PEER: author}
        self.messages.latest.return_value = [
            replace(
                MESSAGE,
                message_id=UUID(int=seq),
                created_seq=seq,
                updated_seq=seq,
                reply_to_message_id=target,
            )
            for seq, target in [(10, UUID(int=7)), (9, first_id), (8, second_id), (7, first_id)]
        ]
        page = await self.service.history(SENDER, CHAT)
        self.messages.by_ids.assert_awaited_once_with(CHAT, {first_id, second_id})
        self.chats.authors.assert_awaited_once_with({SENDER, PEER})
        self.assertEqual(
            [row.reply_to.message_id for row in page.items if row.reply_to],
            [first_id, second_id, first_id, UUID(int=7)],
        )
        self.assertEqual(
            page.items[0].reply_to, ReplyPreview(first_id, 1, 1, PEER, "text", first.text, author)
        )
        self.assertEqual(self.uow.events, ["snapshot", "commit"])

    async def test_history_omits_inaccessible_targets_and_quotes_on_tombstones(self) -> None:
        live = replace(MESSAGE, reply_to_message_id=UUID(int=2))
        deleted = replace(
            live, message_id=UUID(int=8), created_seq=8, updated_seq=9, deleted_at=NOW, text=""
        )
        self.messages.latest.return_value = [deleted, live]
        original = replace(MESSAGE, message_id=UUID(int=2), created_seq=2, updated_seq=2)
        for sources in ({}, {original.message_id: replace(original, chat_id=UUID(int=55))}):
            self.messages.by_ids.return_value = sources
            page = await self.service.history(PEER, CHAT)
            self.assertTrue(all(item.reply_to is None for item in page.items))
        self.messages.by_ids.return_value = {original.message_id: original}
        page = await self.service.history(PEER, CHAT)
        self.assertIsNotNone(page.items[0].reply_to)
        self.assertIsNone(page.items[1].reply_to)

    async def test_invalid_input_never_reaches_storage(self) -> None:
        with self.assertRaisesRegex(AppError, "invalid_message_text"):
            await self.service.send(replace(COMMAND, text="  "))
        for cursor, limit in ((0, 50), (2**63, 50), (None, 0), (None, 101)):
            with self.subTest(cursor=cursor, limit=limit), self.assertRaises(AppError) as error:
                await self.service.history(SENDER, CHAT, before=cursor, limit=limit)
            self.assertEqual(error.exception.status, 422)
        self.assertEqual(self.uow.events, [])

    async def test_event_page_uses_one_snapshot_and_one_scoped_lookup(self) -> None:
        peer_message = replace(
            MESSAGE, sender_id=PEER, message_id=UUID(int=8), created_seq=8, updated_seq=8
        )
        events = (
            ChatEvent(7, "message.created", MESSAGE_ID),
            ChatEvent(8, "message.created", peer_message.message_id),
        )
        self.journal.page.return_value = JournalWindow(6, events)
        # SQL IN does not guarantee order. A newer entity version must not advance next_after.
        self.messages.by_ids.return_value = {
            peer_message.message_id: peer_message,
            MESSAGE_ID: replace(MESSAGE, updated_seq=10, content_version=2),
        }
        page = await self.service.events(SENDER, CHAT, after=6, limit=2)
        self.chats.authorize.assert_awaited_once_with(SENDER, CHAT, None, write=False)
        self.journal.page.assert_awaited_once_with(CHAT, 6, 2)
        self.messages.by_ids.assert_awaited_once_with(CHAT, {MESSAGE_ID, peer_message.message_id})
        self.assertEqual(self.uow.events, ["snapshot", "commit"])
        self.assertEqual(page.membership_id, MEMBERSHIP)
        self.assertEqual(page.events, events)
        self.assertEqual([msg.client_message_id for msg in page.messages], [CLIENT_ID, None])
        self.assertEqual([msg.updated_seq for msg in page.messages], [10, 8])
        self.assertEqual((page.next_after, page.last_event_seq, page.has_more), (8, 10, True))

    async def test_event_page_hides_cursor_bounds_from_non_members(self) -> None:
        self.chats.authorize.side_effect = AppError("chat_not_found", 404)
        for after in (0, 100):
            with self.assertRaisesRegex(AppError, "chat_not_found"):
                await self.service.events(PEER, CHAT, after=after)
        self.journal.page.assert_not_awaited()
        self.messages.by_ids.assert_not_awaited()

    async def test_repeated_references_fetch_one_current_state_and_batch_reactions(self) -> None:
        other = replace(
            MESSAGE, message_id=UUID(int=8), sender_id=PEER, created_seq=5, updated_seq=9
        )
        changed = replace(MESSAGE, updated_seq=10, content_version=2)
        events = (
            ChatEvent(8, "message.edited", MESSAGE_ID),
            ChatEvent(9, "reaction.changed", other.message_id),
            ChatEvent(10, "reaction.changed", MESSAGE_ID),
        )
        self.journal.page.return_value = JournalWindow(0, events)
        self.messages.by_ids.return_value = {other.message_id: other, MESSAGE_ID: changed}
        mine = Reaction("clap", 1, True)
        theirs = Reaction("heart", 1, False)
        self.messages.reactions.return_value = {MESSAGE_ID: (mine,), other.message_id: (theirs,)}
        page = await self.service.events(SENDER, CHAT, after=7)
        ids = {MESSAGE_ID, other.message_id}
        self.messages.by_ids.assert_awaited_once_with(CHAT, ids)
        self.messages.reactions.assert_awaited_once_with(SENDER, ids)
        self.assertEqual(page.events, events)
        self.assertEqual([msg.reactions for msg in page.messages], [(mine,), (theirs,)])
        self.assertEqual([msg.updated_seq for msg in page.messages], [10, 9])

    async def test_event_page_rejects_expired_future_and_noncontiguous_cursors(self) -> None:
        for floor, after, sequence in (
            (9, 8, (9, 10)),  # Already pruned.
            (0, 11, ()),  # Ahead of this chat.
            (0, 8, ()),  # Entire range missing.
            (0, 8, (9,)),  # Missing tail.
            (0, 7, (8, 10, 11)),  # Internal gap.
            (0, 8, (10, 9)),  # Out of order.
            (0, 8, (9, 9)),  # Duplicate.
        ):
            events = tuple(ChatEvent(seq, "message.created", MESSAGE_ID) for seq in sequence)
            self.journal.page.return_value = JournalWindow(floor, events)
            with self.subTest(floor=floor, after=after, sequence=sequence):
                with self.assertRaises(AppError) as error:
                    await self.service.events(SENDER, CHAT, after=after)
                self.assertEqual(
                    (error.exception.status, error.exception.code), (410, "cursor_expired")
                )
        self.messages.by_ids.assert_not_awaited()

    async def test_event_page_never_leaks_foreign_or_missing_entities(self) -> None:
        self.journal.page.return_value = JournalWindow(
            0, (ChatEvent(7, "message.created", MESSAGE_ID),)
        )
        for rows in ({}, {MESSAGE_ID: replace(MESSAGE, chat_id=UUID(int=42))}):
            self.messages.by_ids.return_value = rows
            with self.assertRaisesRegex(AppError, "cursor_expired"):
                await self.service.events(SENDER, CHAT, after=6, limit=1)

    async def test_unknown_events_survive_for_client_snapshot_recovery(self) -> None:
        event = ChatEvent(10, "future.event", MESSAGE_ID)
        self.journal.page.return_value = JournalWindow(9, (event,))
        page = await self.service.events(PEER, CHAT, after=9)
        self.journal.page.assert_awaited_once_with(CHAT, 9, 100)
        self.assertEqual(page.events, (event,))
        self.assertEqual((page.next_after, page.last_event_seq, page.has_more), (10, 10, False))
        self.assertEqual(page.messages, ())
        self.messages.by_ids.assert_not_awaited()

    async def test_empty_event_page_keeps_exact_cursor_at_log_floor_or_tip(self) -> None:
        for after in (0, 2**53 + 1, 2**63 - 1):
            self.chats.authorize.return_value = ChatState(MEMBERSHIP, after)
            self.journal.page.return_value = JournalWindow(after, ())
            page = await self.service.events(PEER, CHAT, after=after, limit=200)
            self.assertEqual((page.next_after, page.last_event_seq), (after, after))
            self.assertEqual((page.events, page.messages, page.has_more), ((), (), False))
        self.messages.by_ids.assert_not_awaited()

    async def test_invalid_event_input_never_reaches_storage(self) -> None:
        for after, limit in ((-1, 1), (2**63, 1), (0, 0), (0, 201)):
            with self.subTest(after=after, limit=limit), self.assertRaises(AppError) as error:
                await self.service.events(PEER, CHAT, after=after, limit=limit)
            self.assertEqual(error.exception.status, 422)
        self.assertEqual(self.uow.events, [])
