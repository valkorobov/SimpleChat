import asyncio
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import seed_history


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    def test_population_and_last_partial_batches(self):
        chats, accounts = range(250), range(1000)
        for size in (97, 500, 3011):
            cursor = 0
            private = []
            for sender, first, last, rooms in seed_history.batches(chats, accounts, size):
                self.assertLessEqual((last - first + 1) * len(rooms), size)
                if sender == 0:
                    self.assertEqual(list(rooms), [0])
                    self.assertEqual(first, cursor + 1)
                    cursor = last
                else:
                    self.assertEqual((sender, first, last), (200, 1, 1))
                    private.extend(rooms)
            self.assertEqual(cursor, 100000)
            self.assertEqual(private, list(range(51, 250)))

    def setUp(self):
        self.setup = SimpleNamespace(
            batch_size=500, rows_per_second=1000, data={}, before_batch=AsyncMock(return_value=1)
        )
        seed_history.initialize(self.setup)
        self.progress = self.setup.data["seed"]
        self.active = False
        self.commits = 0
        self.time = 0.0
        self.db = SimpleNamespace(transaction=self.transaction, execute=AsyncMock())
        self.anchor = object()

    @asynccontextmanager
    async def transaction(self):
        self.active = True
        try:
            yield
            self.commits += 1
        finally:
            self.active = False

    async def test_throttle_after_commit_never_catches_up(self):
        waits = []

        async def pause(seconds):
            self.assertFalse(self.active)
            self.assertEqual(self.progress["committed_batches"], self.commits)
            waits.append(seconds)
            self.time += seconds

        costs = iter([1.5, 0.25, 0.125])

        async def execute(sql, sender, anchor, first, last, rooms):
            self.assertTrue(self.active)
            self.assertIs(anchor, self.anchor)
            self.time += next(costs)
            return f"INSERT 0 {last - first + 1}"

        self.db.execute.side_effect = execute
        self.setup.before_batch.side_effect = [1, 1, 0.5]
        with (
            patch.object(seed_history, "GROUP_MESSAGES", 1250),
            patch.object(seed_history, "monotonic", lambda: self.time),
            patch.object(asyncio, "sleep", pause),
        ):
            await seed_history.write(self.setup, self.db, [0], [0], self.anchor)
        self.assertEqual(waits, [0.25, 0.375])
        self.assertEqual(self.progress["committed_messages"], 1250)
        self.assertEqual(self.progress["reduced_batches"], 1)
        self.assertEqual(self.progress["throttle_s"], sum(waits))

    async def test_cancel_during_insert_retains_only_acknowledged_batch(self):
        self.db.execute.side_effect = ["INSERT 0 500", asyncio.CancelledError()]
        with patch.object(asyncio, "sleep", AsyncMock()):
            with self.assertRaises(asyncio.CancelledError):
                await seed_history.write(self.setup, self.db, [0], [0], self.anchor)
        self.assertFalse(self.active)
        self.assertEqual(self.commits, 1)
        self.assertEqual(self.progress["committed_batches"], 1)
        self.assertEqual(self.progress["committed_messages"], 500)

    async def test_unexpected_row_count_rolls_back(self):
        self.db.execute.return_value = "INSERT 0 499"
        with self.assertRaisesRegex(RuntimeError, "Incomplete history batch"):
            await seed_history.write(self.setup, self.db, [0], [0], self.anchor)
        self.assertEqual(self.commits, 0)
        self.assertEqual(self.progress["committed_batches"], 0)

    async def test_only_complete_dataset_passes_verification(self):
        sessions = {"accounts": 1000, "profiles": 1000, "sessions": 300, "valid": True}
        identity = SimpleNamespace(fetchrow=AsyncMock(return_value=sessions))
        chats = range(250)
        rows = []
        for chat in chats:
            length = 100000 if not chat else int(chat > 50)
            rows.append(
                dict(
                    id=chat,
                    kind="direct" if chat else "group",
                    direct=bool(chat),
                    participants=2 if chat else 200,
                    last_event_seq=length,
                    first=1 if length else None,
                    last=length or None,
                    messages=length,
                    valid=True if length else None,
                )
            )
        self.db.fetch = AsyncMock(return_value=rows)
        profile = await seed_history.verify(identity, self.db, chats)
        self.assertEqual((profile["messages"], profile["events"]), (100199, 100199))
        self.assertEqual((profile["empty_direct"], profile["populated_direct"]), (50, 199))
        self.assertEqual(profile["memberships"], 698)
        for row, change in (
            (sessions, {"valid": False}),
            (rows[0], {"last": 100001}),
            (rows[1], {"participants": 1}),
            (rows[51], {"last_event_seq": 0}),
            (rows[249], {"valid": False}),
        ):
            with patch.dict(row, change), self.assertRaises(RuntimeError):
                await seed_history.verify(identity, self.db, chats)
