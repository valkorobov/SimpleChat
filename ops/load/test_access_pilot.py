import json
import os
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import access_metrics
import host_guard
from compare_access import NAME, compare
from compare_realtime import archive
from fixture import Stack, environment
from presence_traffic import PresenceTraffic
from read_metrics import stack_pss
from realtime_pilot import jobs, stages
from session_metrics import REALTIME_COUNTERS
from test_realtime_pilot import archived, prepared, stable


def counts():
    return {
        f"{role}_{key}": 0 for role in access_metrics.ROLES for key in access_metrics.fields(role)
    }


def report(owner, cpu):
    run = archived("B")
    del run["variant"]
    run.update(
        access_owner=owner,
        access_errors={},
        access=counts(),
        series="control",
        connections=102,
        pool_limits={"chat": 7, "chat-read": 15, "chat-write": 8},
        realtime={"impl": "go", "image": "test", "owner": "session"},
        passed=True,
        final_queues={"lag": {}},
        close={"errors": {}},
        windows={},
    )
    for phase, seconds, count, rate in stages("control", 102).values():
        w = stable()
        w.update(
            seconds=seconds,
            requested=count,
            wss=count,
            minimum_live=count,
            distinct_ping=count,
            phase=phase,
            rate=rate,
            presence=True,
            access=counts(),
            wss_seconds=seconds * count,
            states={"online": 100, "empty": 2},
            visits={"redis": count, "stale": 0, "missing_or_stale": 0},
        )
        w["cpu_s"].update(dict.fromkeys((*access_metrics.ROLES, "db"), cpu))
        w["pss"] = stack_pss(
            [dict.fromkeys(w["cpu_s"].keys() - {"stack"}, 1024)], access_roles=access_metrics.ROLES
        )
        w["database"] = {"chat_db": 42}
        if phase == "connect":
            w["read_reasons"] = {"ready": count}
            w["sockets"] = {"attempted": count, "ready": count}
            w["rpc"].update(identity_consume=count, realtime_consume=count)
            w["access"]["presence_peers"] = w["access"][owner + "_peers"] = count
        if phase == "mixed":
            w.update(
                accepted=75,
                delivered=75,
                retries=15,
                queues={"lag": {}},
                milliseconds={"elapsed": {"n": 1, "p95": 15000, "p100": 15000}},
                sockets={"hints_expected": 150, "hints_covered": 150},
                operations={"list": {"200": 15}, "history": {"200": 15}},
            )
            w["access"]["realtime_readers"] = w["access"][owner + "_readers"] = 75
        for key, value in w["access"].items():
            run["access"][key] += value
        run["windows"][phase] = w
    return run


