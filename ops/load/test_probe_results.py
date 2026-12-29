"""Small deterministic tests for opt-in request attribution and sampling."""

import asyncio
import json
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import inbox_probe
import probe_results


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_keeps_last_io_hop_and_discards_ids_and_payload(self):
        trace = "f" * 32

        async def rpc(_, request, **kwargs):
            self.assertEqual(request.headers["X-Load-Trace"], trace)
            await request.extensions["trace"]("http11.receive_response_headers.started", {})
            raise asyncio.CancelledError

        async def app(scope, receive, send):
            req = httpx.Request(
                "POST",
                "http://identity/internal/resolve",
                json={"secret": "private-token"},
                extensions={"trace": AsyncMock()},
            )
            with patch.object(inbox_probe, "_send", rpc), self.assertRaises(asyncio.CancelledError):
                await inbox_probe.send(None, req)
            await send({"type": "http.response.start", "status": 503})

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/chats/private-name/messages",
            "headers": [(b"x-load-trace", trace.encode())],
        }
        with patch.object(inbox_probe, "_traces", {}):
            await inbox_probe.timing_app(app, lambda *_: None)(scope, None, AsyncMock())
            self.assertIsNone(inbox_probe._current.get())
            before = {"chat": {}, "inbox": {}, "identity": {}}
            after = {
                "chat": {"_traces": inbox_probe._traces},
                "inbox": {},
                "identity": {"_traces": {trace: "200 validate"}},
            }
            report = probe_results.difference(
                before, after, {trace: ("send", 503), "missing": ("retry", 503)}
            )
        self.assertEqual(
            report["paths"],
            {
                "send 503 / chat 503 resolve.cancelled.http11.receive_response_headers.started / identity 200 validate": 1,
                "retry 503 / unknown": 1,
            },
        )
        for forbidden in (trace, "missing", "private-name", "private-token"):
            self.assertNotIn(forbidden, json.dumps(report))

    def test_cpu_and_loop_peaks_are_windowed(self):
        before = {"chat": {"loop_lag": [1, 0.9, 0.9], "_lag": [0.9], "_cpu": {"write.access a": 3}}}
        after = {
            "chat": {
                "loop_lag": [3, 0.96, 0.9],
                "_lag": [0.9, 0.02, 0.04],
                "_cpu": {"write.access a": 4, "write.access b": 3, "publish.delete c": 2},
            }
        }
        metrics = probe_results.difference(before, after)["chat"]
        self.assertEqual(metrics["loop_lag"]["max"], 0.04)
        self.assertEqual(metrics["loop_lag"]["p95"], 0.04)
        self.assertEqual(metrics["cpu_samples"]["n"], 6)
        self.assertEqual(
            metrics["cpu_samples"]["by_stage"], {"write.access": 4, "publish.delete": 2}
        )

    async def test_database_sampling_stops_and_does_not_read_queries(self):
        db = SimpleNamespace(
            fetch=AsyncMock(
                return_value=[
                    {
                        "datname": "chat_db",
                        "state": "active",
                        "wait_event_type": "Lock",
                        "wait_event": "advisory",
                        "blocked": True,
                        "age": 0.2,
                    }
                ]
            )
        )
        stack = SimpleNamespace(databases={"profile": db})
        results = {}
        async with probe_results.probe_database(stack, results):
            await asyncio.sleep(0)
        self.assertEqual(results["postgres"]["samples"], 1)
        self.assertNotIn("query", db.fetch.await_args.args[0])
        self.assertEqual(results["postgres"]["chat_db"]["blocked"], 1)
        self.assertEqual(results["postgres"]["chat_db"]["active Lock.advisory"], 1)

    async def test_insert_probe_rolls_back_even_when_trigger_missing(self):
        tx = AsyncMock()
        db = SimpleNamespace(
            transaction=lambda: tx,
            execute=AsyncMock(),
            fetchrow=AsyncMock(return_value={"id": "test", "account_id": "unused"}),
            fetchval=AsyncMock(return_value='[{"Triggers": []}]'),
        )
        with self.assertRaisesRegex(RuntimeError, "notification trigger"):
            await probe_results.explain_writes(db)
        tx.rollback.assert_awaited_once()
        tx.commit.assert_not_awaited()

    def test_instrumentation_is_scoped_to_disposable_entrypoint(self):
        from simplechat.bootstrap import transport

        original = transport.publish_batch
        with ExitStack() as stack:
            inbox_probe.instrument(stack)
            self.assertIsNot(transport.publish_batch, original)
        self.assertIs(transport.publish_batch, original)
