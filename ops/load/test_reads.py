"""Verify the text load and background reads without creating a Docker project."""

import io
import json
import unittest
from contextlib import asynccontextmanager, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import reads
from read_metrics import READER
from run import Load


class ReadsTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_phase_saves_an_invalid_partial_report(self):
        @asynccontextmanager
        async def environment(ratio, *, inbox_mode):
            self.assertEqual(inbox_mode, "v1")
            yield (
                None,
                ([{}] * 300, [], [], {}),
                True,
                "localhost",
                SimpleNamespace(
                    source="fixture",
                    read_mode="off",
                    read_impl=None,
                    reader_source=None,
                    pool_limits={"chat": 7, "chat-write": 8},
                    writer_image="image",
                    writer_source="go",
                    chat_workers=1,
                    send_concurrency=0,
                ),
            )

        @asynccontextmanager
        async def observers(stack, *, memory_roles):
            self.assertEqual(memory_roles, ("chat", "chat-write", READER))
            yield None

        async def interrupted(snapshot, load, label, directory_ids, options, file, *, measured):
            load.operations["list"][503] += 1
            load.errors["expected_200_got_503"] += 1
            measured.update(milliseconds={"send": {"n": 0}})
            raise RuntimeError("HTTP 503")

        with (
            TemporaryDirectory() as folder,
            patch("reads.environment", environment),
            patch("reads.observers", observers),
            patch("reads.reader_metadata", return_value={}),
            patch("reads.compare_lists", return_value={}),
            patch("reads.seed_files", return_value=({10: None}, None)),
            patch("reads.directory", return_value={}),
            patch("reads.download", return_value=None),
            patch.object(Load, "samples", return_value=None),
            patch("reads.phase", interrupted),
        ):
            output = Path(folder) / "failed.json"
            options = reads.parse_args(["--output", str(output), "--seconds", "15"])
            with self.assertRaises(RuntimeError):
                await reads.measure(options)
            report = json.loads(output.read_text())
            self.assertFalse(report["checks"]["complete"])
            self.assertEqual(report["interrupted_phase"], "baseline")
            self.assertEqual(report["scheduled"], 300)
            self.assertEqual(report["accepted"], 0)
            self.assertEqual(report["chat_write"], "all")
            self.assertEqual(report["chat_write_impl"], "go")
            self.assertEqual(report["operations_since_warmup"]["list"], {"503": 1})
            self.assertEqual(report["phases"]["baseline"]["milliseconds"]["send"]["n"], 0)

    def test_default_and_invalid_text_rate(self):
        args = ["--output", "report.json"]
        options = reads.parse_args(args)
        self.assertEqual((options.messages_per_second, options.parallel), (20, 3))
        for rate in ("0", "-1"):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                reads.parse_args([*args, "--messages-per-second", rate])

    async def test_lightweight_phase_keeps_background_reads(self):
        options = reads.parse_args(
            [
                "--output",
                "report.json",
                "--messages-per-second",
                "1",
                "--parallel",
                "1",
                "--seconds",
                "1",
            ]
        )
        profiles = {f"load{i:04}": str(i) for i in range(4)}

        def respond(request):
            if request.method == "POST":
                body = json.loads(request.content)
                return httpx.Response(201, json=body | {"message_id": "new"})
            if request.url.path.startswith("/v1/profiles/"):
                name = request.url.path.split("@")[-1].lower()
                return httpx.Response(200, json={"account_id": profiles[name], "username": name})
            if request.url.path == "/v1/chats":
                return httpx.Response(200, json={"items": [None] * 200})
            if request.url.query == b"limit=50":
                return httpx.Response(200, json={"items": [None] * 50})
            return httpx.Response(404, json={"code": "denied"})

        data = ([{}] * 300, ["group"], [[0]], {(0, 0): "member"})
        snapshot = AsyncMock(side_effect=[({READER: 0}, {}), ({READER: 1}, {})])
        async with httpx.AsyncClient(
            base_url="https://test", transport=httpx.MockTransport(respond)
        ) as http:
            load = Load(http, data, None, None)
            with patch("asyncio.sleep", new_callable=AsyncMock):
                result = await reads.phase(snapshot, load, "baseline", profiles, options)
        timings = result["milliseconds"]
        self.assertEqual(len(load.accepted), 1)
        self.assertEqual(load.denied, 2)
        for key in ("send", "list", "history"):
            self.assertEqual(timings[key]["n"], 1)
        self.assertEqual(timings["search"]["n"], 4)
