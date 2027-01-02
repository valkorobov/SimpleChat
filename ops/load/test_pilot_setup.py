"""Diagnostics must never admit a generator or hide an interrupted attempt."""

import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import host_guard
import pilot_setup
import read_metrics
import realtime_pilot as pilot
import remote_load
import storage_guard


def arguments(*options):
    argv = ["pilot", "--ssh", "test", "--root", "dir", "--output-dir", "out", *options]
    with patch.object(sys, "argv", argv):
        return pilot.arguments()


def routed_stack():
    return SimpleNamespace(
        session_mode="go",
        read_mode="both",
        chat_workers=1,
        send_concurrency=4,
        profile_owner="profile",
        session_metadata={},
        realtime_metadata={},
        source="python",
        presence_metadata={},
        access_owner="chat",
        pool_limits={},
        env={
            "SIMPLECHAT_PRESENCE_SESSION_OWNER": "session",
            "SIMPLECHAT_PROFILE_SESSION_OWNER": "session",
        },
    )


class DiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def test_exactly_one_diagnostic_job(self):
        for options, name, owner in (
            (["--preflight-only"], "preflight-only", "chat"),
            (["--access", "--setup-only"], "setup-only-A", "chat"),
            (
                ["--access", "--setup-only", "--access-owner", "chat-read"],
                "setup-only-B",
                "chat-read",
            ),
        ):
            args = arguments(*options)
            self.assertIsNone(args.connections)
            self.assertEqual(list(pilot.jobs(args)), [(name, owner)])
        for invalid in (
            ["--connections", "50"],
            ["--series", "scout"],
            ["--block", "1"],
            ["--record-errors"],
            ["--setup-only"],
            ["--seed-rate", "0"],
            ["--access", "--access-owner", "chat-read"],
        ):
            with self.subTest(invalid=invalid), patch("sys.stderr"), self.assertRaises(SystemExit):
                arguments("--preflight-only", *invalid)

    async def test_no_traffic_in_either_diagnostic_mode(self):
        @asynccontextmanager
        async def fake_environment(*args, setup, storage_record, **kwargs):
            stack = routed_stack()
            if not setup.preflight:
                setup.data["verified"] = pilot_setup.PROFILE.copy()
            yield None, None, None, None, stack if not setup.preflight else None
            self.assertFalse(setup.report["complete"])
            storage_record.update(cleaned=True, reference_unchanged=True, io={"stable": True})

        for mode in ("preflight-only", "setup-only"):
            args = arguments("--access", "--" + mode)
            with (
                tempfile.TemporaryDirectory() as folder,
                patch.object(pilot, "environment", fake_environment),
                patch.object(pilot_setup.Preparation, "settle") as settle,
                patch.object(remote_load, "coordinator_guard", nullcontext),
                patch.object(remote_load, "initialize") as init,
                patch.object(pilot, "request") as traffic,
                patch("builtins.print"),
            ):
                args.output = Path(folder) / "report.json"
                self.assertEqual(await pilot.coordinate(args), 0)
                data = json.loads(args.output.read_text())
                self.assertTrue(data["passed"])
                self.assertEqual(data["mode"], mode)
                self.assertFalse(data["windows"])
                init.assert_not_called()
                traffic.assert_not_called()
                if mode == "setup-only":
                    settle.assert_awaited_once_with("after_seed")
                else:
                    settle.assert_not_called()

    async def test_no_measurements_until_all_seed_pairs_exist(self):
        stack = routed_stack()
        stack.databases = {"identity": AsyncMock()}
        stack.databases["identity"].fetchval.return_value = 1700
        args = arguments("--series", "scout", "--access", "--connections", "50")
        report = {}
        setup = pilot_setup.Preparation(report)
        setup.data["verified"] = pilot_setup.PROFILE.copy()
        chat = AsyncMock()
        chat.fetchval.return_value = 100248
        with (
            patch.object(setup, "settle"),
            patch.object(remote_load, "initialize"),
            patch.object(remote_load, "clock_offset"),
            patch.object(pilot, "request", return_value={"errors": {}, "accepted": 50}) as request,
            patch.object(pilot, "drain", return_value={"lag": {}}) as drain,
            patch.object(pilot, "measure") as measure,
            self.assertRaisesRegex(RuntimeError, "message count"),
        ):
            await pilot.exercise(args, report, setup, stack, chat, None, None)
        request.assert_awaited_once_with("seed", 10)
        drain.assert_awaited_once_with(stack)
        measure.assert_not_called()
        self.assertEqual(setup.data["messages_before_load"], 100248)

    async def test_migrations_share_monotonic_timeline_with_setup(self):
        setup = pilot_setup.Preparation({})
        stack = SimpleNamespace(setup=setup, compose=AsyncMock(return_value="a b"))
        rows = (
            "migrate 2027-01-02T10:00:02.5001Z 2027-01-02T10:00:05.0001Z\n"
            "db 2027-01-02T10:00:00Z 0001-01-01T00:00:00Z"
        )
        with patch.object(storage_guard, "inspect", return_value=rows):
            await storage_guard.startup_times(stack)
        timings = setup.data["containers"]
        self.assertEqual(timings["migrate"]["duration_s"], 2.5)
        self.assertEqual(timings["migrate"]["start_us"] - timings["db"]["start_us"], 2500100)
        self.assertNotIn("duration_s", timings["db"])

    async def test_cancelled_before_window_keeps_first_stop_and_cleanup(self):
        async def cancel(args, report):
            report["stage"] = "cleanup"
            report["storage"] = {
                "safety_stop": {"stage": "seed_history", "reason": "io_stalled"},
                "cleaned": True,
            }
            raise asyncio.CancelledError

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(remote_load, "coordinator_guard", nullcontext),
            patch.object(pilot, "benchmark", cancel),
        ):
            args = arguments("--setup-only")
            args.output = Path(folder) / "out.json"
            with self.assertRaises(asyncio.CancelledError):
                await pilot.coordinate(args)
            data = json.loads(args.output.read_text())
            self.assertEqual(data["stage"], "seed_history")
            self.assertTrue(data["storage"]["cleaned"])
            self.assertFalse(data["passed"] or data["complete"])

    async def test_session_and_global_budgets_are_independent(self):
        setup = pilot_setup.Preparation({})
        conn = AsyncMock()
        conn.fetchval.return_value = 301
        await setup.require_time(conn, 300)
        with (
            patch.object(pilot_setup, "monotonic", return_value=setup.started + 10),
            self.assertRaises(RuntimeError),
        ):
            setup.check_budget(300)
        conn.fetchval.return_value = 299
        with self.assertRaises(RuntimeError):
            await setup.require_time(conn, 300)
        conn.fetchval.return_value = 1800
        setup.started -= 1400
        with self.assertRaises(RuntimeError):
            await setup.require_time(conn, 300)

    async def test_timed_out_cleanup_cannot_mask_first_cause(self):
        stack = SimpleNamespace(storage_meta={"safety_stop": {"reason": "temperature"}})
        with (
            patch.object(storage_guard, "CLEANUP_BUDGET", 0.01),
            patch.object(storage_guard, "cleanup", new=lambda _: asyncio.sleep(5)),
            self.assertRaisesRegex(RuntimeError, "cleanup"),
        ):
            await storage_guard.bounded_cleanup(stack)
        self.assertEqual(stack.storage_meta["safety_stop"]["reason"], "temperature")
        self.assertEqual(stack.storage_meta["cleanup_error"], "TimeoutError")
        self.assertFalse(stack.storage_meta.get("cleaned"))


class ReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_boundary_and_already_recovered_failure(self):
        first = "private 0 true healthy 0 /simplechat-inbox-1|t0=-1|t1=0"
        stack = SimpleNamespace(storage_meta={})
        with patch.object(
            host_guard,
            "inspect",
            side_effect=[
                "id",
                first,
                "id",
                first + "|t2=0",
                "id",
                first + "|t2=0|t3=-1|t4=0",
                "id",
                first + "|t2=0|t3=-1|t4=0|t5=0",
            ],
        ) as inspect:
            baseline = await host_guard.state(stack)
            self.assertEqual(await host_guard.state(stack), baseline)
            with self.assertRaisesRegex(RuntimeError, "health check"):
                await host_guard.state(stack)
            self.assertEqual(await host_guard.state(stack), baseline)
        template = inspect.await_args.args[3]
        self.assertIn('index .State "Health"', template)
        self.assertNotIn(".Output", template)
        self.assertNotIn("private", json.dumps(stack.storage_meta))
        self.assertEqual(stack.storage_meta["safety_stop"]["reason"], "reference_health")

    async def test_missing_boundary_is_not_success(self):
        stack = SimpleNamespace(storage_meta={}, probe_history={"id": "old"})
        with (
            patch.object(
                host_guard, "inspect", side_effect=["id", "id 0 true healthy 0 /name|new=0"]
            ),
            self.assertRaises(RuntimeError),
        ):
            await host_guard.state(stack)
        self.assertEqual(stack.storage_meta["safety_stop"]["reason"], "health_gap")

    async def test_incomplete_host_observation_blocks_a_pilot(self):
        counters = {"pswpin": 1, "pswpout": 2}
        for values in ([{}], [counters, {"pswpin": 0, "pswpout": 2}], [counters, counters]):
            stack = SimpleNamespace(storage_meta={}, setup=SimpleNamespace(current="background"))
            with (
                patch.object(host_guard, "host_memory", return_value={"MemAvailable": 2**30}),
                patch.object(host_guard, "swap_pages", side_effect=values),
                self.assertRaises(RuntimeError),
            ):
                async with host_guard.protect(stack, ["reference"]):
                    self.fail("Missing host observation admitted")
            self.assertEqual(stack.storage_meta["safety_stop"]["reason"], "host_observation")

    async def test_hung_docker_is_killed_and_reported(self):
        stack = SimpleNamespace(storage_meta={})
        proc = SimpleNamespace(returncode=None, kill=lambda: setattr(proc, "returncode", -9))

        async def communicate():
            if proc.returncode is None:
                await asyncio.sleep(10)
            return b"", None

        proc.communicate = communicate
        with (
            patch.object(host_guard, "HEALTH_TIMEOUT", 0.01),
            patch.object(read_metrics, "docker", return_value=proc),
            self.assertRaisesRegex(RuntimeError, "timed out"),
        ):
            await host_guard.state(stack)
        self.assertEqual(proc.returncode, -9)
        self.assertEqual(stack.storage_meta["safety_stop"]["reason"], "docker_timeout")
