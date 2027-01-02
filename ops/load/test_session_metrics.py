"""Regression tests for the disposable Session A/B/C comparison."""

import json
import os
import unittest
from collections import Counter
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import host_guard
import session_metrics as metrics
from fixture import Stack
from profile_chat import profile
from read_metrics import identity_usage


def configured(mode, workload="standard"):
    with patch.dict(
        os.environ,
        {
            "LOAD_SESSION": mode,
            "LOAD_CHAT_READ": "both",
            "LOAD_SESSION_WORKLOAD": workload,
            "SIMPLECHAT_SESSION_PASSWORD": "live",
            "SIMPLECHAT_SESSION_CHAT_RPC_KEY": "live",
            "SIMPLECHAT_PROFILE_SESSION_OWNER": "other",
        },
        clear=True,
    ):
        return Stack(None)


class SessionControls(unittest.IsolatedAsyncioTestCase):
    def test_isolated_credentials_and_equal_total_connection_budget(self):
        for mode in ("split", "combined", "go"):
            stack = configured(mode)
            self.assertEqual(stack.session_mode, mode)
            self.assertEqual(stack.session_workload, "standard")
            self.assertEqual(sum(stack.session_metadata["session_pool_limits"].values()), 15)
            self.assertEqual(stack.env["SIMPLECHAT_SESSION_OWNER"] == "session", mode == "go")
            self.assertEqual(stack.env["SIMPLECHAT_INBOX_SESSION_MODE"] == "split", mode == "split")
            self.assertNotIn("session", stack.command)
            self.assertNotEqual(stack.env["SIMPLECHAT_SESSION_PASSWORD"], "live")
            self.assertNotIn("SIMPLECHAT_PROFILE_SESSION_OWNER", stack.env)
            keys = {
                value
                for key, value in stack.env.items()
                if key.startswith("SIMPLECHAT_SESSION_") and key.endswith("_RPC_KEY")
            }
            self.assertEqual(len(keys), len(metrics.CLIENTS) + 1)
            self.assertNotIn("live", keys)
            for value in keys:
                self.assertNotIn(value, json.dumps(stack.session_metadata))
        for mode, workload in (("bad", "standard"), ("split", "unknown")):
            with self.assertRaises(ValueError):
                configured(mode, workload)

    async def test_check_actual_container_settings_instead_of_trusting_the_environment(self):
        stack = configured("go")
        stack.compose = AsyncMock(side_effect=["ids", "a" * 64 + " /usr/local/bin/session"])
        rows = [
            f"{role} image run SIMPLECHAT_SESSION_OWNER=session"
            + (" SIMPLECHAT_INBOX_SESSION_MODE=combined" if role == "inbox" else "")
            for role in metrics.CLIENTS
        ]
        rows += [
            "identity python uvicorn SIMPLECHAT_IDENTITY_POOL_SIZE=7 SIMPLECHAT_SESSION_STATS=1",
            "session go /usr/local/bin/session SIMPLECHAT_SESSION_POOL_SIZE=8",
        ]
        output = "\n".join(rows)
        with patch("session_metrics.inspect", side_effect=[output, "go"]):
            await metrics.verify(stack)
        self.assertEqual(stack.session_metadata["identity_image"], "python")
        self.assertEqual(stack.session_metadata["session_binary_sha256"], "a" * 64)
        stack.compose = AsyncMock(return_value="ids")
        for invalid in (
            output.replace("OWNER=session", "OWNER=identity", 1),
            output.replace("SIZE=7", "SIZE=15"),
            output.replace("MODE=combined", "MODE=split"),
            output.split("\nsession ")[0],
            output + "\n" + rows[-1],
        ):
            with (
                patch("session_metrics.inspect", return_value=invalid),
                self.assertRaises(RuntimeError),
            ):
                await metrics.verify(stack)

    async def test_count_rpc_calls_and_reject_wrong_routes_or_counter_resets(self):
        operations = {"send": {201: 25}, "retry": {"200": 5}, "list": {"200": 5}}
        start = dict.fromkeys(metrics.COUNTERS, 0)
        for mode in ("split", "combined", "go"):
            combined = mode != "split"
            expected = {
                "resolve": 30 if combined else 35,
                "resolve_inbox": 5 if combined else 0,
                "security_preview": 0 if combined else 5,
                "updated": 3,
            }
            raw = expected | {"extra": "never-export"}
            if mode == "go":
                del raw["security_preview"]
            stack = SimpleNamespace(
                session_mode=mode, compose=AsyncMock(return_value=json.dumps(raw))
            )
            current = await metrics.counters(stack)
            self.assertEqual(metrics.delta(start, current), expected)
            with self.assertRaises(RuntimeError):
                metrics.delta(current, start)
            metrics.check_routing(mode, current, operations)
            for wrong in (
                current | {"resolve": 1},
                current | {"security_preview": 0, "resolve_inbox": 0},
            ):
                with self.assertRaises(RuntimeError):
                    metrics.check_routing(mode, wrong, operations)

    async def test_reference_guard_runs_before_the_measured_window(self):
        with patch("host_guard.state", return_value=["changed"]), self.assertRaises(RuntimeError):
            async with host_guard.protect(None, ["expected"]):
                self.fail("guard did not stop the workload")

    def test_activity_crosses_transports_and_eligibility_for_real_senders(self):
        # The group writer is user 0, direct writers are 200, 202, ..., 298.
        self.assertTrue(metrics._web(metrics.WEB_LIST))
        self.assertFalse(metrics._web(metrics.IOS_LIST))
        self.assertEqual(
            {(metrics._web(i), metrics._eligible(i)) for i in range(200, 300, 2)},
            {(True, True), (False, True), (True, False), (False, False)},
        )

    async def test_activity_audit_rejects_missing_and_premature_updates_but_allows_races(self):
        ids = [uuid4() for _ in range(8)]
        headers = [{"X-Session-Id": str(sid)} for sid in ids]
        sends = [SimpleNamespace(user=i, ack="ok") for i in (0, 0, 2, 4, 6)]
        for changes, count, expected in (
            ({0: 1, 2: 2}, 3, {}),
            ({}, 0, {"missing_activity_updates": 1}),
            ({0: 1}, 1, {"missing_activity_updates": 1}),
            ({0: 1, 2: 2}, 1, {"missing_activity_updates": 1}),
            ({0: 1, 2: 2, 4: 59}, 3, {"unexpected_activity_updates": 1}),
            ({0: 1, 2: 2, 4: 60}, 3, {}),
        ):
            errors = Counter()
            report = {"session_rpc": {"updated": count}}
            rows = [
                {"id": sid, "offset_s": changes.get(i, -90 if i < 4 else 0)}
                for i, sid in enumerate(ids)
            ]
            db = SimpleNamespace(fetch=AsyncMock(return_value=rows))
            stack = SimpleNamespace(databases={"identity": db})
            await metrics.audit_activity(stack, headers, None, sends, report, errors)
            self.assertEqual(errors, expected)
            self.assertEqual(report["sessions_changed"], len(changes))
            self.assertEqual(report["activity_audit"]["web_sends"], 3)
            self.assertEqual(report["activity_audit"]["ios_sends"], 2)
            self.assertEqual(report["activity_audit"]["eligible_senders"], 2)
            self.assertNotIn(str(ids[0]), json.dumps(report))

    async def test_denial_checks_are_isolated_and_fail_on_false_success(self):
        db = SimpleNamespace(transaction=nullcontext, execute=AsyncMock())
        stack = SimpleNamespace(name="simplechat", databases={"identity": db})
        headers = [{"X-Session-Id": str(uuid4())} for _ in range(300)]
        http = SimpleNamespace(get=AsyncMock())
        with self.assertRaises(RuntimeError):
            await metrics.check_revocation(stack, http, headers)
        db.execute.assert_not_awaited()
        stack.name = "sc-load-test"
        http.get.return_value = SimpleNamespace(status_code=200)
        with self.assertRaisesRegex(RuntimeError, "still accepted"):
            await metrics.check_revocation(stack, http, headers)
        http.get.return_value = SimpleNamespace(
            status_code=401, json=lambda: {"code": "invalid_session"}
        )
        self.assertEqual(
            await metrics.check_revocation(stack, http, headers),
            {"revoked_web": 401, "expired_ios": 401},
        )

    def test_pair_pss_uses_simultaneous_samples_and_reports_missing_windows(self):
        for second in ([1, 25], [1, None]):
            memory = {
                role: {
                    "pss_start_mib": 1,
                    "pss_end_mib": 2,
                    "pss_by_second": dict(enumerate(series)),
                }
                for role, series in (("session", second), ("identity", [80, 60]))
            }
            window = {
                "cpu": {"seconds": {"session": 1, "identity": 2}},
                "memory": memory,
                "until_drained": {
                    "cpu": {"seconds": {"session": 2, "identity": 3}, "stack_seconds": 50}
                },
                "send_audit": {"confirmed": 100},
            }
            result = identity_usage(window)
            self.assertEqual(result["cpu_seconds_per_1000_confirmed"]["identity_total"], 50)
            self.assertEqual(result["pss_start_mib"], 2)
            self.assertEqual(result["pss_end_mib"], 4)
            self.assertEqual(result["pss_peak_mib"], 85 if second[-1] else None)
            self.assertEqual(result["pss_missing"], 0 if second[-1] else 1)

    def test_session_profile_does_not_require_identity_process_for_go_rpcs(self):
        request = {
            "operation": "list",
            "client": {"total": 123_000},
            "session": {"total": 30_000, "preview_sql": 7_000},
            "inbox": {"total": 80_000, "chat": 25_000, "rows": 200, "list_response_bytes": 1000},
            "chat-read": {"total": 20_000, "previews": 10_000},
        }
        row = {"session_rpc": {}, "operations": {"list": {"200": 1}}, "requests_us": [request]}
        summary = profile(row, "list", "inbox", 500)
        self.assertEqual(summary["resolver"], "session")
        self.assertEqual(summary["matched"], 1)
        self.assertEqual(summary["with_preview_sql"], 1)
        self.assertEqual(summary["mean_ms"]["session.preview_sql"], 7)
        self.assertEqual(summary["resolver_stages"]["preview_sql"], {"n": 1, "p95_ms": 7})
        request["identity"] = {"total": 20_000, "preview_total": 10_000}
        del request["session"]
        summary = profile(row, "list", "inbox", 500)
        self.assertEqual(summary["mean_ms"]["identity_server"], 30)


