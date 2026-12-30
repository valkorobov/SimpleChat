"""Check per-request timings from the disposable diagnostic entrypoint."""

import asyncio
import json
import unittest
from collections import OrderedDict
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import httpx
import inbox_probe
from simplechat.bootstrap import inbox_metrics


def scope(*traces, path="/v1/chats"):
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [(b"x-load-trace", trace.encode()) for trace in traces],
    }


class RequestTimings(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.samples = stack.enter_context(patch.object(inbox_probe, "_requests", OrderedDict()))
        stack.enter_context(patch.object(inbox_probe, "_traces", {}))
        stack.enter_context(patch.object(inbox_metrics, "_values", {}))
        stack.enter_context(patch.object(inbox_metrics, "enabled", True))
        inbox_probe.instrument(stack)

    async def test_list_rpc_overlap_preserves_correlation_without_copying_payloads(self):
        traces = {"a" * 32: 7, "b" * 32: 11}

        async def rpc(request):
            trace = request.headers["X-Load-Trace"]
            await asyncio.sleep(0)
            return httpx.Response(200, json={"private": "do-not-export", "rows": traces[trace]})

        async def handler(request, receive, send):
            with inbox_metrics.stage("chat"):
                page = await inbox_metrics.request(
                    client,
                    "http://chat-read",
                    "/internal/inbox/snapshot",
                    {"data": "private-body"},
                    {"X-Internal-Token": "private-token"},
                    0,
                )
                rows = page.json()["rows"]
            inbox_metrics.record("rows", rows)
            inbox_metrics.record("count_hits", rows - 1)
            inbox_metrics.record("list.handler", 0.125)
            inbox_metrics.record("list.sql", 0.001)
            inbox_metrics.record("list.sql", 0.002)
            inbox_metrics.record("list.private-key", 1)
            await send({"type": "http.response.start", "status": 200})
            await send({"type": "http.response.body", "body": b"private-response"})

        # ListTiming emits its own handler and render intervals. The request
        # keeps the route-specific measurements instead of adding both.
        app = inbox_probe.timing_app(inbox_metrics.ListTiming(handler), inbox_metrics.record)
        async with httpx.AsyncClient(transport=httpx.MockTransport(rpc)) as client:
            await asyncio.gather(*(app(scope(trace), None, AsyncMock()) for trace in traces))

        self.assertIsNone(inbox_probe._current.get())
        self.assertEqual(self.samples.keys(), traces.keys())
        for trace, n in traces.items():
            row = self.samples[trace]
            self.assertEqual(row["rows"], n)
            self.assertEqual(row["count_hits"], n - 1)
            self.assertEqual(row["handler"], 125_000)
            self.assertEqual(row["sql"], 3_000)
            self.assertIn("list_json", row)
            self.assertGreater(row["list_response_bytes"], 0)
            self.assertGreaterEqual(row["total"], row["http"])
            self.assertGreaterEqual(row["http"], row["chat"])
            self.assertGreaterEqual(row["chat"], row["list_total"])
            self.assertTrue(all(isinstance(value, int) for value in row.values()))
        raw = json.dumps(self.samples)
        for private in ("do-not-export", "private", "snapshot", "chat-read"):
            self.assertNotIn(private, raw)

    async def test_missing_invalid_or_duplicate_trace_does_not_create_samples(self):
        async def handler(request, receive, send):
            inbox_metrics.record("rows", 123)
            await send({"type": "http.response.start", "status": 403})

        app = inbox_probe.timing_app(handler, inbox_metrics.record)
        trace = "c" * 32
        for req in (scope(), scope("invalid"), scope(trace, trace), scope(trace, path="/health")):
            await app(req, None, AsyncMock())
        self.assertFalse(self.samples)
        self.assertEqual(inbox_metrics._values["rows"], [4, 492, 123])

    async def test_retries_sum_timings_and_evict_the_oldest_request(self):
        async def handler(request, receive, send):
            inbox_metrics.record("session.lookup", 0.012)
            await send({"type": "http.response.start", "status": 200})

        app = inbox_probe.timing_app(handler, inbox_metrics.record)
        a, b, c = ("a" * 32, "b" * 32, "c" * 32)
        with patch.object(inbox_probe, "_REQUEST_LIMIT", 2):
            for trace in (a, b, a, c):
                await app(scope(trace, path="/internal/resolve"), None, AsyncMock())
        self.assertEqual(list(self.samples), [a, c])
        self.assertEqual(self.samples[a]["lookup"], 24_000)
        self.assertEqual(self.samples[c]["lookup"], 12_000)

    async def test_session_and_security_preview_share_trace_but_not_sql_time(self):
        async def handler(request, receive, send):
            route = inbox_probe.route_name("POST", request["path"])
            inbox_metrics.record(f"{route}.sql", 0.007 if route == "preview" else 0.003)
            await send({"type": "http.response.start", "status": 200})
            await send({"type": "http.response.body", "body": b"private"})

        measured = inbox_probe.timing_app(handler, inbox_metrics.record)
        first, second = "a" * 32, "b" * 32
        for path in ("/internal/resolve", "/internal/security-preview"):
            await measured(scope(first, path=path), None, AsyncMock())
        await measured(scope(second, path="/internal/resolve-inbox"), None, AsyncMock())
        self.assertEqual(self.samples[first]["attempts"], 1)
        self.assertEqual(self.samples[first]["preview_attempts"], 1)
        self.assertEqual(self.samples[first]["sql"], 3000)
        self.assertEqual(self.samples[first]["preview_sql"], 7000)
        self.assertIn("preview_total", self.samples[first])
        self.assertEqual(self.samples[second]["resolve_inbox"], 1)
        self.assertNotIn("preview_total", self.samples[second])
