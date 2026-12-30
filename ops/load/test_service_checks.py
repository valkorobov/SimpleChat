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
    async def test_chat_write_requires_all_commands_on_one_instance(self):
        counters = {"instance": "first", "admitted": 5, "actions": 12}

        def respond(request):
            self.assertEqual(str(request.url), "http://chat-write:8000/internal/admission")
            return httpx.Response(200, json=counters)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as api:
            with redirect_stdout(io.StringIO()):
                async with CHECK["check_write_routing"](api):
                    counters.update(admitted=7, actions=17)
            for changes in ({"admitted": 1}, {"actions": 4}, {"instance": "restarted"}):
                counters.update(instance="first", admitted=0, actions=0)
                with (
                    self.subTest(changes=changes),
                    self.assertRaisesRegex(RuntimeError, "Chat Write"),
                ):
                    async with CHECK["check_write_routing"](api):
                        counters.update({"admitted": 2, "actions": 5} | changes)

    async def test_all_message_commands_require_chat_write_spans(self):
        check = CHECK["check_actions"]
        message = {"message_id": "id", "chat_id": "chat", "text": "test", "content_version": 1}
        created = httpx.Response(201, json=message)
        sender = {"Authorization": "Bearer token", "X-Session-Id": "session"}
        edit = {"text": "Исправлено из Compose"}
        responses = iter(
            [
                httpx.Response(200, json=edit),
                httpx.Response(409, json={"code": "version_conflict", "current": edit}),
                httpx.Response(
                    200, json={"reactions": [{"emoji_id": "like", "count": 1, "mine": True}]}
                ),
                httpx.Response(200, json={"reactions": []}),
                httpx.Response(200, json={"deleted_at": "now", "text": ""}),
            ]
        )
        verify = AsyncMock()
        async with httpx.AsyncClient(
            base_url="http://api:8000/v1/", transport=httpx.MockTransport(lambda _: next(responses))
        ) as api:
            with (
                patch.dict(check.__globals__, check_route_trace=verify),
                redirect_stdout(io.StringIO()),
            ):
                await check(api, sender, created, traces=True)
        expected = {
            "POST /v1/chats/{chat_id}/messages",
            "PATCH /v1/messages/{message_id}",
            "DELETE /v1/messages/{message_id}",
            "PUT /v1/messages/{message_id}/reactions/{emoji_id}",
            "DELETE /v1/messages/{message_id}/reactions/{emoji_id}",
        }
        self.assertEqual(verify.await_count, len(expected))
        for call in verify.await_args_list:
            owners = call.args[2]
            self.assertIn(("identity", "POST /internal/resolve"), owners)
            [(owner, route)] = owners - {("identity", "POST /internal/resolve")}
            self.assertEqual(owner, "chat-write")
            expected.remove(route)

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

    async def test_session_routes_inbox_and_public_reads_independently_of_snapshots(self):
        check = CHECK["check_read_traces"]
        history = "GET /v1/chats/{chat_id}/messages"
        for mode, owner in (("combined", "identity"), ("go", "session")):
            verify = AsyncMock()
            with (
                self.subTest(mode=mode),
                patch.dict(check.__globals__, check_route_trace=verify),
                redirect_stdout(io.StringIO()),
            ):
                await check("both", "listing", {history: "messages"}, [], mode)
                verify.assert_any_await(
                    "messages", [], {("chat-read", history), (owner, "POST /internal/resolve")}
                )
                verify.assert_any_await(
                    "listing",
                    [],
                    {
                        ("inbox", "GET /v1/chats"),
                        ("chat-read", "POST /internal/inbox/snapshot"),
                        (owner, "POST /internal/resolve-inbox"),
                    },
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
