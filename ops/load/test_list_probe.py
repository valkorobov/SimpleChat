"""List error attribution on the isolated workload, including timeouts before a reply."""

import os
import unittest
from unittest.mock import patch

import httpx
import list_probe
from fixture import environment
from inbox import DiagnosticLoad


class ListProbeTests(unittest.IsolatedAsyncioTestCase):
    def test_go_and_archived_attempts_retain_only_safe_fields(self):
        header = "resolve_inbox/complete/response/200/41/581,snapshot/headers/timeout/0/27/4000001"
        parsed = list_probe.decode(header)
        first, last = parsed["attempts"]
        self.assertEqual(first["op"], "resolve_inbox")
        self.assertEqual(last["op"], "snapshot")
        self.assertEqual(last["outcome"], "timeout")
        self.assertEqual(last["total_us"], 4000001)
        self.assertEqual(list_probe.failure_header(parsed["attempts"]), header)
        legacy = "snapshot/headers/cancelled/0/0/4211111"
        self.assertEqual(list_probe.decode(legacy)["attempts"][0]["outcome"], "cancelled")
        self.assertEqual(list_probe.decode("inbox"), {"source": "inbox", "attempts": []})
        for malformed in (
            None,
            "arbitrary/header",
            "private/headers/timeout/0/0/1",
            header + "/secret",
        ):
            self.assertEqual(list_probe.decode(malformed), {"source": "unknown"})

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
