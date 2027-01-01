"""Exercise the failure drill with an in-memory Compose stand-in."""

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import failures
import httpx
import reads

MODE = "SIMPLECHAT_INBOX_SNAPSHOT"


class RollbackTests(unittest.IsolatedAsyncioTestCase):
    def test_inbox_mode_is_explicit_and_defaults_to_v1(self):
        opts = ["--output", "ignored"]
        self.assertEqual(reads.parse_args(opts).inbox_mode, "v1")
        for mode in ("v2", "v2-preview"):
            self.assertEqual(reads.parse_args(opts + ["--inbox-mode", mode]).inbox_mode, mode)
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            reads.parse_args(opts + ["--inbox-mode", "v3"])

    async def drill(self, *, mismatch=False, image="older"):
        changed = []
        images = {"chat": "current", "inbox": "current"}
        stack = SimpleNamespace(command=["compose"], env={MODE: "v2-preview"})

        async def compose(*args):
            service = args[-1]
            if args[0] == "images":
                return images[service]
            if args[0] == "exec":
                return stack.env[MODE]
            self.assertEqual(args[0], "up")
            self.assertIn("--no-deps", args)
            images[service] = stack.env.get("LOAD_LEGACY_INBOX", "current")
            changed.append((service, images[service], stack.env[MODE]))

        def respond(request):
            self.assertIn("current", images.values())
            if "older" in images.values():
                self.assertEqual(stack.env[MODE], "v1")
            if mismatch and images["chat"] == "older":
                return httpx.Response(200, json={"items": []})
            saved = "include_saved" in request.url.params
            return httpx.Response(200, json={"items": [1], "saved": saved})

        stack.compose = compose
        expected = {"items": [1], "saved": False}
        try:
            async with httpx.AsyncClient(
                base_url="https://test", transport=httpx.MockTransport(respond)
            ) as api:
                with redirect_stdout(io.StringIO()):
                    await failures.verify_inbox_protocols(stack, api, {}, expected, image)
        finally:
            self.assertEqual(stack.command, ["compose"])
            self.assertEqual(stack.env, {MODE: "v2-preview"})
            self.assertEqual(images, {"chat": "current", "inbox": "current"})
        return changed

    async def test_mixed_versions_then_protocol_and_image_rollback(self):
        changed = await self.drill()
        self.assertEqual(changed[0], ("inbox", "current", "v1"))
        self.assertFalse(any(role == "inbox" and tag != "current" for role, tag, _ in changed))
        self.assertEqual(changed[-3], ("chat", "older", "v1"))
        self.assertEqual(changed[-2], ("chat", "current", "v1"))
        for series in (changed, await self.drill(image=None)):
            self.assertEqual(
                [mode for role, tag, mode in series if role == "inbox" and tag == "current"],
                ["v1", "v2", "v2-preview", "v2", "v1", "v2-preview"],
            )

    async def test_mismatching_page_or_wrong_image_fails_after_restoring_the_stack(self):
        with self.assertRaisesRegex(RuntimeError, "List changed"):
            await self.drill(mismatch=True)
        with self.assertRaisesRegex(RuntimeError, "Expected an older"):
            await self.drill(image="current")

    async def test_owner_return_must_repopulate_projection(self):
        cache = AsyncMock()
        cache.fetchval.return_value = 0
        stack = SimpleNamespace(compose=AsyncMock(), env={}, databases={"inbox": cache})
        profile = {"account_id": str(uuid4()), "username": "demo"}
        inbox = {"items": [1]}
        api = AsyncMock()
        api.get.side_effect = lambda path, **kwargs: httpx.Response(
            200, json=inbox if path == "/v1/chats" else profile
        )
        with self.assertRaisesRegex(RuntimeError, "refill"):
            await failures.verify_rollback(stack, api, {}, profile, inbox)
        cache.execute.assert_awaited_once()
        self.assertEqual(stack.env, {})
