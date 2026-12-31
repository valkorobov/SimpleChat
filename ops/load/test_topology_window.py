"""Exercise topology timing and CLI gates without running a Compose project."""

import asyncio
import unittest
from contextlib import redirect_stderr
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import topology_window as timing
from inbox import parse_args


def fixture(case="write", n=20):
    return {"case": case, "scheduled": n, "settle": {"notifications": 7}}


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cold_read_only_persists_wait_categories(self):
        started = asyncio.Event()

        async def sample(sql):
            self.assertNotIn("query", sql)
            started.set()
            return [
                {"reader": True, "wait": "running"},
                {"reader": False, "wait": "IO.DataFileRead"},
            ]

        stack = SimpleNamespace(databases={"chat": SimpleNamespace(fetch=sample)})
        report = {}
        async with timing.warmup_activity(stack, report):
            await started.wait()
        self.assertEqual(
            report["warmup_activity"],
            [{"polls": 1, "reader": {"running": 1}, "maintenance": {"IO.DataFileRead": 1}}],
        )

    def test_marker_accounts_for_ssh_transit_and_clock_error(self):
        for complete in (True, False):
            result = fixture()
            tail = timing.NotificationTail(None, result)
            tail.origin = 30.011
            row = result["notification_tail"] = dict(
                lower_ms=0, first_ms=2, upper_ms=2 if complete else 220, complete_first=complete
            )
            tail.adjust_clock({"estimated_end_us": 30_000_000, "uncertainty_us": 3000})
            self.assertEqual(row["marker_ms"], [8, 14])
            self.assertEqual(row["lower_ms"], 0 if complete else 8)
            self.assertEqual(row["upper_ms"], 16 if complete else 234)

    def test_synthetic_counts_include_preexisting_rows_and_partial_groups(self):
        for case, n, new in (
            ("private", 600, 600),
            ("write", 1, 199),
            ("write", 20, 218),
            ("list", 21, 417),
            ("combined", 600, 6540),
        ):
            with self.subTest(case=case, n=n):
                tail = timing.NotificationTail(None, fixture(case, n))
                self.assertEqual(tail.expected, 7 + new)

    async def test_complete_first_poll_is_an_upper_bound(self):
        result = fixture()
        tail = timing.NotificationTail(AsyncMock(), result)
        tail.conn.fetchval.return_value = tail.expected
        with patch.object(timing, "monotonic", side_effect=[10, 10.001, 10.012]):
            tail.start()
            await tail.finish(tail.expected)
        self.assertEqual(
            result["notification_tail"],
            {
                "pending_first": 0,
                "first_ms": 12,
                "complete_first": True,
                "lower_ms": 0,
                "upper_ms": 12,
                "polls": 1,
            },
        )

    async def test_completion_interval_includes_previous_poll_and_slow_queries(self):
        result = fixture()
        tail = timing.NotificationTail(AsyncMock(), result)
        tail.conn.fetchval.side_effect = [220, 222, 225]
        with (
            patch.object(
                timing,
                "monotonic",
                side_effect=[10, 10.005, 10.025, 10.205, 10.455, 10.456, 10.47],
            ),
            patch.object(timing.asyncio, "sleep") as sleep,
        ):
            tail.start()
            await tail.finish(225)
        self.assertAlmostEqual(sleep.await_args_list[0].args[0], 0.18)
        self.assertEqual(sleep.await_args_list[1].args[0], 0)
        self.assertEqual(
            result["notification_tail"],
            {
                "pending_first": 5,
                "first_ms": 25,
                "complete_first": False,
                "lower_ms": 205,
                "upper_ms": 470,
                "polls": 3,
            },
        )

    async def test_reject_inconsistent_audit_and_excess_rows(self):
        tail = timing.NotificationTail(AsyncMock(), fixture())
        with self.assertRaisesRegex(RuntimeError, "fan-out"):
            await tail.finish(tail.expected - 1)
        tail.conn.fetchval.return_value = tail.expected + 1
        tail.start()
        with self.assertRaisesRegex(RuntimeError, "count"):
            await tail.finish(tail.expected)
        self.assertNotIn("notification_tail", tail.result)

    async def test_timeout_cancels_pending_observation_without_reporting_success(self):
        async def blocked(_query):
            await asyncio.Event().wait()

        tail = timing.NotificationTail(SimpleNamespace(fetchval=blocked), fixture())
        tail.start()
        deadline = asyncio.timeout
        with (
            patch.object(timing.asyncio, "timeout", side_effect=lambda _: deadline(0)),
            self.assertRaises(TimeoutError),
        ):
            await tail.finish(tail.expected)
        self.assertTrue(tail.task.cancelled())
        self.assertNotIn("notification_tail", tail.result)

    async def test_observer_uses_notifications_host_and_closes_on_interruption(self):
        for mode, service in (
            ("shared", "db"),
            ("chat", "db"),
            ("chat-notifications", "db-notifications"),
        ):
            stack = SimpleNamespace(
                storage_topology=mode,
                port=AsyncMock(return_value=9101),
                env={"LOAD_DB_PASSWORD": "test"},
            )
            conn = AsyncMock()
            with (
                patch.object(timing.asyncpg, "connect", return_value=conn) as connect,
                self.assertRaises(asyncio.CancelledError),
            ):
                async with timing.notification_tail(stack, fixture()) as tail:
                    tail.start()
                    raise asyncio.CancelledError
            stack.port.assert_awaited_once_with(service, 5432)
            settings = connect.await_args.kwargs
            self.assertEqual(settings["database"], "notifications_db")
            self.assertEqual(settings["server_settings"]["default_transaction_read_only"], "on")
            conn.close.assert_awaited_once()
            self.assertTrue(tail.task.cancelled())

    async def test_legacy_load_has_no_extra_observer(self):
        stack = SimpleNamespace(storage_topology=None)
        with patch.object(timing.asyncpg, "connect") as connect:
            async with timing.notification_tail(stack, {}) as tail:
                self.assertIsNone(tail)
        connect.assert_not_awaited()


class CheckpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_uses_one_connection_per_cluster(self):
        db = {"identity": AsyncMock(), "notifications": AsyncMock(), "chat": AsyncMock()}
        db["identity"].fetchrow.return_value = (4, "a")
        db["chat"].fetchrow.return_value = (2, "b")
        stack = SimpleNamespace(
            pg_owners={"db": ("identity", "notifications"), "db-chat": ("chat",)},
            databases=db,
        )
        self.assertEqual(await timing.checkpoints(stack), {"db": (4, "a"), "db-chat": (2, "b")})
        db["notifications"].fetchrow.assert_not_awaited()

    async def test_waits_until_every_instance_completed_a_checkpoint(self):
        before = {"db": (4, "a"), "db-chat": (2, "b")}
        with (
            patch.object(
                timing,
                "checkpoints",
                side_effect=[
                    {"db": (5, "a"), "db-chat": (2, "b")},
                    {"db": (6, "a"), "db-chat": (3, "b")},
                ],
            ),
            patch.object(timing, "monotonic", side_effect=[10, 10.01, 15.02]),
            patch.object(timing.asyncio, "sleep") as sleep,
        ):
            status = await timing.wait_checkpoints(None, before)
        sleep.assert_awaited_once_with(5)
        self.assertEqual(
            status, {"seconds": 5.02, "done": {"db": 2, "db-chat": 1}, "complete": True}
        )

    async def test_deadline_keeps_missing_checkpoint_visible(self):
        before = {"db": (4, "a"), "db-chat": (2, "b")}
        with (
            patch.object(timing, "checkpoints", return_value=before | {"db": (5, "a")}),
            patch.object(timing, "monotonic", side_effect=[10, 729.5, 730]),
            patch.object(timing.asyncio, "sleep") as sleep,
        ):
            status = await timing.wait_checkpoints(None, before)
        sleep.assert_awaited_once_with(0.5)
        self.assertEqual(
            status, {"seconds": 720, "done": {"db": 1, "db-chat": 0}, "complete": False}
        )

    async def test_counter_decrease_or_new_reset_time_invalidates_window(self):
        for now in [(3, "a"), (5, "b")]:
            with (
                patch.object(timing, "checkpoints", return_value={"db": now}),
                self.assertRaisesRegex(RuntimeError, "reset"),
            ):
                await timing.wait_checkpoints(None, {"db": (4, "a")})


class TopologyArguments(unittest.TestCase):
    base = "--output result --strict --messages-per-second 10 --cases write"
    checkpoint = (
        "--diagnostics --storage-diagnostics --after-checkpoint --pairs 2 --storage-topology chat"
    )

    def test_control_and_diagnostic_modes(self):
        self.assertIsNone(parse_args((self.base + " --storage").split()).storage_topology)
        for name in ("shared", "chat", "chat-notifications"):
            options = parse_args(f"{self.base} --storage --storage-topology {name}".split())
            self.assertEqual(options.storage_topology, name)
            self.assertFalse(options.after_checkpoint)
        args = parse_args(f"{self.base} {self.checkpoint}".split())
        self.assertTrue(args.storage)
        self.assertTrue(args.after_checkpoint)

    def test_unsafe_or_unmatched_runs_are_rejected(self):
        for arguments in (
            "--storage-topology chat",
            "--storage --storage-topology unknown",
            "--storage --storage-settle-seconds 30",
            "--storage --storage-topology chat --storage-settle-seconds 121",
            "--storage --storage-topology shared --remote-generator",
            "--storage --storage-topology chat --after-checkpoint --pairs 2",
            "--diagnostics --storage-diagnostics --after-checkpoint --pairs 2",
            self.checkpoint + " --pairs 1",
            self.checkpoint + " --pairs 3",
            self.checkpoint + " --cases combined",
            self.checkpoint + " --cases write,list",
            self.checkpoint + " --messages-per-second 5,10",
        ):
            with (
                self.subTest(arguments=arguments),
                redirect_stderr(StringIO()),
                self.assertRaises(SystemExit),
            ):
                parse_args(f"{self.base} {arguments}".split())
