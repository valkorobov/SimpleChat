"""Verify the disposable check-services trace assertions without a Grafana stack."""

import io
import runpy
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

CHECK = runpy.run_path(str(Path(__file__).resolve().parents[1] / "check-services.py"))


class ServiceChecks(unittest.IsolatedAsyncioTestCase):
    async def test_trace_owners_follow_independent_read_switches(self):
        check = CHECK["check_read_traces"]
        history = "GET /v1/chats/{chat_id}/messages"
        for mode, public, snapshot in (
            ("off", "chat", "chat"),
            ("snapshot", "chat", "chat-read"),
            ("public", "chat-read", "chat"),
            ("both", "chat-read", "chat-read"),
        ):
            verify = AsyncMock()
            with (
                self.subTest(mode=mode),
                patch.dict(check.__globals__, check_route_trace=verify),
                redirect_stdout(io.StringIO()),
            ):
                await check(mode, "listing", {history: "messages"}, [])
                verify.assert_any_await(
                    "messages", [], {(public, history), ("identity", "POST /internal/resolve")}
                )
                verify.assert_any_await(
                    "listing",
                    [],
                    {("inbox", "GET /v1/chats"), (snapshot, "POST /internal/inbox/snapshot")},
                )

    async def test_v2_snapshot_requires_its_server_span(self):
        name = "POST /internal/inbox/snapshot"

        def batch(owner):
            service = {"key": "service.name", "value": {"stringValue": owner}}
            return {
                "resource": {"attributes": [service]},
                "scopeSpans": [{"spans": [{"name": name + "-v2"}]}],
            }

        batches = [batch("inbox")]

        async def trace(_request):
            page = httpx.Response(200, json={"batches": batches})
            batches.append(batch("chat-read"))
            return page

        client = httpx.AsyncClient(transport=httpx.MockTransport(trace))
        with (
            patch.object(httpx, "AsyncClient", return_value=client),
            patch("asyncio.sleep", side_effect=[None, None]) as wait,
        ):
            await CHECK["check_route_trace"](
                httpx.Response(200, headers={"x-trace-id": "fake"}), [], {("chat-read", name)}
            )
            self.assertEqual(wait.await_count, 2)
