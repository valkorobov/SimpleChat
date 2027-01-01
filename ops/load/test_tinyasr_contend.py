import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns
from unittest.mock import patch

from tinyasr import contend


class ContentionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.worker = Path(directory.name) / "control.py"
        self.enterContext(patch.object(contend, "CONTROL", self.worker))

    def test_overlap_uses_clock_offset_and_includes_last_inflight_job(self):
        jobs = [(98, 1e-6), (109, 12e-6), (115, 5e-6), (122, 7e-6), (130, 8e-6)]
        result = contend.overlap(jobs, [10, 30], {"offset_us": 90})
        self.assertEqual(result["jobs_overlapping"], 3)
        self.assertEqual(result["completed_in_window"], 2)
        with self.assertRaises(RuntimeError):
            contend.overlap(jobs, [10, 30], {"offset_us": -90})

    async def test_same_clients_and_two_separate_workers_stopped_by_eof(self):
        self.worker.write_text(
            """import sys
assert sys.argv[1:] == ["busy", "--threads", "1"]
print('{"ready":true}', flush=True)
assert sys.stdin.read() == ""
print('{"ok":true,"seconds":2.5,"text":"not-for-logs"}', flush=True)
"""
        )
        windows = {}

        async def window(name, phase, seconds, **options):
            if phase == "mixed":
                self.assertEqual((seconds, options), (60, {"rate": 5}))
            now = monotonic_ns() // 1000
            windows[name] = {
                "bounds": [now - 100, now],
                "operations": {"list": {"200": 60}, "history": {"200": 60}},
                "errors": {},
            }
            return windows[name]

        await contend.paired(window, {"connections": 102, "clock": {"offset_us": 0}})
        self.assertEqual(list(windows), ["connect", "stable", "A1", "B1", "B2", "A2"])
        for pair in ("1", "2"):
            self.assertIsNone(windows["A" + pair]["asr"])
            self.assertEqual(windows["B" + pair]["asr"]["jobs_overlapping"], 1)
        self.assertNotIn("not-for-logs", str(windows))

    async def test_early_shutdown_invalidates_the_window(self):
        self.worker.write_text("print('{\"ready\":true}', flush=True)\n")
        with self.assertRaisesRegex(RuntimeError, "stopped before"):
            async with contend.busy():
                await asyncio.sleep(0.1)

    async def test_rejects_malformed_and_unsuccessful_output(self):
        for line in (b"secret", b'{"ok":false}', b'{"ok":true,"seconds":NaN}'):
            stream = asyncio.StreamReader()
            stream.feed_data(line)
            stream.feed_eof()
            with self.assertRaises(RuntimeError) as error:
                await contend.completions(stream, [])
            self.assertNotIn("secret", str(error.exception))
