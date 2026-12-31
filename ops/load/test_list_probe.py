"""List error attribution on the isolated workload, including timeouts before a reply."""

import asyncio
import os
import unittest
from unittest.mock import patch

import httpx
import list_probe
from fixture import environment
from inbox import DiagnosticLoad


class ListProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_rpc_retains_only_safe_fields(self):
        async def hold(request):
            await asyncio.Event().wait()

        async def application(scope, receive, send):
            async with httpx.AsyncClient(transport=httpx.MockTransport(hold)) as client:
                try:
                    async with asyncio.timeout(0.01):
                        await client.post(
                            "http://private/internal/inbox/snapshot", content="secret"
                        )
                except TimeoutError:
                    await send({"type": "http.response.start", "status": 503})

        result = []

        async def response(msg):
            result.append(msg)

        with patch.object(httpx.AsyncClient, "send", list_probe.send):
            await list_probe.measured(application)(
                {"type": "http", "path": "/v1/chats"}, None, response
            )
        header = result[0]["headers"][0][1].decode()
        self.assertNotIn("secret", header)
        self.assertNotIn("private", header)
        parsed = list_probe.decode(header)
        self.assertEqual(parsed["attempts"][0]["op"], "snapshot")
        self.assertEqual(parsed["attempts"][0]["outcome"], "cancelled")
        self.assertEqual(list_probe.decode("arbitrary/header"), {"source": "unknown"})
        self.assertEqual(list_probe.decode(None), {"source": "unknown"})

    @unittest.skipUnless(
        os.getenv("SIMPLECHAT_TEST_TOPOLOGY_LIST") == "1", "opt-in local Docker test"
    )
    async def test_real_gateway_chat_read_timeout_and_recovery(self):
        # Only the fresh synthetic chat_db holds this lock. The test exercises
        # the ordinary four-second deadline, not the public deployment.
        with patch.dict(
            os.environ,
            LOAD_CHAT_READ="both",
            LOAD_SESSION="go",
            LOAD_SESSION_WORKLOAD="standard",
            LOAD_CHAT_WORKERS="1",
            LOAD_CHAT_SEND_CONCURRENCY="4",
        ):
            async with (
                environment(
                    None, inbox_mode="v1", storage=True, storage_topology="chat-notifications"
                ) as (db, data, tls, endpoint, stack),
                httpx.AsyncClient(
                    base_url="https://" + endpoint, verify=tls, timeout=20, trust_env=False
                ) as http,
            ):
                load = DiagnosticLoad(http, data, tls, endpoint)
                async with db.transaction():
                    await db.execute("LOCK TABLE chats IN ACCESS EXCLUSIVE MODE")
                    failed = await load.api(200, "/chats", label="combined.list")
                    self.assertIsNone(failed)
                    failure = load.list_failures[0]
                    self.assertEqual(failure["status"], 503)
                    self.assertEqual(failure["source"], "inbox")
                    self.assertTrue(
                        any(
                            x["op"] == "snapshot"
                            and x["outcome"] in ("timeout", "cancelled", "transport")
                            for x in failure["attempts"]
                        ),
                        failure,
                    )
                restored = await load.api(200, "/chats", label="combined.list")
                self.assertEqual(len(restored["items"]), 200)
            self.assertTrue(stack.storage_meta["cleaned"])
