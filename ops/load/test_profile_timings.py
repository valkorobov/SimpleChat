"""Verify trace correlation, client timings and diagnostic-only CPU sampling."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from client_metrics import Traffic
from probe_results import correlate, go_timings
from profile_chat import profile, resolver_coverage
from window_metrics import Timeline


class ProfileSummary(unittest.TestCase):
    def test_resolver_percentile_combines_only_the_same_requests_legs(self):
        requests = [
            {
                "operation": "list",
                "client": {"total": 70_000},
                "identity": {
                    "total": first,
                    "preview_total": second,
                    "preview": second // 2,
                    "attempts": tries,
                    "preview_attempts": 1,
                },
                "inbox": {"total": 50_000, "chat": 30_000, "rows": 200, "list_response_bytes": 42},
                "chat-read": {"total": 20_000},
            }
            for first, second, tries in [(10_000, 1_000, 2), (2_000, 10_000, 1)]
        ]
        row = {"requests_us": requests, "operations": {"list": {"200": 2}}, "session_rpc": {}}
        split = profile(row, "list", "inbox", 500)
        coverage = resolver_coverage(row, "identity")["list"]
        self.assertEqual(coverage["attempts"], 3)
        self.assertEqual(coverage["preview_attempts"], 2)
        self.assertEqual(coverage["matched"], 2)
        self.assertEqual(resolver_coverage(row, "session")["list"]["matched"], 0)
        self.assertEqual(split["rpc_retries"], 1)
        self.assertEqual(split["resolver_stages"]["total"], {"n": 2, "p95_ms": 12})
        for request in requests:
            data = request["identity"]
            data["total"] += data.pop("preview_total")
            del data["preview_attempts"]
        combined = profile(row, "list", "inbox", 500)
        self.assertEqual(combined["resolver_stages"]["total"], split["resolver_stages"]["total"])
        self.assertEqual(combined["rpc_retries"], 1)

    def test_components_belong_to_request_at_client_percentile(self):
        requests = [
            {
                "operation": "send",
                "client": {
                    "total": i * 20_000,
                    "json": 25_000 if i == 18 else 0,
                    "offset": i * 1_000_000,
                },
                "chat-write": {
                    "total": i * 10_000,
                    "pool_acquire": 30_000 if i == 15 else 1000,
                    "commit": 5000,
                    "wait": 0,
                },
                "identity": {"total": i * 1000},
            }
            for i in range(1, 21)
        ]
        row = {"requests_us": requests, "operations": {"send": {"201": 20}}}
        result = profile(row, "send", "chat-write", 300)
        p95 = result["at_p95_ms"]
        self.assertEqual(p95["client"], 380)
        self.assertEqual(p95["identity_server"], 19)
        self.assertEqual(p95["chat-write.pool_acquire"], 1)
        self.assertEqual(result["above_target"], 5)
        self.assertEqual(result["pool_above_10_ms"], 1)
        del requests[17]["identity"]
        self.assertEqual(profile(row, "send", "chat-write", 300), {"requests": 20, "matched": 19})
        requests.pop()
        with self.assertRaisesRegex(ValueError, "Missing generator timings"):
            profile(row, "send", "chat-write", 300)

    def test_skipped_preview_query_only_counts_as_zero_on_full_cache_hit(self):
        requests = [
            {
                "operation": "list",
                "client": {"total": 70_000},
                "identity": {"total": 1000},
                "inbox": {
                    "total": 50_000,
                    "chat": 30_000,
                    "rows": 200,
                    "preview_hits": 200 - i,
                    "list_response_bytes": 1000,
                },
                "chat-read": {"total": 20_000},
            }
            for i in (0, 1)
        ]
        row = {"requests_us": requests, "operations": {"list": {"200": 2}}}
        self.assertNotIn("chat-read.previews", profile(row, "list", "inbox", 500)["mean_ms"])
        requests[1]["chat-read"]["previews"] = 10_000
        result = profile(row, "list", "inbox", 500)
        self.assertEqual(result["mean_ms"]["chat-read.previews"], 5)
        self.assertEqual(result["preview_hits"], 399)
        self.assertEqual(result["preview_queries"], 1)


class RequestProfiling(unittest.IsolatedAsyncioTestCase):
    async def test_join_by_id_and_drop_private_data(self):
        traffic = Traffic()
        traffic.begin = 10
        read, write = "a" * 32, "b" * 32
        observe = traffic.observe(read, 10.1)
        with patch("client_metrics.clock", return_value=10.2):
            await observe("http11.receive_response_headers.complete", {"token": "private"})
            await observe("untrusted", {"value": "private"})
        traffic.observe(write, 10)
        traffic.record("list", 200, 10.1, 10.3, read)
        traffic.record("send", 201, 10, 10.5, write)
        samples = {
            "inbox": {"_requests": {read: {"total": 150_000}}},
            "chat-read": {"_requests": {read: {"previews": 80_000}}},
            "identity": {"_requests": {read: {"total": 7000}, write: {"total": 17_000}}},
            "chat-write": {"_requests": {write: {"wait": 340_000}}},
        }
        sent, listed = rows = correlate(traffic, samples)
        self.assertEqual(
            listed["client"], {"total": 200_000, "offset": 100_000, "headers": 100_000}
        )
        self.assertEqual(listed["chat-read"]["previews"], 80_000)
        self.assertEqual(sent["identity"]["total"], 17_000)
        self.assertEqual(sent["chat-write"]["wait"], 340_000)
        self.assertNotIn("chat-write", listed)
        self.assertNotIn("chat-read", sent)
        for secret in (read, write, "private", "untrusted", "token"):
            self.assertNotIn(secret, json.dumps(rows))

    def test_incomplete_sample_remains_visible_and_raw_values_are_rejected(self):
        traffic = Traffic()
        traffic.record("send", "ReadTimeout", 0, 0.1, "id")
        self.assertEqual(
            correlate(traffic, {}),
            [{"operation": "send", "status": "timeout", "client": {"total": 100_000}}],
        )
        for invalid in ("text", -1, True):
            with self.assertRaises(ValueError):
                correlate(traffic, {"chat": {"_requests": {"id": {"total": invalid}}}})

    async def test_native_probe_is_read_only_for_running_go_services(self):
        stack = SimpleNamespace(
            pool_limits={"chat": 7, "chat-write": 8}, compose=AsyncMock(return_value="{}")
        )
        expected = {"chat-write": {"_requests": {}}, "session": {"_requests": {}}}
        self.assertEqual(await go_timings(stack), expected)
        self.assertEqual(
            {call.args[2:4] for call in stack.compose.await_args_list},
            {("chat-write", "wget"), ("session", "wget")},
        )
        stack.pool_limits["chat-read"] = 15
        self.assertEqual(await go_timings(stack), expected | {"chat-read": {"_requests": {}}})

    async def test_per_second_samples_do_not_duplicate_queue_probes(self):
        for detailed in (False, True):
            previous = {"db": 0, "file-delivery": 0}
            sample = AsyncMock(side_effect=[(previous | {"db": i}, {}) for i in (200_000, 700_000)])
            timeline = Timeline(sample, previous)
            timeline.begin -= 3
            result = {"scheduled": 20, "rate": 10}
            queues = AsyncMock(return_value={})
            with patch("window_metrics.pressure", side_effect=[{"cpu": v} for v in (10, 30, 75)]):
                async with timeline.during(result, queues, detailed=detailed):
                    pass
            queues.assert_awaited_once()
            self.assertEqual([r["deadline_s"] for r in result["offered"]], [2])
            if detailed:
                self.assertEqual([r["cpu_s"]["db"] for r in result["intervals"]], [0.2, 0.5])
                self.assertEqual([r["pressure_us"]["cpu"] for r in result["intervals"]], [20, 45])
            else:
                self.assertNotIn("intervals", result)