class AccessTests(unittest.TestCase):
    def test_isolated_routes_and_credentials(self):
        with patch.dict(os.environ, {"LOAD_CHAT_ACCESS": "chat-read"}, clear=True):
            stack = Stack(None)
            self.assertEqual(stack.read_mode, "off")
            self.assertTrue(stack.reader_enabled)
            self.assertIn("chat-read", stack.command)
            for key in ("CHAT_READ_OWNER", "INBOX_SNAPSHOT_OWNER"):
                self.assertEqual(stack.env["SIMPLECHAT_" + key], "chat")
            for method in ("READERS", "TYPING", "PRESENCE"):
                secret = stack.env[f"SIMPLECHAT_CHAT_READ_{method}_RPC_KEY"]
                self.assertEqual(list(stack.env.values()).count(secret), 1)
        with (
            patch.dict(os.environ, {"LOAD_CHAT_ACCESS": "invalid"}, clear=True),
            self.assertRaises(ValueError),
        ):
            Stack(None)

    def test_scout_and_pair_order(self):
        self.assertEqual(list(stages("scout", 50)), ["connect50", "stable50", "mixed50"])
        self.assertEqual(max(v[2] for v in stages("scout", 100).values()), 100)
        self.assertEqual(stages("main", 102)["transition"], ("transition", 60, 102, None))
        self.assertNotIn("typing", stages("main", 102))
        args = SimpleNamespace(
            access=True, block=2, connections=100, series="scout", access_owner=None
        )
        self.assertEqual(
            list(jobs(args)), [("access-scout100-2B", "chat-read"), ("access-scout100-2A", "chat")]
        )
        args.block = 3
        self.assertEqual(next(jobs(args))[1], "chat")
        args.access_owner = "chat-read"
        self.assertEqual(list(jobs(args)), [("access-scout100-3B", "chat-read")])

    def test_routes_in_flight_and_wrong_owner(self):
        row = counts() | {"realtime_readers": 2, "chat-read_readers": 1}
        diff, errors = access_metrics.routing(row, "chat-read", "mixed")
        self.assertEqual(diff["readers"], 1)
        self.assertFalse(errors)
        self.assertIn("unmatched_readers", access_metrics.routing(row, "chat-read", "final")[1])
        self.assertIn(
            "unexpected_chat-read_readers", access_metrics.routing(row, "chat", "mixed")[1]
        )
        self.assertIn("missing_typing_peer", access_metrics.routing(row, "chat-read", "typing")[1])

    def test_synchronous_pss(self):
        self.assertEqual(
            stack_pss([{"a": 1024, "b": 0}, {"a": 0, "b": 1024}], access_roles=("a", "b"))[
                "access_group"
            ]["peak_mib"],
            1,
        )

    def test_paired_change_excludes_partial_or_different_work(self):
        a, b = report("chat", 3), report("chat-read", 2)
        runs = {"access-control102-1A": a, "access-control102-1B": b}
        result = compare(runs)["control102"]
        self.assertAlmostEqual(result["A"]["mixed"]["combined_cpu_per_1k_messages"]["median"], 160)
        self.assertAlmostEqual(
            result["B-vs-A"]["mixed"]["combined_cpu_per_1k_messages"]["median"], -33.3333
        )
        b["windows"]["mixed"]["sockets"]["hints_covered"] -= 1
        self.assertNotIn("B-vs-A", compare(runs)["control102"])
        b["storage"]["binary_sha256"]["realtime"] = "different"
        with self.assertRaises(ValueError):
            compare(runs)
        b["complete"] = False
        self.assertEqual(
            compare(runs)["control102"]["runs"], {"1A": "unpaired", "1B": "incomplete"}
        )

    def test_prepared_pairs_require_same_fixture_policy_and_build(self):
        a = prepared(report("chat", 3))
        b = prepared(report("chat-read", 2))
        runs = {"access-control102-1A": a, "access-control102-1B": b}
        # Observed time and pressure pauses are not configuration.
        b["preparation"]["seed"] = {"throttle_s": 70, "reduced_batches": 12}
        self.assertIn("B-vs-A", compare(runs)["control102"])
        config = b["preparation"]["config"]
        for key in (
            "version",
            "batch_size",
            "rows_per_second",
            "health_interval_s",
            "health_timeout_s",
        ):
            with self.subTest(key=key), patch.dict(config, {key: config[key] + 1}):
                with self.assertRaisesRegex(ValueError, "preparation"):
                    compare(runs)
        config["io"]["critical_ms"] += 1
        with self.assertRaisesRegex(ValueError, "preparation"):
            compare(runs)
        runs["access-control102-1B"] = report("chat-read", 2)
        with self.assertRaisesRegex(ValueError, "preparation"):
            compare(runs)

    def test_stop_diagnostics_and_unverified_fixtures_are_excluded(self):
        a = prepared(report("chat", 3))
        b = prepared(report("chat-read", 2))
        runs = {"access-control102-1A": a, "access-control102-1B": b}
        setup = b["preparation"]
        for target, override in (
            (b, {"mode": "setup-only"}),
            (b, {"mode": "preflight-only"}),
            (b, {"recovered": True}),
            (b, {"error": "CancelledError"}),
            (b["storage"], {"safety_stop": {"reason": "temperature"}}),
            (b["storage"], {"io": {"stop": {"reason": "io_sample_gap"}}}),
            (b["storage"], {"io": {"missed": 1}}),
            (b["storage"], {"io": {"policy": {"sample_s": 2}}}),
            (setup, {"interrupted_at": "cleanup"}),
            (setup, {"verified": setup["verified"] | {"events": 100198}}),
            (setup, {"messages_before_load": 100248}),
            (setup["config"], {"profile": {}}),
            (setup["config"], {"io": {}}),
            (b, {"preparation": {}}),
        ):
            with self.subTest(override=override), patch.dict(target, override):
                self.assertEqual(
                    compare(runs)["control102"],
                    {"runs": {"1A": "unpaired", "1B": "excluded"}},
                )

    def test_archive_preserves_diagnostics_outside_pairs(self):
        with TemporaryDirectory() as root:
            path = Path(root)
            for name in ("preflight-only", "setup-only-A", "setup-only-B"):
                (path / f"{name}.json").write_text(json.dumps({"complete": True}))
            run = prepared(report("chat", 3))
            for window in run["windows"].values():
                for key in REALTIME_COUNTERS:
                    window["rpc"].setdefault("realtime_" + key, 0)
            (path / "access-control102-1A.json").write_text(json.dumps(run))
            evidence = archive(path, NAME)
            self.assertEqual(
                set(evidence["diagnostics"]), {"preflight-only", "setup-only-A", "setup-only-B"}
            )
            self.assertEqual(set(evidence["runs"]), {"access-control102-1A"})
            self.assertEqual(compare(evidence["runs"])["control102"]["runs"], {"1A": "unpaired"})


