from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import create_autospec
from uuid import UUID

from simplechat.conversations.application.ports.inbound import Access, LastMessage, Peer
from simplechat.conversations.application.ports.outbound import (
    ChatPreview,
    ConversationRepository,
    PersonalChanges,
    PreviewReader,
    ProfileReader,
)
from simplechat.conversations.application.use_cases import ConversationService
from simplechat.conversations.domain import DirectEntry, DirectPair
from simplechat.conversations.infrastructure.integrations import SecurityPreviewAdapter
from simplechat.identity.application.ports.inbound.security import (
    SecurityPreview,
    SecurityPreviewLookup,
)
from simplechat.shared.errors import AppError
from simplechat.shared.ports import Clock, Ids, UnitOfWork

NOW = datetime(2026, 12, 13, tzinfo=UTC)
ACTOR = UUID(int=3)
PEER = Peer(UUID(int=1), "alice", "Алиса")
OTHER = Peer(UUID(int=2), "boris", "Борис")
CHAT = UUID(int=4)
MEMBERSHIP = UUID(int=5)
OTHER_MEMBERSHIP = UUID(int=6)


class TestDirectPair(TestCase):
    def test_pair_is_independent_of_opener(self) -> None:
        pair = DirectPair.between(ACTOR, PEER.account_id)
        self.assertEqual(pair, DirectPair.between(PEER.account_id, ACTOR))
        self.assertLess(pair.first, pair.second)

    def test_rejects_duplicate_and_unordered_accounts(self) -> None:
        with self.assertRaises(ValueError):
            DirectPair.between(ACTOR, ACTOR)
        with self.assertRaises(ValueError):
            DirectPair(ACTOR, PEER.account_id)


