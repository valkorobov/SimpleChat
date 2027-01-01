"""Regression checks for the Go Profile routes and the read-only workload."""

import io
import json
import os
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import inbox
import profile_metrics
import profile_storage
import read_metrics
import session_metrics
from fixture import Stack
from window_metrics import Timeline


def stand(owner, resolver=None):
    env = {
        "LOAD_PROFILE_OWNER": owner,
        "LOAD_SESSION": "go",
        "SIMPLECHAT_PROFILE_OWNER": "production",
    }
    if resolver:
        env["LOAD_PROFILE_SESSION_OWNER"] = resolver
    with patch.dict(os.environ, env, clear=True):
        return Stack(None)


class ProfileCases(unittest.IsolatedAsyncioTestCase):
    def test_isolated_variants(self):
        with patch.dict(os.environ, {}, clear=True):
            ordinary = Stack(None)
        self.assertIsNone(ordinary.profile_owner)
        self.assertEqual(ordinary.profile_metadata["profile_impl"], "go")
        self.assertIn("profile_sha256", ordinary.profile_metadata)
        for owner in ("profile", "identity"):
            stack = stand(owner)
            self.assertEqual(stack.env["SIMPLECHAT_PROFILE_OWNER"], owner)
            self.assertEqual(stack.env["SIMPLECHAT_PROFILE_SESSION_OWNER"], "session")
            self.assertEqual(stack.profile_metadata["profile_impl"], "go")
            self.assertEqual(stack.profile_metadata["profile_owner"], owner)
            self.assertEqual(
                stack.profile_metadata["profile_sha256"],
                ordinary.profile_metadata["profile_sha256"],
            )
        for owner, resolver in (("bad", None), ("profile", "other")):
            with self.assertRaises(ValueError):
                stand(owner, resolver)

    async def test_detect_misrouting_and_wrong_process_before_load(self):
        stack = stand("identity")
        stack.compose = AsyncMock(side_effect=["id", "identity", "identity", "session"])
        with patch("read_metrics.inspect", side_effect=["image /usr/local/bin/profile", "image"]):
            await stack.verify_profile()
        for wrong in ("wrong", "profile"):
            stack.compose = AsyncMock(side_effect=["id", "identity", wrong])
            with (
                patch(
                    "read_metrics.inspect", side_effect=["image /usr/local/bin/profile", "image"]
                ),
                self.assertRaisesRegex(RuntimeError, "PROFILE_OWNER"),
            ):
                await stack.verify_profile()
        stack.compose = AsyncMock(return_value="id")
        with (
            patch("read_metrics.inspect", side_effect=["image uvicorn", "image"]),
            self.assertRaisesRegex(RuntimeError, "implementation"),
        ):
            await stack.verify_profile()

    async def test_profile_checks_keep_normal_session_requirements(self):
        ops = {"me": {"200": 3}, "search": {200: 4}, "send": {201: 5}, "list": {200: 2}}
        for route, owner, direct, rpc, local in (
            ("profile", "session", False, 12, 0),
            ("profile", "identity", False, 5, 7),
            ("identity", "session", True, 5, 0),
        ):
            stack = stand(route, owner)
            payload = [
                {"resolve": rpc, "resolve_inbox": 2, "updated": 0},
                {
                    "resolve": local,
                    "profile_lookup": 0 if direct else 7,
                    "profile_export": 3,
                    "profile_me": 3 if direct else 0,
                    "profile_search": 4 if direct else 0,
                    "unknown": "private",
                },
            ]
            stack.compose = AsyncMock(side_effect=[json.dumps(p) for p in payload])
            sample = await session_metrics.counters(stack)
            self.assertNotIn("unknown", sample)
            counts = session_metrics.delta(dict.fromkeys(sample, 0), sample)
            session_metrics.check_profile_routing(stack, counts, ops)
            for change in (
                {"resolve": rpc - 1},
                {"resolve_inbox": 1},
                {"profile_lookup": 1},
                {"profile_me": 2},
            ):
                with self.assertRaises(RuntimeError):
                    session_metrics.check_profile_routing(stack, counts | change, ops)
            if local:
                with self.assertRaises(RuntimeError):
                    session_metrics.check_profile_routing(
                        stack, counts | {"identity_resolve": 6}, ops
                    )

    async def test_read_only_window_issues_two_streams_and_checks_all_fields(self):
        users = {f"load{i:04}": str(i) for i in range(8)}
        data = ([{"X-Index": str(i)} for i in range(4)], [], [], {})

        def response(request):
            self.assertEqual(request.method, "GET")
            name = "load000" + request.headers["X-Index"]
            if request.url.path != "/v1/me":
                name = f"load{int(request.headers['X-Index']) + 4:04}"
                self.assertEqual(request.url.path, "/v1/profiles/by-username/@" + name.upper())
            card = profile_metrics.expected(users, name)
            if name in ("load0002", "load0006"):
                card["display_name"] = "stale"
            return httpx.Response(200, json=card)

        async with httpx.AsyncClient(
            base_url="https://test", transport=httpx.MockTransport(response)
        ) as http:
            load = inbox.DiagnosticLoad(http, data, None, None)
            with patch("asyncio.sleep", new_callable=AsyncMock):
                await load.writes("profile", 1, users, 8)
        self.assertEqual(load.errors, {"wrong_profile": 2})
        self.assertEqual(load.sends, [])
        self.assertEqual(load.result()["operations"], {"me": {200: 4}, "search": {200: 4}})

    def test_workload_does_not_inherit_message_rate(self):
        flags = ["--output", "ignored", "--cases", "profile", "--seconds", "60", "--strict"]
        options = inbox.parse_args(flags + ["--storage", "--storage-topology", "shared"])
        self.assertEqual(options.messages_per_second, [8])
        self.assertFalse(options.profile_background_pair)
        for option in ("--profile-background-pair", "--profile-stop-after-warmup"):
            self.assertTrue(inbox.parse_args(flags + [option]).profile_background_pair)
        for extra in (
            ["--messages-per-second", "10"],
            ["--cases", "combined,profile"],
            ["--cases", "combined", "--profile-stop-after-warmup"],
            ["--cases", "combined", "--profile-background-pair"],
            ["--profile-background-pair", "--pairs", "2"],
        ):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                inbox.parse_args(flags + extra)

    async def test_same_profile_event_before_both_background_windows(self):
        uid, event = uuid4(), uuid4()
        profiles = {"load0299": str(uid)}
        http = AsyncMock()
        http.get.return_value = httpx.Response(
            200, json=profile_metrics.expected(profiles, "load0299")
        )
        for background, stop in ((False, False), (True, False), (True, True)):
            report = {}
            stack = SimpleNamespace(
                profile_owner="identity",
                drain=AsyncMock(return_value={"inbox": 1}),
                compose=AsyncMock(return_value=""),
            )
            with (
                patch("profile_metrics._edit", return_value=(event, 2)) as edit,
                patch("profile_metrics._await_projection") as projection,
            ):
                await profile_metrics.warmup(
                    stack, http, [{}] * 300, profiles, report, background=background, stop=stop
                )
            self.assertEqual(
                report, {"profile_background_pair": background, "profile_stopped": stop}
            )
            self.assertEqual(stack.drain.await_count, int(background))
            if background:
                edit.assert_awaited_once_with(stack, uid, "load0299")
                projection.assert_awaited_once_with(stack, uid, "load0299", event, 2)
            else:
                edit.assert_not_awaited()
            if stop:
                stack.compose.assert_any_await("stop", "profile")
            else:
                stack.compose.assert_not_awaited()

    async def test_full_directory_check_never_restarts_or_repairs_profile(self):
        rows = [
            {
                "account_id": i,
                "username": f"load{i:04}",
                "display_name": str(i),
                "profile_version": 1,
            }
            for i in range(1000)
        ]
        rows[299].update(username="renamed0299", profile_version=3)
        stack = SimpleNamespace(
            databases={"identity": AsyncMock(), "profile": AsyncMock()},
            compose=AsyncMock(),
        )
        stack.databases["identity"].fetch.return_value = rows
        fetch = stack.databases["profile"].fetch
        fetch.return_value = rows
        profiles = await inbox.verify_directory(stack)
        self.assertEqual(len(profiles), 1000)
        self.assertEqual(profiles["renamed0299"], "299")
        for change in (
            [],
            [rows[-1] | {"display_name": "stale"}],
            [rows[-1] | {"profile_version": 2}],
        ):
            fetch.return_value = rows[:-1] + change
            with self.assertRaisesRegex(RuntimeError, "Incorrect synthetic profile directory"):
                await inbox.verify_directory(stack)
        stack.compose.assert_not_awaited()
        stack.databases["profile"].execute.assert_not_awaited()

    def test_only_warmup_and_recovery_may_add_notifications(self):
        for background, stopped, count in ((False, False, 0), (True, False, 1), (True, True, 2)):
            row = {
                "complete": True,
                "case": "profile",
                "round": 1,
                "profile_reads": 8,
                "scheduled": 8,
                "rate": 8,
                "accepted": 0,
                "retries": 0,
                "errors": {},
                "reference": {"unchanged": True},
                "admission": {"admitted": 0, "rejected": 0},
                "operations": {op: {"200": 4} for op in ("me", "search")},
                "settle": {"notifications": int(background)},
                "drain": {"notifications": int(background)},
            }
            raw = {
                "passed": True,
                "strict": True,
                "diagnostics": False,
                "recover": False,
                "publication": "normal",
                "chat_read": "both",
                "chat_workers": 1,
                "chat_send_concurrency": 4,
                "chat_pool_limits": {"chat": 7, "chat-read": 15, "chat-write": 8},
                "written": 0,
                "accepted": 0,
                "profile_background_pair": background,
                "profile_stopped": stopped,
                "profile_impl": "go",
                "profile_owner": "identity",
                "rounds": 1,
                "seconds": 1,
                "queues": {
                    "inbox": count,
                    "outbox": 0,
                    "lag": dict.fromkeys(profile_storage.GROUPS, 0),
                },
                "messages_per_second": [8],
                "modes": ["v1"],
                "runs": [row],
            }
            profile_storage.check_profile_reads(raw)
            raw["queues"]["inbox"] += 1
            with self.assertRaises(ValueError):
                profile_storage.check_profile_reads(raw)
            raw["queues"]["inbox"] = count
            row["drain"]["notifications"] += 1
            with self.assertRaises(ValueError):
                profile_storage.check_profile_reads(raw)

    def test_group_memory_uses_matched_readings(self):
        data = read_metrics.stack_pss(
            [
                {"profile": 5120, "identity": 3072, "session": 1024, "chat": 1024},
                {"profile": 1024, "identity": 4096, "session": 2048, "chat": 4096},
            ]
        )
        self.assertEqual(data["profile_group"]["peak_mib"], 9)
        self.assertEqual(data["profile_group"]["end_mib"], 7)
        self.assertEqual(data["stack"]["peak_mib"], 11)

    async def test_memory_cadence_keeps_one_deadline_per_minute(self):
        timeline = Timeline(None, None, sample_memory=True)
        timeline.sample = AsyncMock(side_effect=lambda: {"cpu": {}})
        result = {"rate": 8, "scheduled": 480}
        with patch("window_metrics.asyncio.sleep", new_callable=AsyncMock):
            await timeline.idle(90)
            self.assertEqual(timeline.sample.await_count, 8)
            async with timeline.during(result, AsyncMock(return_value={})):
                pass
        self.assertEqual(timeline.sample.await_count, 14)
        self.assertEqual([x["deadline_s"] for x in result["offered"]], [60])