class TrafficTests(unittest.IsolatedAsyncioTestCase):
    async def test_guard_during_startup_preserves_cleanup_and_only_safe_fields(self):
        record = {}

        @asynccontextmanager
        async def project(stack, guarded):
            stack.storage_meta = {"guarded": guarded}
            stack.reference_state = ["private-id"]
            try:
                yield
            finally:
                stack.storage_meta["cleaned"] = True
                stack.storage_meta["reference_unchanged"] = True

        async def build(stack, *_):
            host = {"temperature_max_mC": 75000, "unrelated": "secret"}
            await host_guard.check(stack, stack.reference_state, {"host": host})

        with (
            patch.dict(os.environ, {"LOAD_SESSION": "go"}, clear=True),
            patch("storage_guard.project", project),
            patch("host_guard.state", return_value=["private-id"]),
            patch("host_guard.host_status", return_value={}),
            patch.object(Stack, "compose", build),
            self.assertRaisesRegex(RuntimeError, "Thermal"),
        ):
            async with environment(
                None,
                storage=True,
                guard_simplechat=True,
                realtime_probe=True,
                access_probe=True,
                storage_record=record,
            ):
                self.fail("Guard allowed seeding")
        self.assertEqual(
            record,
            {
                "guarded": True,
                "cleaned": True,
                "reference_unchanged": True,
                "safety_stop": {"reason": "temperature", "temperature_max_mC": 75000},
            },
        )

    async def test_negotiating_typing_does_not_schedule_load_writers(self):
        traffic = PresenceTraffic(None, ([], [], [], {}), None, "loopback")
        with patch.object(traffic, "ramp", new=AsyncMock()):
            await traffic.command({"phase": "connect", "typing": True})
        self.assertTrue(traffic.socket_typing)
        self.assertFalse(traffic.typing)
        traffic.tabs[0] = object()
        with self.assertRaisesRegex(ValueError, "Close sockets"):
            await traffic.command({"phase": "connect", "typing": False})

    async def test_typing_pair_rejects_stranger_duplicate_and_wrong_source(self):
        data = [], ["group", "private"], [[], [200, 201]], {(1, 200): uuid4()}
        traffic = PresenceTraffic(None, data, None, "loopback")

        async def send(payload):
            event = json.loads(payload)
            del event["membership_id"]
            event["source"] = str(uuid4())
            traffic.receive_typing(202, event)
            traffic.receive_typing(201, event)
            traffic.receive_typing(201, event)

        traffic.primary[200] = SimpleNamespace(ws=SimpleNamespace(send=send))
        await traffic.typing_pair(1)
        self.assertEqual(traffic.errors, {"unexpected_typing": 4, "invalid_typing": 1})
        self.assertFalse(traffic.pending_typing)

    async def test_reject_unguarded_counters(self):
        stack = Stack(None)
        stack.port = AsyncMock()
        with self.assertRaises(RuntimeError):
            await access_metrics.counters(stack)
        stack.port.assert_not_called()
