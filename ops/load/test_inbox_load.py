"""Protect the diagnostic workload independently of Docker or a live server."""

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import inbox
import inbox_probe
from client_metrics import Traffic, observe_pool, verify_window
from fixture import Stack
from httpcore._async.connection_pool import AsyncPoolRequest
from send_audit import reconcile
from window_metrics import Timeline


class OptionsTests(unittest.TestCase):
    def test_inbox_implementation_is_explicit_and_independent_of_deployment(self):
        with patch.dict(os.environ, {"SIMPLECHAT_INBOX_IMPL": "go"}, clear=True):
            baseline = Stack(None)
            self.assertEqual(baseline.inbox_metadata, {"inbox_impl": "python"})
            overlay = str(baseline.backend / "inbox-go.compose.yaml")
            self.assertNotIn(overlay, baseline.command)
            os.environ["LOAD_INBOX_IMPL"] = "go"
            candidate = Stack(None)
            self.assertIn(overlay, candidate.command)
            self.assertEqual(candidate.inbox_metadata["inbox_impl"], "go")
            self.assertRegex(candidate.inbox_metadata["inbox_sha256"], "^[0-9a-f]{64}$")
            self.assertEqual(baseline.writer_source, candidate.writer_source)
            os.environ["LOAD_INBOX_IMPL"] = "unknown"
            with self.assertRaisesRegex(ValueError, "LOAD_INBOX_IMPL"):
                Stack(None)

    def test_isolated_chat_settings(self):
        with patch.dict(os.environ, {"SIMPLECHAT_CHAT_WORKERS": "7"}, clear=True):
            default = Stack(None)
            self.assertEqual(default.env["SIMPLECHAT_CHAT_WORKERS"], "1")
            self.assertEqual(default.env["SIMPLECHAT_CHAT_SEND_CONCURRENCY"], "0")
            os.environ.update(LOAD_CHAT_WORKERS="2", LOAD_CHAT_SEND_CONCURRENCY="4")
            limited = Stack(None)
            self.assertEqual(limited.env["SIMPLECHAT_CHAT_WORKERS"], "2")
            self.assertEqual(limited.env["SIMPLECHAT_CHAT_SEND_CONCURRENCY"], "4")
            self.assertEqual(limited.env["SIMPLECHAT_CHAT_POOL_SIZE"], "3")
            self.assertEqual(limited.pool_limits, {"chat": 6, "chat-write": 8})
            os.environ["LOAD_CHAT_SEND_CONCURRENCY"] = "-1"
            with self.assertRaises(ValueError):
                Stack(None)

    def test_write_matrix_and_continuous_mode(self):
        opts = inbox.parse_args(
            [
                "--output",
                "ignored",
                "--cases",
                "single,combined",
                "--seconds",
                "300",
                "--messages-per-second",
                "5,10,15,20",
                "--strict",
                "--recover",
            ]
        )
        self.assertEqual(opts.messages_per_second, [5, 10, 15, 20])
        self.assertEqual(opts.seconds, 300)
        self.assertTrue(opts.strict and opts.recover)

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
            ("--seconds", "301"),
            ("--messages-per-second", "5,5"),
            ("--messages-per-second", "0"),
            ("--messages-per-second", "20,21"),
            ("--messages-per-second", "5,"),
            ("--pairs", "0"),
            ("--cases", "invalid"),
            ("--publication", "paused"),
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
            self.assertEqual(report["exception_type"], "RuntimeError")
            self.assertNotIn("interrupted", out.read_text())
            self.assertEqual(report["runs"][0]["errors"]["expected_201_got_503"], 1)

    def test_warmup_failure_keeps_counters_but_no_requests(self):
        from types import SimpleNamespace

        report = {"runs": []}
        warmup = SimpleNamespace(operations={"list": {503: 1}}, errors={"list_size": 1})
        warmup.remote_result = {"list_failures": [{"status": 503, "source": "inbox"}]}
        with self.assertRaises(RuntimeError):
            inbox.check_warmup(report, warmup, 2, "v1", "combined")
        self.assertEqual(report["runs"], [])
        self.assertEqual(report["warmup_failure"]["operations"]["list"][503], 1)
        self.assertEqual(report["warmup_failure"]["round"], 2)
        self.assertEqual(
            report["warmup_failure"]["list_failures"], warmup.remote_result["list_failures"]
        )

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

    async def simulate(self, case, status=200, rate=20):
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
                return httpx.Response(
                    200, json={"account_id": profiles[name], "username": name, "display_name": name}
                )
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
                await load.writes(case, 1, profiles, rate)
        return load

    async def test_one_chat_at_variable_rate_and_strict_thresholds(self):
        load = await self.simulate("single", rate=5)
        self.assertEqual([s.chat for s in load.sends], [1] * 5)
        self.assertEqual(load.retries, 1)
        self.assertEqual(load.result()["client"]["send_from_deadline_ms"]["201"]["n"], 5)
        self.assertFalse(load.errors)
        load.traffic.durations["send 201"][0] = 0.4
        verify_window(load, "single", 1, 5, strict=True)
        self.assertEqual(load.errors, {"slow_send": 1})
        load.traffic.durations["send 201"][0] = 0.01
        load.sends[-1].start = load.traffic.begin + 1.1
        verify_window(load, "single", 1, 5, strict=True)
        self.assertEqual(load.errors["uneven_send_rate"], 1)
        self.assertEqual(load.errors["slow_generator"], 1)

    async def test_client_pool_wait_only_for_queued_calls(self):
        client = Traffic()
        request = httpx.Request("GET", "https://test", extensions={"load_timing": (client, "send")})
        pending = AsyncPoolRequest(request)
        with observe_pool():
            with self.assertRaises(TimeoutError):
                with patch.object(pending._connection_acquired, "wait", side_effect=TimeoutError):
                    await pending.wait_for_connection(timeout=0.1)
            pending.connection = object()
            await pending.wait_for_connection()
        self.assertEqual(client.report([])["pool_wait_ms"]["send"]["n"], 1)

    async def test_ledger_keeps_failures_and_flags_duplicate_events_without_leaking_data(self):
        traces = []
        recorded = []
        chat, member = str(uuid4()), uuid4()

        def respond(request):
            traces.append(request.headers["X-Load-Trace"])
            if len(traces) == 1:
                return httpx.Response(503)
            body = json.loads(request.content)
            row = body | {"id": uuid4(), "chat_id": chat, "valid_event": True, "recipients": 1}
            recorded.append(row)
            if len(traces) == 2:
                raise httpx.ReadTimeout("secret")
            return httpx.Response(201, json=body | {"message_id": str(row["id"])})

        data = ([{}], [chat], [[0]], {(0, 0): member})
        async with httpx.AsyncClient(
            base_url="https://test", transport=httpx.MockTransport(respond)
        ) as http:
            load = inbox.DiagnosticLoad(http, data, None, None)
            load.traffic.diagnostics = True
            load.traffic.begin = perf_counter()
            for i in range(3):
                await load.send("private", i, 0, perf_counter(), retry=i == 1)
        db = AsyncMock()
        db.fetch.return_value = recorded
        audit, _ = await reconcile(load, db)
        self.assertEqual(
            audit["by_status"],
            {"503 missing": 1, "ReadTimeout written_unconfirmed": 1, "201 confirmed": 1},
        )
        self.assertEqual(audit["pushes"], 2)
        self.assertEqual(load.traffic.traces[traces[1]], ("send", "timeout"))
        report = load.result()
        self.assertEqual(report["client"]["retries_skipped"], 1)
        self.assertEqual(report["client"]["milliseconds_by_status"]["send ReadTimeout"]["n"], 1)
        serialized = json.dumps(report | audit)
        for value in (
            "secret",
            *traces,
            chat,
            str(member),
            recorded[0]["text"],
            recorded[1]["client_message_id"],
        ):
            self.assertNotIn(value, serialized)
        db.fetch.return_value = [recorded[0], recorded[0] | {"valid_event": False}]
        audit, _ = await reconcile(load, db)
        self.assertEqual(audit["duplicate_event_or_message"], 1)
        self.assertEqual(audit["invalid_event"], 1)
        self.assertEqual(audit["confirmed_missing"], 1)
        self.assertEqual(audit["pushes"], 1)

    async def test_minute_snapshots_include_queues_and_preserve_cpu_baseline(self):
        result = {"scheduled": 6000, "rate": 20}
        snapshot = AsyncMock(return_value=({"chat": 1_000_100, "file-delivery": 0}, {}))
        queues = AsyncMock(return_value={"notifications": 3})
        timeline = Timeline(snapshot, {"chat": 100, "file-delivery": 0})
        with patch("asyncio.sleep", new_callable=AsyncMock):
            async with timeline.during(result, queues):
                pass
        self.assertEqual([s["deadline_s"] for s in result["offered"]], [60, 120, 180, 240, 300])
        self.assertEqual(result["offered"][-1]["cpu"]["stack_seconds"], 1)
        self.assertEqual(result["offered"][-1]["notifications"], 3)
        snapshot.assert_awaited_with(cpu_only=True)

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
                self.assertEqual(sum(send.chat == 0 for send in load.sends), int(case != "private"))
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

    async def test_pause_releases_the_publisher_on_failure(self):
        opts = ["--output", "ignored", "--cases", "private,write", "--publication", "paused"]
        self.assertEqual(inbox.parse_args(opts).publication, "paused")
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            inbox.parse_args([*opts, "--strict"])
        db = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            async with inbox.publication(db, "paused"):
                raise RuntimeError("interrupted")
        lock, unlock = (call.args[0] for call in db.execute.await_args_list)
        self.assertIn("pg_advisory_lock(", lock)
        self.assertEqual(unlock, lock.replace("_lock(", "_unlock("))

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
