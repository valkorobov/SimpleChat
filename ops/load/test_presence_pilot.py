import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from compare_presence import compare, evaluate, metrics, pairs, recalculate
from fixture import Stack
from presence_arm64 import overlay
from presence_pilot import errors, run
from presence_probe import install
from topology import client_url


class ConfigTest(unittest.TestCase):
    def test_isolated_go_dsn_and_offline_binary(self):
        with patch.dict(os.environ, {}, clear=True):
            stack = Stack(None)
        self.assertFalse(any(Path(arg).name.startswith("presence") for arg in stack.command))
        self.assertIn("COPY arm64/presence /usr/local/bin/presence", overlay())
        self.assertEqual(
            client_url("shared", "realtime", "realtime", "secret"),
            "postgresql://sc_realtime:secret@db/realtime_db",
        )
        self.assertTrue(
            client_url("shared", "chat", "chat", "secret").startswith("postgresql+asyncpg:")
        )

    def test_session_owner_override(self):
        for owner in ("session", "unknown", ""):
            with (
                self.subTest(owner=owner),
                patch.dict(os.environ, {"LOAD_PRESENCE_SESSION_OWNER": owner}, clear=True),
                self.assertRaises(ValueError),
            ):
                Stack(None)
        for owner in ("identity", "session"):
            with patch.dict(
                os.environ, {"LOAD_SESSION": "go", "LOAD_PRESENCE_SESSION_OWNER": owner}, clear=True
            ):
                self.assertEqual(Stack(None).env["SIMPLECHAT_PRESENCE_SESSION_OWNER"], owner)

    def test_archived_comparison_and_derived_metrics(self):
        for suffix in ("initial", "results"):
            path = Path(__file__).with_name(f"presence-go-{suffix}.json")
            archive = json.loads(path.read_text())
            self.assertEqual(recalculate(archive), archive)
            stable = archive["runs"]["main1B"]["windows"]["stable"]
            values = metrics(stable)
            self.assertEqual(
                values["presence_cpu_s_1k"],
                stable["cpu_s"]["presence"] * 1000 / stable["rpc"]["renewed"],
            )
            self.assertEqual(values["presence_p95_ms"], stable["milliseconds"]["presence"]["p95"])

    def test_missing_traffic_and_lost_renewals(self):
        row = {
            "rpc": {
                "requested": 5310,
                "renewed": 5310,
                "distinct": 300,
                "minimum_per_id": 16,
                "ms": {"renew": {"n": 2900}},
            },
            "wss": 300,
            "pongs": 5310,
            "seconds": 180,
            "read_reasons": {"periodic": 900},
            "operations": {"presence": {"200": 900}},
            "states": {"online": 100, "empty": 200},
            "visits": {"redis": 300, "missing_or_stale": 0, "stale": 0},
        }
        self.assertFalse(errors(row, "stable", 300, True))
        for bad, key in [
            ({"read_reasons": {}}, "missing_reads"),
            ({"operations": {}}, "missing_reads"),
            ({"wss": 299}, "wss"),
            ({"rpc": dict(row["rpc"], renewed=5309)}, "lost_renewals"),
            ({"rpc": dict(row["rpc"], requested=1, renewed=1)}, "unconfirmed"),
            ({"rpc": dict(row["rpc"], distinct=299)}, "unconfirmed"),
            ({"rpc": dict(row["rpc"], minimum_per_id=5)}, "slow_heartbeat"),
            ({"visits": {"redis": 0}}, "redis"),
            ({"states": {"empty": 300}}, "snapshots"),
            ({"between": {"failed": 1}}, "between_failed"),
        ]:
            with self.subTest(key=key):
                self.assertIn(key, errors(row | bad, "stable", 300, True))
        self.assertIn("legacy_heartbeat", errors(row, "stable", 300, False))

    def test_paired_change_not_difference_of_medians(self):
        metrics = compare([(10, 11), (100, 70), (20, 10)])
        self.assertEqual(metrics["delta_pct"], -30)
        self.assertEqual(metrics["by_pair"], [1, -30, -10])
        self.assertFalse(evaluate({"main.idle": {"presence_mib": metrics}})["complete"])

    def test_reduced_results_keep_errors_visible_without_passing_target(self):
        def result(impl, errors):
            return {
                "series": "main",
                "connections": 102,
                "presence": {"source_sha256": impl},
                "storage": {"instances": {}, "binary_sha256": {}, "rootfs_sha256": {}},
                "python_source": "test",
                "offline_arm64": False,
                "windows": {
                    "idle": {"value": 20, "errors": {}},
                    "mixed5": {"value": 10, "errors": errors},
                },
            }

        with (
            patch("compare_presence.validate"),
            patch("compare_presence.metrics", side_effect=lambda w: {"presence_mib": w["value"]}),
        ):
            runs = {"main1A": result("python", {}), "main1B": result("go", {"503": 1})}
            clean = pairs(runs)
            self.assertEqual(list(clean), ["reduced.main.idle"])
            all_windows = pairs(runs, include_failed=True)
            self.assertIn("reduced.main.mixed5", all_windows)
            self.assertFalse(evaluate(all_windows)["complete"])
            with self.assertRaisesRegex(ValueError, "missing paired run"):
                pairs({"main1B": runs["main1B"]})
            runs["main1B"]["connections"] = 300
            with self.assertRaisesRegex(ValueError, "changed connections"):
                pairs(runs)

    def test_record_errors_continues_but_returns_failure(self):
        def child(command, **kwargs):
            dest = Path(command[-1])
            passed = dest.stem != "main1"
            report = {
                "complete": True,
                "passed": passed,
                "presence": {"impl": "go"},
                "owner": kwargs["env"]["LOAD_PRESENCE_SESSION_OWNER"],
                "series": command[command.index("--series") + 1],
                "connections": int(command[command.index("--connections") + 1]),
            }
            dest.write_text(json.dumps(report))
            return SimpleNamespace(returncode=0 if passed else 1)

        with (
            TemporaryDirectory() as output,
            patch("presence_pilot.subprocess.run", side_effect=child),
            patch("presence_pilot.print") as log,
        ):
            args = SimpleNamespace(
                output_dir=Path(output),
                series=["main"],
                block=None,
                ssh="host",
                root="root",
                python="python",
                connections=102,
                offline_arm64=False,
                record_errors=True,
            )
            self.assertEqual(run(args), 1)
            self.assertIn("main1", log.call_args.args)
            self.assertEqual(
                sorted(p.name for p in Path(output).glob("*.json")),
                [f"main{i}.json" for i in range(1, 7)],
            )


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_detects_mismatched_runtime_or_image(self):
        with patch.dict(os.environ, {}, clear=True):
            stack = Stack(None)
        stack.compose = AsyncMock(return_value="container")
        for actual in ("id uvicorn", "other /usr/local/bin/presence"):
            with (
                patch("read_metrics.inspect", side_effect=[actual, "id"]),
                self.assertRaisesRegex(RuntimeError, "Unexpected presence implementation"),
            ):
                await stack.verify_presence()
        with patch(
            "read_metrics.inspect", side_effect=["id /usr/local/bin/presence", "id"]
        ) as inspect:
            meta = await stack.verify_presence()
            self.assertEqual(inspect.await_args.args[-1], f"{stack.name}-presence-go:local")
            self.assertEqual(meta["impl"], "go")
            self.assertEqual(meta["image"], "id")
            self.assertRegex(meta["source_sha256"], "^[0-9a-f]{64}$")

    async def test_only_confirmed_ids_and_failed_disconnect(self):
        class Remote:
            _active = 0

            async def _request(self, method, body):
                return await realtime.post("presence", method, body)

            async def renew(self, connections):
                return connections & set(await self._request("renew", {}))

        async def post(service, method, body):
            if method == "disconnect":
                raise TimeoutError
            if method == "connect":
                raise asyncio.CancelledError
            return [1, 1, 42]

        app = SimpleNamespace(post=lambda *_, **__: lambda f: setattr(app, "drain", f))
        realtime = SimpleNamespace(RemotePresence=Remote, post=post)
        with patch.dict(os.environ, {"LOAD_PROBE_TOKEN": "token"}):
            install(app, realtime)
        self.assertEqual(await Remote().renew({1, 2}), {1})
        with self.assertRaises(TimeoutError):
            await Remote()._request("disconnect", {})
        with self.assertRaises(asyncio.CancelledError):
            await Remote()._request("connect", {})
        data = await app.drain("token")
        self.assertEqual(
            data["counts"],
            {
                "renewed": 1,
                "requested": 2,
                "max_batch": 2,
                "failed": 2,
                "distinct": 1,
                "minimum_per_id": 1,
            },
        )
        self.assertEqual(set(data["us"]), {"renew", "connect", "disconnect"})
        self.assertFalse((await app.drain("token"))["counts"])
