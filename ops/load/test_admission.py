import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import admission
from simplechat.bootstrap.limits import SendAdmission
from simplechat.shared.errors import AppError


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_gate_distinguishes_wait_timeout_and_handler_errors(self):
        stats = [0, 0, 0]
        gate = admission._meter(SendAdmission, stats)(1)
        enter = asynccontextmanager(gate.enter)

        async def send():
            async with enter():
                pass

        async with enter():
            waiting = asyncio.create_task(send())
            await asyncio.sleep(0)
            self.assertEqual(stats, [1, 1, 0])
        await waiting
        self.assertEqual(stats, [2, 1, 0])
        async with enter():
            with (
                patch("asyncio.timeout", return_value=asyncio.timeout(0)),
                self.assertRaises(AppError),
            ):
                await send()
            gate.waiting = 128
            with self.assertRaises(AppError):
                await send()
            gate.waiting = 0
        self.assertEqual(stats, [3, 2, 2])
        with self.assertRaises(AppError):
            async with enter():
                raise AppError("identity_unavailable", 503)
        self.assertEqual(stats, [4, 2, 2])
        self.assertFalse(gate.slots.locked())

    async def test_each_worker_contributes_only_the_measured_window(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first = admission._allocate(directory)
            second = admission._allocate(directory)
            first[0] += 5
            stack = SimpleNamespace(
                send_concurrency=4,
                chat_workers=2,
                compose=AsyncMock(side_effect=lambda *_: json.dumps(admission._read(directory))),
            )
            before = await admission.counters(stack)
            first[0] += 2
            second[0] += 3
            second[1] += 1
            second[2] += 1
            after = await admission.counters(stack)
            result = admission.delta(before, after)
            self.assertEqual(result["admitted"], 5)
            self.assertEqual(result["waited"], 1)
            self.assertEqual(result["rejected"], 1)
            self.assertCountEqual([w["admitted"] for w in result["workers"]], [2, 3])
            stack.chat_workers = 1
            with self.assertRaises(RuntimeError):
                await admission.counters(stack)
            with self.assertRaises(RuntimeError):
                admission.delta(before, {"new": [0, 0, 0]})
            with self.assertRaises(RuntimeError):
                admission.delta(after, before)

    async def test_no_exec_when_gate_disabled(self):
        stack = SimpleNamespace(send_concurrency=0, compose=AsyncMock())
        self.assertEqual(await admission.counters(stack), {})
        self.assertEqual(admission.delta({}, {}), {})
        stack.compose.assert_not_awaited()

    async def test_go_window_does_not_count_preceding_requests_or_python(self):
        async def capture(admitted):
            sample = {
                "instance": "unique",
                "admitted": admitted,
                "waited": 2,
                "rejected": 0,
                "actions": 2,
                "timings_us": {"wait": 880, "execute": 30 * admitted},
            }
            stack = SimpleNamespace(
                send_concurrency=4,
                chat_workers=1,
                write_mode="send",
                compose=AsyncMock(side_effect=['{"worker":[0,0,0]}', json.dumps(sample)]),
            )
            result = await admission.capture(stack)
            self.assertIn("chat-write", stack.compose.await_args.args)
            self.assertNotIn("python", stack.compose.await_args.args)
            return result

        before, after = await capture(18), await capture(45)
        result = admission.measurement(before, after)
        self.assertEqual(result["admitted"], 27)
        self.assertEqual(result["timings_us"], {"wait": 0, "execute": 810})
        with self.assertRaises(RuntimeError):
            admission.measurement(after, before)
        py, go = after
        with self.assertRaises(RuntimeError):
            admission.measurement(before, (py, go | {"instance": "restart"}))
        with self.assertRaises(RuntimeError):
            admission.measurement(before, ({"worker": [1, 0, 0]}, go))
