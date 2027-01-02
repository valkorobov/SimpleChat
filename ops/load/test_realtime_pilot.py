import os
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import host_guard
import httpx
import pilot_setup
from compare_realtime import comparable, compare, deployment, metrics
from fixture import Stack
from realtime_pilot import validate_window
from realtime_traffic import RealtimeTraffic, first_hint


def stable():
    return {
        "phase": "stable",
        "owner": "session",
        "errors": {},
        "wss": 300,
        "distinct_ping": 300,
        "seconds": 180,
        "duration_s": 180,
        "wss_seconds": 54000,
        "minimum_live": 300,
        "first_loss_s": None,
        "states": {"online": 100, "empty": 200},
        "visits": {"redis": 300, "stale": 0, "missing_or_stale": 0},
        "read_reasons": {"periodic": 900},
        "signals": 0,
        "pongs": 2700,
        "rpc": Counter(
            realtime_presence_renewed=2700,
            realtime_active_checks=27000,
            realtime_active=100,
            session_active=100,
        ),
        "cpu_s": {"identity": 5, "realtime": 54, "session": 1, "stack": 140},
        "pss": {
            "stack": {"start_mib": 800, "end_mib": 850, "peak_mib": 870},
            "services": {
                role: {"start_mib": 50, "end_mib": 60, "peak_mib": 65}
                for role in ("realtime", "identity", "session")
            },
        },
    }


def archived(variant):
    window = stable()
    window["owner"] = "identity"
    window["rpc"]["identity_active"] = window["rpc"].pop("session_active")
    return {
        "complete": True,
        "series": "main",
        "connections": 300,
        "variant": variant,
        "realtime": {"image": "test", "variant": variant, "owner": "identity"},
        "storage": {
            "cleaned": True,
            "reference_unchanged": True,
            "guarded": True,
            "topology": "shared",
            "images": {"realtime": "test"},
            "binary_sha256": {"session": "same"} | ({} if variant == "A" else {"realtime": "go"}),
            "rootfs_sha256": {"session": "same", "realtime": variant},
        },
        "session": {"session_pool_limits": {"identity": 7, "session": 8}, "session": "go"},
        "seed": {"accepted": 50, "errors": {}},
        "extra_rows": 0,
        "windows": {"stable": window},
        "python_source": "same",
    }


def prepared(report):
    setup = pilot_setup.Preparation({})
    setup.data.update(verified=pilot_setup.PROFILE.copy(), messages_before_load=100249)
    return report | {"mode": "workload", "preparation": setup.data, "passed": True}


class PilotTests(unittest.TestCase):
    def test_session_credentials_for_all_http_modes(self):
        for mode in (None, "go", "combined", "split"):
            env = {"LOAD_SESSION": mode} if mode else {}
            with patch.dict(os.environ, env, clear=True):
                stack = Stack(None)
            key = stack.env["SIMPLECHAT_SESSION_REALTIME_RPC_KEY"]
            self.assertEqual(len(key), 64)
            self.assertEqual(list(stack.env.values()).count(key), 1)
            self.assertNotIn("session", stack.command)

    def test_standalone_go_measurements(self):
        current = archived("B")
        del current["variant"]
        current["realtime"] = {"impl": "go", "image": "test", "owner": "session"}
        current["windows"]["stable"] = stable()
        values = compare({"main300-1": current})["main300"]["go"]["stable"]
        self.assertEqual(values["realtime_cpu_pct"]["median"], 30)
        current["windows"]["stable"]["rpc"]["identity_active"] = 1
        with self.assertRaises(ValueError):
            deployment(current)

    def test_prepared_runs_require_compatible_verified_work(self):
        run = archived("B")
        del run["variant"]
        run["realtime"] = {"impl": "go", "image": "test", "owner": "session"}
        run["windows"]["stable"] = stable()
        a, b = prepared(run), prepared(run)
        runs = {"main300-1": a, "main300-2": b}
        metric = "realtime_cpu_pct"
        self.assertEqual(compare(runs)["main300"]["go"]["stable"][metric]["n"], 2)
        b["preparation"]["config"]["rows_per_second"] += 1
        with self.assertRaisesRegex(ValueError, "preparation"):
            compare(runs)
        b["passed"] = False
        self.assertEqual(compare(runs)["main300"]["go"]["stable"][metric]["n"], 1)
        a["recovered"] = True
        self.assertFalse(compare(runs))

    def test_coalesced_cursor(self):
        frames = [(7, 1), (3, 3), (8, 4), (9, 5)]
        self.assertEqual(first_hint(frames, 5, 2), 4)
        self.assertEqual(first_hint(frames, 8, 2), 4)
        self.assertIsNone(first_hint(frames, 10, 2))

    def test_heartbeat_and_population(self):
        self.assertFalse(validate_window(stable(), 300, True))
        self.assertIn("heartbeat", validate_window(stable() | {"distinct_ping": 299}, 300, True))
        self.assertIn(
            "population_changed", validate_window(stable() | {"minimum_live": 299}, 300, True)
        )
        self.assertIn("unexpected_presence", validate_window(stable(), 300, False))
        window = stable()
        window["rpc"]["realtime_active_checks"] = 20000
        self.assertIn("slow_checks", validate_window(window, 300, True))

    def test_correct_units(self):
        row = metrics(stable())
        self.assertEqual(row["realtime_cpu_per_1k_wss_s"], 1)
        self.assertEqual(row["combined_end_mib"], 180)
        self.assertEqual(row["realtime_cpu_pct"], 30)

    def test_comparison(self):
        a, b = archived("A"), archived("B")
        b["windows"]["stable"]["cpu_s"]["realtime"] = 27
        rows = {"main300-1A": a, "main300-1B": b}
        result = compare(rows)["main300"]["B-vs-A"]["stable"]
        self.assertEqual(result["realtime_cpu_per_1k_wss_s"]["median"], -50)
        b["windows"]["stable"]["first_loss_s"] = 0.0
        self.assertFalse(comparable(b, "stable"))
        self.assertFalse(compare(rows))
        b["storage"]["binary_sha256"]["session"] = "wrong"
        with self.assertRaises(ValueError):
            compare(rows)

    def test_routes_and_safety(self):
        report = archived("A")
        report["windows"]["stable"]["rpc"]["session_active"] = 1
        with self.assertRaises(ValueError):
            deployment(report)
        report = archived("B")
        report["storage"]["reference_unchanged"] = False
        with self.assertRaises(ValueError):
            deployment(report)

    def test_require_all_authorized_hints(self):
        a = archived("A")
        row = a["windows"]["mixed"] = stable() | {
            "seconds": 60,
            "phase": "mixed",
            "accepted": 300,
            "delivered": 300,
            "retries": 60,
            "operations": {"history": {"200": 60}, "list": {"200": 60}},
            "sockets": {"hints_covered": 600, "hints_expected": 600},
            "queues": {"lag": {"realtime.v1": 0}},
        }
        self.assertFalse(comparable(a, "mixed"))
        row["sockets"] = {"hints_covered": 3570, "hints_expected": 3570}
        self.assertTrue(comparable(a, "mixed"))
        row["queues"]["lag"]["realtime.v1"] = 1
        self.assertFalse(comparable(a, "mixed"))


class FailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_recreate_the_realtime_container_of_a_disposable_fixture(self):
        with patch.dict(os.environ, {"LOAD_SESSION": "go"}, clear=True):
            stack = Stack(None)
        stack.compose = AsyncMock()
        stack.verify_realtime = AsyncMock(return_value={"impl": "go", "owner": "session"})
        stack.storage = False
        with self.assertRaises(RuntimeError):
            await stack.restart_realtime()
        stack.realtime_probe = True
        stack.storage = True
        with self.assertRaises(RuntimeError):
            await stack.restart_realtime()
        stack.storage = False
        await stack.restart_realtime()
        stack.compose.assert_awaited_once_with(
            "up", "-d", "--wait", "--no-deps", "--no-build", "--force-recreate", "realtime"
        )
        self.assertEqual(stack.realtime_metadata["owner"], "session")

    async def test_list_failure_is_aggregated_and_scoped_to_its_window(self):
        def slow_snapshot(_):
            return httpx.Response(
                503,
                headers={
                    "X-Load-List-Failure": "resolve_inbox/complete/response/200/41/581,snapshot/headers/timeout/0/27/4000001",
                    "X-Another-Header": "sensitive",
                },
            )

        async with httpx.AsyncClient(
            base_url="https://test", transport=httpx.MockTransport(slow_snapshot)
        ) as http:
            traffic = RealtimeTraffic(http, ([{}], [], [], {}), None, "localhost:1234")
            self.assertIsNone(await traffic.api(0, "/chats", operation="list"))
            self.assertEqual(len(traffic.list_failures), 1)
            self.assertEqual(traffic.list_failures[0]["attempts"][-1]["op"], "snapshot")
            self.assertNotIn("sensitive", str(traffic.list_failures))
            traffic.reset_window()
            self.assertEqual(traffic.list_failures, [])

    async def test_first_failed_probe_stops_even_while_docker_reports_healthy(self):
        stack = SimpleNamespace(realtime_probe=True, storage_meta={})
        with patch(
            "host_guard.inspect", side_effect=["id", "id 0 true healthy 1 /simplechat-session-1"]
        ):
            with self.assertRaisesRegex(RuntimeError, "health check"):
                await host_guard.state(stack)
        self.assertEqual(
            stack.storage_meta["reference_failure"],
            {"container": "simplechat-session-1", "failed_checks": 1},
        )
        with patch(
            "host_guard.inspect", side_effect=["id", "id 0 true healthy 0 /simplechat-session-1"]
        ):
            self.assertEqual(await host_guard.state(stack), ["id 0 true healthy"])
