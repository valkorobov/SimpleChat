"""Verify windowed accounting for the Go sender, with and without a concurrency limit."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import admission


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_counters_are_always_checked_outside_the_window(self):
        async def capture(admitted, actions):
            sample = {
                "instance": "unique",
                "admitted": admitted,
                "waited": 2,
                "rejected": 0,
                "actions": actions,
                "timings_us": {"wait": 880, "execute": 30 * admitted},
            }
            stack = SimpleNamespace(compose=AsyncMock(return_value=json.dumps(sample)))
            result = await admission.capture(stack)
            self.assertEqual(stack.compose.await_count, 1)
            self.assertEqual(stack.compose.await_args.args[2:4], ("chat-write", "wget"))
            return result

        before, after = await capture(18, 2), await capture(45, 7)
        result = admission.measurement(before, after)
        self.assertEqual(result["admitted"], 27)
        self.assertEqual(result["actions"], 5)
        self.assertEqual(result["workers"], [{"admitted": 27, "rejected": 0, "waited": 0}])
        self.assertEqual(result["timings_us"], {"wait": 0, "execute": 810})
        for invalid in (
            {"instance": "restart"},
            {"admitted": 0},
            {"actions": 0},
            {"timings_us": {"wait": 0, "execute": 1500}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                admission.measurement(before, after | invalid)

    async def test_reject_missing_writer_identity(self):
        stack = SimpleNamespace(compose=AsyncMock(return_value="{}"))
        with self.assertRaisesRegex(RuntimeError, "identifier"):
            await admission.capture(stack)