class RealtimeCounters(unittest.IsolatedAsyncioTestCase):
    async def test_only_aggregate_fields_and_valid_loopback_services(self):
        import httpx

        stack = configured("go")
        stack.realtime_probe = True
        stack.realtime_metadata = {"impl": "go"}
        stack.port = AsyncMock(side_effect=[10101, 10102, 10103, 10104, 10102, 10103])
        key = stack.env["SIMPLECHAT_INTERNAL_TOKEN"]
        fail = False

        def result(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            self.assertEqual(request.url.path, "/internal/stats")
            if request.url.port == 10103:
                self.assertNotIn("X-Internal-Token", request.headers)
            else:
                self.assertEqual(request.headers["X-Internal-Token"], key)
            row = dict.fromkeys((*metrics.REALTIME_COUNTERS, *metrics.RESOLVER_COUNTERS), 0)
            if request.url.port == 10102:
                for name in metrics.ACTIVE_COUNTERS:
                    del row[name]
            row["private"] = key
            if fail:
                row["active_ids"] = True
            return httpx.Response(200, json=row)

        client = httpx.AsyncClient
        with patch(
            "session_metrics.httpx.AsyncClient",
            side_effect=lambda **kw: client(**kw, transport=httpx.MockTransport(result)),
        ):
            before = await metrics.realtime_counters(stack)
            self.assertNotIn(key, json.dumps(before))
            self.assertEqual(before, await metrics.realtime_counters(stack))
            self.assertEqual(stack.port.await_count, 3)
            stack.realtime_metadata = {"impl": "go"}
            self.assertEqual(before, await metrics.realtime_counters(stack))
            self.assertEqual(stack.port.await_count, 6)
            fail = True
            with self.assertRaises(RuntimeError):
                await metrics.realtime_counters(stack)
            stack.name = "simplechat"
            with self.assertRaises(RuntimeError):
                await metrics.realtime_counters(stack)

    def test_account_for_inflight_calls_separately_and_reject_wrong_active_owner(self):
        counts = {
            "identity_consume": 3,
            "identity_consume_results": 2,
            "realtime_consume": 3,
            "realtime_consume_results": 2,
            "realtime_active": 2,
            "realtime_active_ids": 16,
            "realtime_active_results": 12,
            "session_active": 2,
            "session_active_ids": 15,
            "session_active_results": 13,
        }
        self.assertEqual(
            metrics.check_realtime_routing(counts),
            {
                "active": 0,
                "active_ids": 1,
                "active_results": -1,
                "consume": 0,
                "consume_results": 0,
            },
        )
        with self.assertRaises(RuntimeError):
            metrics.check_realtime_routing(counts | {"identity_active": 1})
        previous = {"realtime_queue_max": 4, "realtime_active": 2}
        current = {"realtime_queue_max": 5, "realtime_active": 6}
        self.assertEqual(
            metrics.delta(previous, current), {"realtime_queue_max": 5, "realtime_active": 4}
        )
