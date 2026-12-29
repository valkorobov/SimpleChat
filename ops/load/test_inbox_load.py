"""Protect the diagnostic workload independently of Docker or a live server."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx
import inbox
import inbox_probe


class OptionsTests(unittest.TestCase):
    def test_rounds_are_paired_and_reads_complete_before_writes(self):
        opts = inbox.parse_args(
            [
                "--output",
                "ignored",
                "--cases",
                "combined,lists",
                "--pairs",
                "2",
                "--modes",
                "v1,v2-preview",
            ]
        )
        for name in ("lists", "combined"):
            order = [(i, mode) for i, mode, cases in inbox.schedule(opts) if cases == [name]]
            self.assertEqual(order, [(1, "v1"), (1, "v2-preview"), (2, "v2-preview"), (2, "v1")])
        self.assertEqual(
            [cases for _, _, cases in inbox.schedule(opts)],
            [["lists"]] * 4 + [["combined"]] * 4,
        )
        for option, value in [
            ("--modes", "v1,v1"),
            ("--cases", "lists,capacity"),
            ("--seconds", "61"),
            ("--pairs", "0"),
            ("--cases", "invalid"),
        ]:
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                inbox.parse_args(["--output", "ignored", option, value])

    def test_partial_report_keeps_http_errors_and_fails(self):
        async def fail(options, report):
            report["runs"].append({"complete": False, "errors": {"expected_201_got_503": 1}})
            raise RuntimeError("interrupted")

        with TemporaryDirectory() as folder, patch("inbox.measure", fail):
            out = Path(folder) / "report.json"
            with (
                patch("sys.argv", ["inbox", "--output", str(out)]),
                self.assertRaises(RuntimeError),
            ):
                inbox.main()
            report = json.loads(out.read_text())
            self.assertFalse(report["passed"])
            self.assertEqual(report["runs"][0]["errors"]["expected_201_got_503"], 1)

    def test_aggregate_counters_are_subtracted_not_peak(self):
        before = {"chat": {"sql": [3, 1.2, 0.8]}}
        after = {"chat": {"sql": [4, 1.4, 0.8]}}
        self.assertEqual(
            inbox.difference(before, after)["chat"]["sql"],
            {"n": 1, "sum": 0.2, "max_since_start": 0.8},
        )
        with self.assertRaises(RuntimeError):
            inbox.difference(after, before)

    def test_diagnostics_detect_fallback_and_missing_preview_hits(self):
        from collections import Counter

        errors = Counter()
        result = {
            "case": "warm",
            "mode": "v2-preview",
            "operations": {"list": {200: 40}},
            "server": {"inbox": {"count_hits": {"sum": 8000}, "invalid_snapshot": {"n": 2}}},
        }
        inbox.check_snapshot(result, errors)
        self.assertEqual(errors, {"unexpected_fallback": 2, "preview_hits": 1})


class DiagnosticTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_waiting_requests_emit_pool_wait_including_timeout(self):
        trace = AsyncMock()
        request = httpx.Request("GET", "http://test", extensions={"trace": trace})
        pending = inbox_probe.AsyncPoolRequest(request)
        with patch.object(inbox_probe, "_acquire", new_callable=AsyncMock) as acquire:
            acquire.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                await inbox_probe.acquire(pending, 0.1)
            self.assertEqual(trace.await_args.args[0], "pool.wait")
            self.assertGreaterEqual(trace.await_args.args[1]["seconds"], 0)
            pending.connection = object()
            acquire.side_effect = None
            await inbox_probe.acquire(pending, 0.1)
            trace.assert_awaited_once()

    async def simulate(self, case, status=200):
        seen = set()
        profiles = {f"load{i:04}": str(i) for i in range(4)}

        def respond(request):
            if request.method == "POST":
                body = json.loads(request.content)
                key = body["client_message_id"]
                code = 200 if key in seen else 201
                seen.add(key)
                return httpx.Response(code, json=body | {"message_id": key})
            if request.url.path.startswith("/v1/profiles/"):
                name = request.url.path.split("@")[-1].lower()
                return httpx.Response(200, json={"account_id": profiles[name], "username": name})
            if request.url.path == "/v1/chats":
                return httpx.Response(status, json={"items": [None] * 200})
            if request.url.query == b"limit=50":
                return httpx.Response(200, json={"items": [None] * 50})
            return httpx.Response(404, json={"code": "denied"})

        data = (
            [{}] * 300,
            list(map(str, range(51))),
            [[0]] * 51,
            {(i, 0): "member" for i in range(51)},
        )
        async with httpx.AsyncClient(
            base_url="https://test", transport=httpx.MockTransport(respond)
        ) as http:
            load = inbox.DiagnosticLoad(http, data, None, None)
            with (
                patch("asyncio.sleep", new_callable=AsyncMock),
                redirect_stdout(io.StringIO()),
            ):
                await load.writes(case, 1, profiles)
        return load

    async def test_writes_use_the_same_rate_and_idempotent_retries(self):
        for case in (
            "private",
            "write",
            "list",
            "history",
            "search",
            "combined",
            "staggered",
        ):
            with self.subTest(case=case):
                load = await self.simulate(case)
                self.assertEqual(len(load.accepted), 20)
                self.assertEqual(load.retries, 1)
                self.assertEqual(load.expected_pushes, 20 if case == "private" else 218)
                self.assertFalse(load.errors)
                combined = case in ("combined", "staggered")
                self.assertEqual(load.denied, 2 if combined else 0)
                for key in ("list", "history", "search"):
                    self.assertEqual(
                        load.operations[key][200],
                        (4 if key == "search" else 1) if combined or case == key else 0,
                    )

    async def test_statuses_are_per_operation_and_failed_samples_do_not_disappear(self):
        report = (await self.simulate("combined", 503)).result()
        self.assertEqual(report["operations"]["list"][503], 1)
        self.assertEqual(report["errors"]["expected_200_got_503"], 1)
        self.assertEqual(report["accepted"], 20)

    async def test_stale_preview_and_changed_order_are_detected(self):
        load = inbox.DiagnosticLoad(None, ([{}], ["0"], [], {}), None, None)
        page = {"items": [{"last_message": None}] * 200}
        load.api = AsyncMock(return_value=page)
        await inbox.read_lists(load, "one_changed", 1, {})
        self.assertEqual(load.errors["stale_preview"], 1)
        page["items"] = [
            {
                "last_event_seq": "3" if i == 0 else "2",
                "last_message": {"text": "List probe", "created_seq": "2"},
            }
            for i in range(200)
        ]
        await inbox.read_lists(load, "all_changed", 1, {})
        self.assertEqual(load.errors["stale_preview"], 2)
        await inbox.read_lists(load, "warm", 1, {"warm": {"items": list(range(200))}})
        self.assertEqual(load.errors["list_mismatch"], 1)

    async def test_settle_waits_for_outbox_and_notifications(self):
        stack = AsyncMock()
        stack.databases = {"chat": None}
        with (
            patch(
                "inbox.outbox",
                side_effect=[{"pending": 1}, {"pending": 0}, {"pending": 0}],
            ),
            patch("inbox.received", side_effect=[0, 1, 2]),
            patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            result = await inbox.settle(stack, 2)
            self.assertEqual(result["notifications"], 2)
            self.assertEqual(sleep.await_count, 2)

    async def test_slow_consumer_cannot_leak_into_the_next_window(self):
        stack = AsyncMock()
        stack.databases = {"chat": None}
        with (
            patch("inbox.outbox", return_value={"pending": 0}),
            patch("inbox.received", return_value=3),
            patch("inbox.clock", side_effect=[0, 60, 241]),
            patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "notifications=3/4"):
                await inbox.settle(stack, 4)
            sleep.assert_awaited_once()