class TestConversationService(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.uow = create_autospec(UnitOfWork, instance=True)
        self.uow.transaction.side_effect = lambda **kwargs: nullcontext()
        self.store = create_autospec(ConversationRepository, instance=True)
        self.profiles = create_autospec(ProfileReader, instance=True)
        self.changes = create_autospec(PersonalChanges, instance=True)
        self.previews = create_autospec(PreviewReader, instance=True)
        self.profiles.profiles.return_value = {PEER.account_id: PEER}
        self.previews.previews.return_value = {}
        clock = create_autospec(Clock, instance=True)
        clock.now.return_value = NOW
        ids = create_autospec(Ids, instance=True)
        ids.new.side_effect = [CHAT, OTHER_MEMBERSHIP, MEMBERSHIP]
        self.service = ConversationService(
            self.uow, self.store, self.profiles, self.previews, self.changes, clock, ids
        )

    async def test_read_position_must_be_a_message_creation_event(self) -> None:
        self.store.access.return_value = Access(MEMBERSHIP, 6)
        self.previews.has_message.return_value = False
        with self.assertRaisesRegex(AppError, "invalid_read_position"):
            await self.service.mark_read(ACTOR, CHAT, MEMBERSHIP, 4)
        self.previews.has_message.assert_awaited_once_with(CHAT, 4)
        self.store.read_through.assert_not_awaited()
        self.changes.user_changed.assert_not_awaited()

    async def test_opens_canonical_pair_with_actor_membership(self) -> None:
        self.store.open_direct.return_value = DirectEntry(
            CHAT, MEMBERSHIP, PEER.account_id, NOW, 0, 0
        )
        item = await self.service.open_direct(ACTOR, PEER.account_id)
        self.uow.transaction.assert_called_once_with(snapshot=False)
        self.profiles.profiles.assert_awaited_once_with({PEER.account_id})
        self.store.open_direct.assert_awaited_once_with(
            DirectPair(PEER.account_id, ACTOR), ACTOR, CHAT, OTHER_MEMBERSHIP, MEMBERSHIP, NOW
        )
        self.assertEqual(item.membership_id, MEMBERSHIP)
        self.assertEqual(item.peer, PEER)
        self.assertEqual(item.unread_count, 0)
        self.assertIsNone(item.last_message)

    async def test_self_and_missing_peer_never_create_a_chat(self) -> None:
        with self.assertRaisesRegex(AppError, "self_chat"):
            await self.service.open_direct(ACTOR, ACTOR)
        self.uow.transaction.assert_not_called()
        self.profiles.profiles.return_value = {}
        with self.assertRaisesRegex(AppError, "peer_not_found") as error:
            await self.service.open_direct(ACTOR, PEER.account_id)
        self.assertEqual(error.exception.status, 404)
        self.store.open_direct.assert_not_awaited()

    async def test_list_batches_lookups_and_orders_by_latest_visible_message(self) -> None:
        second_chat = UUID(int=7)
        self.store.entries.return_value = [
            DirectEntry(second_chat, OTHER_MEMBERSHIP, OTHER.account_id, NOW, 0, 0),
            DirectEntry(CHAT, MEMBERSHIP, PEER.account_id, NOW - timedelta(days=1), 8, 4),
        ]
        self.profiles.profiles.return_value = {PEER.account_id: PEER, OTHER.account_id: OTHER}
        sent_at = NOW + timedelta(hours=1)
        message = LastMessage(UUID(int=8), PEER.account_id, "Привет", sent_at, 8)
        self.previews.previews.return_value = {CHAT: ChatPreview(message, 2)}
        items = await self.service.list_chats(ACTOR)
        self.uow.transaction.assert_called_once_with(snapshot=True)
        self.profiles.profiles.assert_awaited_once_with({PEER.account_id, OTHER.account_id})
        self.previews.previews.assert_awaited_once_with(ACTOR, {CHAT: 4, second_chat: 0})
        self.assertEqual([item.chat_id for item in items], [CHAT, second_chat])
        self.assertEqual(items[0].last_message, message)
        self.assertEqual([item.unread_count for item in items], [2, 0])

    async def test_list_never_returns_a_partial_snapshot(self) -> None:
        entry = DirectEntry(CHAT, MEMBERSHIP, OTHER.account_id, NOW, 1, 0)
        self.store.entries.return_value = [entry]
        with self.assertRaisesRegex(AppError, "profile_unavailable") as error:
            await self.service.list_chats(ACTOR)
        self.assertEqual(error.exception.status, 503)

    async def test_group_previews_batch_authors_with_direct_peers_and_respect_pins(self) -> None:
        group_id, empty_id = UUID(int=7), UUID(int=8)
        self.store.entries.return_value = [
            DirectEntry(CHAT, MEMBERSHIP, PEER.account_id, NOW, 0, 0),
            DirectEntry(
                group_id,
                UUID(int=9),
                None,
                NOW,
                10,
                4,
                title="Семья",
                members_count=3,
                role="admin",
            ),
            DirectEntry(
                empty_id,
                UUID(int=10),
                None,
                NOW,
                0,
                0,
                title="Новости",
                members_count=1,
                role="owner",
                pinned_at=NOW,
            ),
        ]
        message = LastMessage(UUID(int=11), OTHER.account_id, "Фото", NOW + timedelta(hours=1), 9)
        self.previews.previews.return_value = {group_id: ChatPreview(message, 1)}
        self.profiles.profiles.return_value = {PEER.account_id: PEER, OTHER.account_id: OTHER}
        pinned, group, direct = await self.service.list_chats(ACTOR)
        self.previews.previews.assert_awaited_once_with(ACTOR, {CHAT: 0, group_id: 4, empty_id: 0})
        self.profiles.profiles.assert_awaited_once_with({PEER.account_id, OTHER.account_id})
        self.assertEqual(
            (pinned.chat_id, group.chat_id, direct.chat_id), (empty_id, group_id, CHAT)
        )
        self.assertIsNone(pinned.last_message)
        self.assertIsNone(group.peer)
        self.assertEqual(group.last_message.author, OTHER)
        self.assertEqual((group.title, group.members_count, group.role), ("Семья", 3, "admin"))
        self.assertEqual(direct.title, PEER.display_name)

    async def test_empty_list_skips_both_lookups(self) -> None:
        self.store.entries.return_value = []
        self.assertEqual(await self.service.list_chats(ACTOR), [])
        self.profiles.profiles.assert_not_awaited()
        self.previews.previews.assert_not_awaited()

    async def test_system_preview_uses_same_snapshot_even_without_direct_chats(self) -> None:
        self.store.entries.return_value = []
        source = create_autospec(SecurityPreviewLookup, instance=True)
        source.preview.return_value = SecurityPreview(5, "login", NOW, 1, 2)
        self.service.system = SecurityPreviewAdapter(source)
        page = await self.service.chat_list(ACTOR)
        self.uow.transaction.assert_called_once_with(snapshot=True)
        source.preview.assert_awaited_once_with(ACTOR)
        self.assertEqual(page.items, [])
        self.assertIsNotNone(page.system)
        self.assertEqual(page.system.event_id, 5)
        self.assertEqual(page.system.unread_count, 2)
        self.profiles.profiles.assert_not_awaited()
        self.previews.previews.assert_not_awaited()

    async def test_read_resolves_membership_in_callers_transaction(self) -> None:
        self.store.access.return_value = Access(MEMBERSHIP, 7)
        result = await self.service.authorize(ACTOR, CHAT, None, write=False)
        self.assertEqual(result, Access(MEMBERSHIP, 7))
        self.store.access.assert_awaited_once_with(ACTOR, CHAT, lock=False)
        self.uow.transaction.assert_not_called()

    async def test_nonmember_cannot_distinguish_a_missing_chat(self) -> None:
        self.store.access.return_value = None
        with self.assertRaisesRegex(AppError, "chat_not_found") as error:
            await self.service.authorize(ACTOR, CHAT, MEMBERSHIP, write=True)
        self.assertEqual(error.exception.status, 404)

    async def test_write_needs_current_membership(self) -> None:
        self.store.access.return_value = Access(MEMBERSHIP, 4)
        with self.assertRaisesRegex(AppError, "membership_required"):
            await self.service.authorize(ACTOR, CHAT, None, write=True)
        self.store.access.assert_not_awaited()
        with self.assertRaisesRegex(AppError, "stale_membership") as error:
            await self.service.authorize(ACTOR, CHAT, OTHER_MEMBERSHIP, write=True)
        self.assertEqual(error.exception.status, 409)
        self.store.access.assert_awaited_once_with(ACTOR, CHAT, lock=True)
        self.store.advance.assert_not_awaited()

    async def test_write_locks_and_advances_in_callers_transaction(self) -> None:
        self.store.access.return_value = Access(MEMBERSHIP, 4)
        self.store.advance.return_value = 5
        result = await self.service.authorize(ACTOR, CHAT, MEMBERSHIP, write=True)
        self.store.access.assert_awaited_once_with(ACTOR, CHAT, lock=True)
        self.assertEqual(result.last_event_seq, 4)
        self.assertEqual(await self.service.advance(CHAT), 5)
        self.store.advance.assert_awaited_once_with(CHAT, reveal=True)
        self.uow.transaction.assert_not_called()
