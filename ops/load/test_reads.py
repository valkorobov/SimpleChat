"""Verify the text load and background reads without creating a Docker project."""

import io
import json
import unittest
from contextlib import redirect_stderr
from unittest.mock import AsyncMock, patch

import httpx
import reads
from read_metrics import READER
from run import Load


class ReadsTests(unittest.IsolatedAsyncioTestCase):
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
