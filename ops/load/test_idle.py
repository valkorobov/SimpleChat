"""Run without Docker via python3 -m unittest discover -s ops/load -p test_idle.py."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import idle


def sample(cpu, memory=8192, read=2, write=3):
    return f"""memory.current {memory}
memory.swap.current 128
io_enabled 1
0::/
usage_usec {cpu}
throttled_usec {cpu // 1000}
anon 1024
file 4096
8:1 rbytes={read} wbytes={write} rios=1 wios=4
8:2 wbytes=17 rbytes=0"""


class TestIdle(unittest.TestCase):
    def test_metrics_and_sampled_peak(self):
        with patch("idle.time.monotonic", side_effect=[2, 4, 6]):
            result = idle.metrics(
                [
                    idle.parse_cgroup(sample(200)),
                    idle.parse_cgroup(sample(500_200, memory=65536)),
                    idle.parse_cgroup(sample(1_000_200, read=20, write=22)),
                ]
            )
        self.assertEqual(result["cpu_percent"], 25)
        self.assertEqual(result["throttled_usec"], 1000)
        self.assertEqual(result["io_bytes"]["8:1"], {"rbytes": 18, "wbytes": 19})
        self.assertEqual(result["io_bytes"]["8:2"]["wbytes"], 0)
        memory = result["memory_bytes"]
        self.assertEqual(memory["start"]["memory.swap.current"], 128)
        self.assertEqual(memory["end"]["anon"], 1024)
        self.assertEqual(memory["sampled_max"], 65536)
        self.assertEqual(memory["samples"], 3)

    def test_missing_data_and_counter_resets(self):
        self.assertIsNone(idle.parse_cgroup("0::/docker/123\nusage_usec 50"))
        self.assertIsNone(idle.parse_cgroup(None))
        self.assertIsNone(idle.metrics([None, None]))
        with patch("idle.time.monotonic", side_effect=[0, 1]):
            first = idle.parse_cgroup("0::/\nusage_usec 40")
            last = idle.parse_cgroup("0::/\nusage_usec 50")
        self.assertIsNone(idle.metrics([first, last])["io_bytes"])
        self.assertIsNone(first["memory"]["file"])
        self.assertIsNone(idle.io_delta({}, {"8:1": {"rbytes": 2}})["8:1"]["rbytes"])
        with self.assertRaises(SystemExit):
            idle.metrics([first, dict(last, cpu=30)])

    def test_stats_reset_does_not_count_as_activity(self):
        result = idle.db_delta(
            {"chat_db": (70, "one"), "media_db": (7, ""), "wal_bytes": (10, "")},
            {"chat_db": (90, "two"), "media_db": (8, ""), "wal_bytes": (50, "")},
        )
        self.assertEqual(result["transactions"], {"chat_db": None, "media_db": 1})
        self.assertEqual(result["wal_bytes"], 40)

    def run_cli(self, *args, restart=False):
        now = 0

        def advance(duration):
            nonlocal now
            now += duration

        def command(*cmd):
            if cmd[:2] == ("docker", "compose"):
                return "example-db-1 db abc"
            if cmd[:2] == ("docker", "inspect"):
                return "later" if restart and now else "first"
            if cmd[:3] == ("docker", "exec", "abc"):
                if cmd[3] == "psql":
                    return f"chat_db|{2 * now}|\nwal_bytes|{15 * now}|"
                return sample(300_000 * now)
            if cmd[0] == "git" or cmd[:2] == ("docker", "version"):
                return "fixture"
            raise AssertionError(cmd)

        output = io.StringIO()
        with (
            patch("sys.argv", ["idle.py", "--seconds", "6", *args]),
            patch("idle.read_command", side_effect=command),
            patch("idle.host", return_value={}),
            patch("idle.time.monotonic", side_effect=lambda: now),
            patch("idle.time.sleep", side_effect=advance),
            redirect_stdout(output),
        ):
            idle.main()
        return output.getvalue()

    def test_text_default_and_same_id_restart(self):
        self.assertIn("30.00%", self.run_cli())
        with self.assertRaisesRegex(SystemExit, "запуска"):
            self.run_cli(restart=True)

    def test_json_and_repeats(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "idle.json"
            text = self.run_cli(
                "--repeat",
                "3",
                "--postgres",
                "--output",
                str(report),
                "--sample-interval",
                "2",
                "--clients",
                "0",
                "--fetch-wait-ms",
                "500",
                "--enabled",
                "apns",
            )
            data = json.loads(report.read_text())
        self.assertIn("Медиана", text)
        self.assertIn("memory.current", text)
        self.assertIn("chat_db 12", text)
        self.assertIn("WAL — 90 байт", text)
        self.assertEqual(len(data["runs"]), 3)
        self.assertEqual(data["summary"]["median"], 30)
        self.assertEqual(
            data["conditions"], {"clients": 0, "enabled": ["apns"], "fetch_wait_ms": 500}
        )
        for row in data["runs"]:
            self.assertEqual(row["postgres"]["transactions"]["chat_db"], 12)
            self.assertEqual(row["postgres"]["wal_bytes"], 90)
            self.assertEqual(row["containers"]["example-db-1"]["memory_bytes"]["samples"], 4)
