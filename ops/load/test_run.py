"""Verify that incomplete runs preserve aggregate evidence and fail the release gate."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import run
from check import violations


class ReportTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_smoke_still_passes_the_existing_validator(self):
        load = run.Load(None, ([], [], [], {}), None, None)
        load.sockets = [None] * 300
        load.frames, load.denied, load.retries = 380, 6, 13
        load.statuses[201] = 380
        load.metrics["catchup_100"] = [0.05] * 20
        for phase, sends, seconds in (("warmup", 100, 5), ("steady", 100, 5), ("burst", 180, 3)):
            for name in ("schedule", "send", "list", "history"):
                samples = sends if name in {"schedule", "send"} else seconds
                load.metrics[f"{phase}.{name}"] = [0.01] * samples
            for _ in range(sends):
                key = str(uuid4())
                load.accepted[key] = (phase, 1, "synthetic")
                load.visible[key] = (1.1, "synthetic")
        db = AsyncMock()
        db.fetch.return_value = [{"id": key, "text": "synthetic"} for key in load.accepted]
        db.fetchval.side_effect = [100579, "18"]
        groups = ["chat-media", "media", "chat.profiles.v1", "realtime.v1", "notifications.v1"]
        queues = {"lag": dict.fromkeys(groups, 0), "outbox": 0, "inbox": 380 + 198 * 114}
        stack = SimpleNamespace(
            source="fixture",
            read_mode="off",
            read_impl=None,
            reader_source=None,
            writer_source="go",
            writer_image="image",
            pool_limits={"chat": 7, "chat-write": 8},
            send_concurrency=0,
            chat_workers=1,
            ratio=None,
            databases={},
            drain=AsyncMock(return_value=queues),
            peaks=AsyncMock(return_value=None),
        )
        report = await load.report(db, True, stack)
        self.assertEqual(list(violations(report)), [])
        self.assertEqual(report["chat_write"], "all")
        self.assertEqual(report["chat_write_impl"], "go")
        self.assertEqual(report["chat_write_sha256"], "go")
        self.assertEqual(report["scheduled"], 380)

    async def interrupted(self, stage):
        secret = "sensitive-value-must-not-appear"
        message = str(uuid4())
        stack = SimpleNamespace(
            source="fixture",
            read_mode="off",
            read_impl=None,
            reader_source=None,
            writer_source="go",
            writer_image="image",
            pool_limits={"chat": 6, "chat-write": 8},
            send_concurrency=4,
            chat_workers=2,
            ratio=None,
            drain=AsyncMock(side_effect=TimeoutError(secret)),
        )
        db = AsyncMock()
        db.fetch.return_value = [{"id": message, "text": secret}]
        db.fetchval.return_value = 100200
        http = AsyncMock()
        http.get.return_value = httpx.Response(401)
        http.request.return_value = httpx.Response(503, text=secret)
        load = run.Load(http, ([{"Authorization": secret}], [], [], {}), None, None)

        async def workload(smoke, *, idle_seconds):
            load.step = "steady"
            load.metrics["steady.schedule"].append(0.001)
            load.metrics["steady.send"].append(0.005)
            load.accepted[message] = ("steady", 1.0, secret)
            load.visible[message] = (1.25, secret)
            await load.api(0, "/chats", label="steady.list")
            if stage == "steady":
                raise TimeoutError(secret)

        load.run = workload
        with TemporaryDirectory() as folder:
            options = SimpleNamespace(
                output=Path(folder) / "load.json",
                smoke=True,
                idle_seconds=0,
                fetch_wait_ms=None,
                inbox_mode="v2-preview",
            )
            with self.assertRaises(TimeoutError):
                await run.execute(load, options, db, stack)
            contents = options.output.read_text()
        self.assertNotIn(secret, contents)
        self.assertNotIn(message, contents)
        result = json.loads(contents)
        self.assertFalse(result["complete"])
        self.assertEqual((result["chat_workers"], result["chat_send_concurrency"]), (2, 4))
        self.assertEqual(result["inbox_mode"], "v2-preview")
        self.assertEqual(result["interrupted_phase"], stage)
        self.assertEqual(result["exception_type"], "TimeoutError")
        self.assertEqual(result["errors"]["interrupted"], 1)
        self.assertEqual(result["operations"]["list"]["503"], 1)
        self.assertEqual(result["milliseconds"]["steady.display"]["p95"], 250)
        self.assertEqual(result["milliseconds"]["steady.send"]["n"], 1)
        self.assertEqual(result["planned"], 380)
        self.assertEqual(result["scheduled"], 1)
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["delivered"], 1)
        self.assertTrue(list(violations(result)))
        return result

    async def test_mid_workload(self):
        self.assertEqual((await self.interrupted("steady"))["rows"], -1)

    async def test_during_report(self):
        self.assertEqual((await self.interrupted("drain"))["rows"], 100200)
