"""Protect the disposable benchmark protocol and the reference host."""

import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import host_guard
import httpx
import inbox
import remote_load
from fixture import Stack


class RemoteTests(unittest.IsolatedAsyncioTestCase):
    async def test_storage_disconnect_cancels_coordinator_and_unwinds_fixture(self):
        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        cleaned = asyncio.Event()

        async def coordinator():
            async with remote_load.coordinator_guard():
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.set()

        with (
            os.fdopen(read_fd) as pipe,
            patch("sys.stdin", pipe),
            patch.dict(os.environ, {"SSH_CONNECTION": "test"}),
            self.assertRaises(asyncio.CancelledError),
        ):
            async with asyncio.timeout(3):
                await asyncio.create_task(coordinator())
        self.assertTrue(cleaned.is_set())

    async def test_lowest_roundtrip_bounds_clock_estimate(self):
        with (
            patch(
                "remote_load.monotonic_ns",
                side_effect=[i * 1000 for i in (0, 40, 50, 80, 90, 100, 120, 180, 190, 250)],
            ),
            patch("remote_load.request", side_effect=[10, 52, 89, 140, 212]),
        ):
            self.assertEqual(await remote_load.clock_offset(), {"rtt_us": 10, "offset_us": 6})

    async def test_go_inbox_and_notifications_use_base_go_images(self):
        with patch.dict(os.environ, {}, clear=True):
            stack = Stack(None)
        for service, verify, metadata in (
            ("notifications", stack.verify_notifications_image, stack.notifications_metadata),
            ("inbox", stack.verify_inbox_image, stack.inbox_metadata),
        ):
            self.assertFalse(
                any(
                    os.path.basename(arg).startswith(service)
                    for arg in stack.command
                    if arg.endswith(".yaml")
                )
            )
            self.assertEqual(metadata[f"{service}_impl"], "go")
            self.assertRegex(metadata[f"{service}_sha256"], "^[0-9a-f]{64}$")
            stack.compose = AsyncMock(return_value="container")
            path = f"/usr/local/bin/{service}"
            for actual in ("id uvicorn", f"other {path}"):
                with (
                    patch("read_metrics.inspect", side_effect=[actual, "id"]),
                    self.assertRaises(RuntimeError),
                ):
                    await verify()
            with patch("read_metrics.inspect", side_effect=[f"id {path}", "id"]) as inspect:
                await verify()
                self.assertEqual(inspect.await_args.args[-1], f"{stack.name}-{service}-go:local")
            self.assertEqual(metadata[f"{service}_image"], "id")

    async def test_writer_is_always_go_and_has_isolated_credentials(self):
        for mode, budget in (("off", 15), ("both", 30)):
            with patch.dict(os.environ, {"LOAD_CHAT_READ": mode}, clear=True):
                keys = (
                    "SIMPLECHAT_CHAT_WRITE_PASSWORD",
                    "SIMPLECHAT_CHAT_WRITE_IDENTITY_RPC_KEY",
                    "SIMPLECHAT_CHAT_WRITE_PROFILE_RPC_KEY",
                )
                os.environ.update(dict.fromkeys(keys, "live"))
                stack = Stack(None)
            self.assertEqual(sum(stack.pool_limits.values()), budget)
            self.assertEqual(stack.env["SIMPLECHAT_CHAT_POOL_SIZE"], "7")
            self.assertEqual(stack.env["SIMPLECHAT_CHAT_WRITE_POOL_SIZE"], "8")
            self.assertNotIn("chat-write", stack.command)
            secrets = {stack.env[key] for key in keys}
            self.assertEqual(len(secrets), 3)
            self.assertNotIn("live", secrets)
            self.assertEqual(len(stack.writer_source), 64)
            stack.compose = AsyncMock(side_effect=["container", "7", "8", "0"])
            with patch("read_metrics.inspect", side_effect=["id /usr/local/bin/chat-write", "id"]):
                await stack.verify_writer()
            self.assertEqual(stack.writer_image, "id")
            stack.compose = AsyncMock(side_effect=["container", "15"])
            with (
                patch("read_metrics.inspect", side_effect=["id /usr/local/bin/chat-write", "id"]),
                self.assertRaisesRegex(RuntimeError, "CHAT_POOL_SIZE"),
            ):
                await stack.verify_writer()

    async def test_missing_extra_or_incorrect_writer_fails_verification(self):
        stack = Stack(None)
        for containers in ("", "one\ntwo"):
            stack.compose = AsyncMock(return_value=containers)
            with self.assertRaises(RuntimeError):
                await stack.verify_writer()
        stack.compose = AsyncMock(return_value="container")
        for actual in ("id uvicorn", "different /usr/local/bin/chat-write"):
            with (
                patch("read_metrics.inspect", side_effect=[actual, "id"]),
                self.assertRaises(RuntimeError),
            ):
                await stack.verify_writer()

    async def test_only_explicit_owner_controls_cross_the_fixture_boundary(self):
        for mode, public, snapshot in (
            ("off", "chat", "chat"),
            ("snapshot", "chat", "chat-read"),
            ("public", "chat-read", "chat"),
            ("both", "chat-read", "chat-read"),
        ):
            with patch.dict(
                os.environ,
                {
                    "LOAD_CHAT_READ": mode,
                    "SIMPLECHAT_CHAT_READ_PASSWORD": "live",
                    "SIMPLECHAT_CHAT_READ_OWNER": "live",
                },
            ):
                stack = Stack(None)
            self.assertNotEqual(stack.env.get("SIMPLECHAT_CHAT_READ_PASSWORD"), "live")
            self.assertEqual(stack.env["SIMPLECHAT_CHAT_READ_OWNER"], public)
            self.assertEqual(stack.env["SIMPLECHAT_INBOX_SNAPSHOT_OWNER"], snapshot)
            self.assertEqual("chat-read" in stack.command, mode != "off")
            services = "chat\ninbox\napi" + ("\nchat-read" if mode != "off" else "")
            stack.compose = AsyncMock(side_effect=[services, public, snapshot])
            await stack.verify_readers()
            stack.compose = AsyncMock(side_effect=[services, "wrong", snapshot])
            with self.assertRaises(RuntimeError):
                await stack.verify_readers()
        with patch.dict(os.environ, LOAD_CHAT_READ="api"), self.assertRaises(ValueError):
            Stack(None)

    async def test_reader_profile_uses_the_go_image_without_an_extra_compose_file(self):
        with patch.dict(os.environ, {}, clear=True):
            disabled = Stack(None)
            self.assertIsNone(disabled.read_impl)
            self.assertIsNone(disabled.reader_source)
            disabled.compose = AsyncMock()
            await disabled.verify_read_image()
            disabled.compose.assert_not_awaited()

            os.environ["LOAD_CHAT_READ"] = "both"
            reader = Stack(None)
            self.assertEqual(reader.read_impl, "go")
            self.assertEqual(reader.command[-2:], ["--profile", "chat-read"])
            self.assertEqual(reader.command.count("-f"), disabled.command.count("-f"))
            self.assertEqual(len(reader.reader_source), 64)
            self.assertNotEqual(reader.source, reader.reader_source)
        reader.compose = AsyncMock(return_value="container")
        for actual in (
            "sha256:1 /usr/local/bin/chat-read",
            "sha256:2 /usr/local/bin/chat-read",
            "sha256:1 uvicorn",
        ):
            inspect = AsyncMock(side_effect=[actual, "sha256:1"])
            with patch("read_metrics.inspect", inspect):
                if actual == "sha256:1 /usr/local/bin/chat-read":
                    await reader.verify_read_image()
                    self.assertEqual(
                        inspect.await_args.args[-1], f"{reader.name}-chat-read-go:local"
                    )
                else:
                    with self.assertRaises(RuntimeError):
                        await reader.verify_read_image()

    async def test_no_tokens_on_an_unconnected_terminal(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(RuntimeError):
            await remote_load.request("init", ["token"])

    async def test_synthetic_endpoint_must_be_loopback_and_match_the_project(self):
        stack = SimpleNamespace(
            name="sc-load-synthetic", port=AsyncMock(return_value=1111), compose=AsyncMock()
        )
        with self.assertRaises(RuntimeError):
            await remote_load.initialize(
                stack, "localhost:2222", ([{}] * 300, [""] * 250, [], {}), {}
            )
        stack.compose.assert_not_awaited()

    async def test_latency_uses_unauthorized_requests(self):
        client = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(401)))
        self.assertEqual((await remote_load.latency(client))["n"], 15)
        self.assertEqual(client.get.await_count, 15)
        client.get.return_value = httpx.Response(200)
        with self.assertRaises(RuntimeError):
            await remote_load.latency(client)

    async def test_reconciliation_can_add_failures_but_never_exports_request_bodies(self):
        load = inbox.DiagnosticLoad(None, ([], [], [], {}), None, None)
        reply = {
            "result": {"accepted": 1, "errors": {"slow_send": 1}},
            "sends": [
                {
                    "user": 0,
                    "chat": 1,
                    "body": {"text": "synthetic-secret"},
                    "ack": "id",
                    "status": 201,
                    "deadline": 0,
                    "start": 0,
                    "retry": False,
                }
            ],
            "traces": {},
            "generator_seconds": 0.1,
        }
        with patch("remote_load.request", return_value=reply):
            self.assertEqual(await remote_load.generate(load, "write", 1, 1, True), 0.1)
            load.errors["wrong_ack"] += 1
            self.assertEqual(load.result()["errors"], {"slow_send": 1, "wrong_ack": 1})
            self.assertNotIn("synthetic-secret", json.dumps(load.result()))
            with self.assertRaises(RuntimeError):
                await remote_load.generate(load, "write", 2, 1, True)

    async def test_host_guard_rejects_restarts_and_resource_pressure(self):
        baseline = ["container 0 true healthy"]
        metrics = dict(
            temperature_max_mC=50000, pswpout_pages=0, pswpin_pages=0, mem_available_min_bytes=2**30
        )
        with (
            patch("host_guard.state", return_value=baseline),
            patch("host_guard.host_status", return_value={"pi_throttled_flags": 1 << 18}) as host,
        ):
            await host_guard.check(None, baseline, {"host": metrics})
            for key, value in (
                ("temperature_max_mC", 80000),
                ("pswpout_pages", 512),
                ("mem_available_min_bytes", 1024),
            ):
                with self.assertRaises(RuntimeError):
                    await host_guard.check(None, baseline, {"host": metrics | {key: value}})
            with self.assertRaises(RuntimeError):
                await host_guard.check(None, ["container 1 true healthy"], {"host": metrics})
            host.return_value = {"pi_throttled_flags": 4}
            with self.assertRaisesRegex(RuntimeError, "currently throttled"):
                await host_guard.check(None, baseline, {"host": metrics})
