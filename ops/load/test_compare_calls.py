"""Small complete series, with one failure at a time."""

import json
import tempfile
import unittest
from pathlib import Path

from compare_calls import PROFILES, ROLES, compare, describe


def fake_run(path, roles, profile, index):
    tag = path.stem
    usage = dict.fromkeys(roles, 1)
    memory = {role: {"pss_end_mib": 100, "peak_mib": 110} for role in roles}
    resources = {"stack_cpu_percent": len(roles), "cpu_percent": usage}
    if profile in ("on", "off"):
        containers = {}
        for role in roles:
            path.with_name(f"{tag}-{role}.mem").write_text("Rss: 2048 kB\nPss: 1024 kB\n")
            containers[f"example-{role}-1"] = {
                "cpu_percent": 1,
                "memory_bytes": {"end": {"anon": 1, "memory.current": 2, "file": 1}},
            }
        path.with_suffix(".redis").write_text(
            "total_commands_processed:45\ntotal_commands_processed:60\n"
        )
        return {
            "system": "Darwin",
            "release": "27",
            "architecture": "arm64",
            "logical_cpus": 18,
            "docker_server": "29",
            "sample_interval": None,
            "seconds": 90,
            "conditions": {"clients": 0, "wss": 0},
            "runs": [
                {
                    "started_utc": tag,
                    "containers": containers,
                    "cpu_percent": len(roles),
                    "postgres": {"transactions": dict.fromkeys(range(7), 100), "wal_bytes": index},
                }
            ],
        }
    if profile in ("direct", "relay"):
        peer = {
            "route": profile,
            "accept_to_connected_ms": 5,
            "accept_to_audio_ms": 50,
            "accept_to_video_ms": 100,
        }
        return {
            "project": "excluded",
            "ok": True,
            "owner": roles[-1],
            "seconds_per_phase": 1,
            "phases": [
                {
                    "ok": True,
                    "name": name,
                    "started_at_ms": tag,
                    "peers": [peer, peer],
                    "messages": [{"ack_ms": index, "delivery_ms": 10}],
                    "create_to_hint_ms": 3,
                    "reconnect_ms": 100,
                    "resources": {**resources, "complete": True, "rss": memory},
                }
                for name in ("chat", "audio", "video")
            ],
        }
    data = json.loads(Path(__file__).with_name("services-nine-smoke.json").read_text())
    active = profile == "stress"
    for field in ("call.create_hint", "call.accept_to_answer", "call.reconnect"):
        data["milliseconds"][field] = {"n": 1, "p95": 10}
    return data | {
        "profile": "stress",
        "active_call": active,
        "call_attempts": int(active),
        "call_completed": int(active),
        "violations": [],
        "http_failures": [],
        "resources": {**resources, "memory": memory},
        "cgroup_memory_bytes": {role: {"anon": 2**20} for role in roles},
        "finished_utc": tag,
    }


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        for version, roles in ROLES.items():
            for profile in PROFILES:
                for index in range(1, 4):
                    path = self.directory / f"{version}-{profile}{index}.json"
                    path.write_text(json.dumps(fake_run(path, roles, profile, index)))

    def test_comparison(self):
        result = compare(self.directory)
        self.assertNotIn("excluded", json.dumps(result))
        self.assertEqual(result["missing_cgroup_samples"], {})
        phases = result["phases"]
        self.assertEqual(phases["off"]["wal_bytes"]["a"], [2, 1, 3])
        self.assertEqual(phases["on"]["redis_commands"]["a"], [15, 15, 15])
        self.assertEqual(phases["off"]["realtime_calls_pss_mib"]["delta"], 1)
        self.assertEqual(phases["direct.video"]["ack_ms"]["b"], {"n": 3, "median": 2, "p95": 3})
        self.assertEqual(phases["relay.audio"]["accept_to_audio_ms"]["a"]["n"], 6)
        self.assertEqual(phases["stress"]["call.reconnect_ms"]["a"]["n"], 3)
        self.assertNotIn("call.reconnect_ms", phases["text"])

    def test_partial_cgroup_memory_never_becomes_a_smaller_total(self):
        path = self.directory / "b-on2.json"
        report = json.loads(path.read_text())
        rows = report["runs"][0]["containers"]
        rows["example-calls-1"]["memory_bytes"]["end"]["file"] = None
        del rows["example-realtime-1"]["memory_bytes"]["end"]["anon"]
        path.write_text(json.dumps(report))
        output = compare(self.directory)
        coverage = output["missing_cgroup_samples"]["on"]["b"]
        self.assertEqual(
            coverage,
            {
                "stack_file_mib": 1,
                "stack_anon_mib": 1,
                "realtime_calls_anon_mib": 1,
            },
        )
        idle = output["phases"]["on"]
        for field in coverage:
            self.assertIsNone(idle[field]["b"])
            self.assertIsNotNone(idle[field]["a"])
            self.assertNotIn("delta", idle[field])
        for field in ("stack_memory.current_mib", "realtime_calls_pss_mib", "stack_cpu_pct"):
            self.assertIn("delta", idle[field])

    def test_missing_cgroup_snapshot_preserves_pss_and_cpu(self):
        path = self.directory / "b-stress1.json"
        report = json.loads(path.read_text())
        report["cgroup_memory_bytes"] = {"realtime": None}
        path.write_text(json.dumps(report))
        output = compare(self.directory)
        self.assertEqual(
            output["missing_cgroup_samples"]["stress"]["b"]["realtime_calls_anon_mib"], 2
        )
        phase = output["phases"]["stress"]
        self.assertEqual(phase["realtime_calls_anon_mib"], {"a": [1, 1, 1], "b": None})
        self.assertEqual(phase["realtime_calls_pss_mib"]["delta"], 100)
        self.assertEqual(phase["stack_cpu_pct"]["delta"], 1)

    def test_missing_and_failed_runs(self):
        for name, changes in (
            ("a-off2", {"seconds": 89}),
            ("b-on1", {"architecture": "amd64"}),
            ("b-direct2", {"owner": "realtime"}),
            ("a-relay1", {"ok": False}),
            ("b-stress1", {"errors": {"unexpected": 1}}),
            ("b-text1", {"accepted": 1}),
            ("a-text2", {"smoke": False}),
            ("b-stress2", {"finished_utc": "b-stress1"}),
            ("a-stress1", {"call_completed": 0}),
        ):
            with self.subTest(name=name):
                path = self.directory / f"{name}.json"
                initial = path.read_text()
                path.write_text(json.dumps(json.loads(initial) | changes))
                with self.assertRaises(ValueError):
                    compare(self.directory)
                path.write_text(initial)
        with self.assertRaisesRegex(ValueError, "a-off4.json"):
            compare(self.directory, 4)

    def test_delta_uses_pairing_and_never_treats_missing_pss_as_zero(self):
        self.assertEqual(describe({"a": [1, 10, 4], "b": [10, 12, 4]}, True)["delta"], 2)
        self.assertEqual(describe({"a": [10], "b": [None]}, False), {"a": 10, "b": None})
        (self.directory / "b-on2-calls.mem").write_text("Rss: 2048 kB\n")
        result = compare(self.directory)["phases"]["on"]
        self.assertEqual(result["realtime_calls_pss_mib"], {"a": [1, 1, 1], "b": None})
        self.assertIn("delta", result["realtime_calls_anon_mib"])


if __name__ == "__main__":
    unittest.main()
