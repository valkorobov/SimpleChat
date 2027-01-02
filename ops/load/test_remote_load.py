"""Protect the disposable benchmark protocol and the reference host."""

import asyncio
import io
import json
import os
import signal
import unittest
from argparse import ArgumentTypeError
from contextlib import asynccontextmanager, chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import host_guard
import httpx
import inbox
import remote_load
from fixture import Stack


def frame(kind, value):
    return (remote_load.PREFIX + json.dumps([kind, value]) + "\n").encode()


def coordinator():
    return SimpleNamespace(
        stdin=SimpleNamespace(write=lambda line: None, drain=AsyncMock(), close=lambda: None),
        stdout=asyncio.StreamReader(),
        wait=AsyncMock(return_value=0),
        returncode=0,
    )


@asynccontextmanager
async def local_tunnel(*args):
    yield (None, None, None, None), {}


class RemoteTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_active_generator_before_waiting_for_cleanup(self):
        for reason in ("abort", "buffered", "report", "disconnect"):
            started, cancelled, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
            process = coordinator()
            report = {"complete": False, "passed": False, "error": "SafetyStop"}

            async def block(_, started=started, cancelled=cancelled):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

            traffic = SimpleNamespace(command=block, close=AsyncMock(side_effect=closed.set))
            with (
                self.subTest(reason=reason),
                patch("remote_load.tunnel", local_tunnel),
                patch("remote_load.latency", return_value={}),
                patch("realtime_traffic.RealtimeTraffic", return_value=traffic),
            ):
                async with asyncio.timeout(3):
                    process.stdout.feed_data(frame("realtime", {"phase": "mixed"}))
                    task = asyncio.create_task(remote_load.serve(None, process, None))
                    await started.wait()
                    if reason == "disconnect":
                        process.stdout.feed_eof()
                        with self.assertRaisesRegex(RuntimeError, "Coordinator disconnected"):
                            await task
                    else:
                        if reason == "abort":
                            process.stdout.feed_data(frame("abort", None))
                            await closed.wait()
                            self.assertFalse(task.done())
                        if reason == "buffered":
                            process.stdout.feed_data(frame("abort", None))
                        process.stdout.feed_data(frame("report", report))
                        self.assertEqual(await task, report)
                    self.assertTrue(cancelled.is_set())
                    self.assertTrue(closed.is_set())

    async def test_close_timeout_releases_pending_socket_and_listener(self):
        tab, listener = Mock(), asyncio.create_task(asyncio.Event().wait())
        tabs = {tab: listener}

        async def close():
            tabs.clear()
            await asyncio.Event().wait()

        with patch("remote_load.SOCKET_TIMEOUT", 0.01), patch("sys.stderr", io.StringIO()):
            await remote_load.close_traffic(SimpleNamespace(tabs=tabs, close=close))
        tab.ws.transport.abort.assert_called_once()
        with self.assertRaises(asyncio.CancelledError):
            await listener

    async def test_setup_rejects_an_unexpected_generator_command(self):
        process = coordinator()
        process.stdout.feed_data(frame("init", ["fixture"]))
        args = SimpleNamespace(root="test", ssh="fixture", recover=None)
        with (
            patch("remote_load.serve", new_callable=AsyncMock) as serve,
            patch("asyncio.create_subprocess_exec", return_value=process),
            self.assertRaisesRegex(RuntimeError, "initialization"),
        ):
            await remote_load.transfer(args, ["pilot.py", "--setup-only"])
        serve.assert_not_awaited()

    async def test_sigterm_while_waiting_for_generator_reply_sends_one_abort(self):
        read_fd, write_fd = os.pipe()
        handlers = {}
        output = io.StringIO()
        started = asyncio.Event()

        async def run():
            async with remote_load.coordinator_guard():
                started.set()
                await remote_load.request("init", [])

        loop = asyncio.get_running_loop()
        with (
            os.fdopen(write_fd, "wb"),
            os.fdopen(read_fd) as pipe,
            patch("sys.stdin", pipe),
            patch("sys.stdout", output),
            patch.dict(os.environ, {"SSH_CONNECTION": "test"}),
            patch.object(loop, "add_signal_handler", side_effect=handlers.__setitem__),
            patch.object(loop, "remove_signal_handler"),
        ):
            async with asyncio.timeout(2):
                task = asyncio.create_task(run())
                await started.wait()
                handlers[signal.SIGTERM]()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(output.getvalue().encode(), frame("init", []) + frame("abort", None))

    async def test_guard_does_not_consume_or_drop_topology_response_marker(self):
        read_fd, write_fd = os.pipe()
        markers = []
        with (
            os.fdopen(write_fd, "wb") as writer,
            os.fdopen(read_fd) as pipe,
            patch("sys.stdin", pipe),
            patch("sys.stdout", io.StringIO()),
            patch.dict(os.environ, {"SSH_CONNECTION": "test"}),
        ):
            async with remote_load.coordinator_guard():
                writer.write(b'responses\n{"ready":true}\n')
                writer.flush()
                result = await remote_load.request(
                    "topology_writes", [], 2, on_responses=lambda: markers.append(True)
                )
        self.assertEqual(markers, [True])
        self.assertEqual(result, {"ready": True})

    def test_partial_report_is_atomic_and_recovery_cannot_follow_links(self):
        name = ".realtime-" + "0" * 32 + ".json"
        report = {"complete": False, "stage": "cleanup"}
        with TemporaryDirectory() as root, chdir(root):
            remote_load.write_report(name, report)
            self.assertEqual(Path(name).stat().st_mode & 0o777, 0o600)
            with self.assertRaises(TypeError):
                remote_load.write_report(name, {"error": object()})
            self.assertEqual(list(Path().iterdir()), [Path(name)])
            self.assertEqual(remote_load.saved_report(name), report)
            with self.assertRaises(FileExistsError):
                remote_load.write_report(name, {}, exclusive=True)
            for path in ["../" + name, "other.json", "/tmp/" + name, name + "; true"]:
                with self.assertRaises(ArgumentTypeError):
                    remote_load.saved_report(path)
            Path(name).rename("other.json")
            Path(name).symlink_to("other.json")
            with self.assertRaises(OSError):
                remote_load.saved_report(name)

    async def test_diagnostics_and_report_recovery_do_not_start_traffic(self):
        name = ".realtime-" + "0" * 32 + ".json"
        for mode in ("--setup-only", "--preflight-only", "--recover"):
            process = coordinator()
            report = {"complete": True, "passed": True, "windows": {}}
            process.stdout.feed_data(frame("report", report))
            args = ["remote_load.py", "--ssh", "fixture", "--root", "test-dir"]
            if mode == "--recover":
                args += [mode, name]
            else:
                args += ["--realtime-pilot", mode, "--seed-batch-size", "250", "--seed-rate", "500"]
            with (
                self.subTest(mode=mode),
                TemporaryDirectory() as root,
                patch("sys.argv", [*args, "--output", str(Path(root) / "out.json")]),
                patch("sys.stderr", io.StringIO()),
                patch("remote_load.serve", new_callable=AsyncMock) as serve,
                patch("asyncio.create_subprocess_exec", return_value=process) as ssh,
            ):
                self.assertEqual(await remote_load.drive(), 0)
                serve.assert_not_awaited()
                command = ssh.await_args.args[-1]
                result = json.loads((Path(root) / "out.json").read_text())
                if mode == "--recover":
                    self.assertIn("--export-report " + name, command)
                    self.assertNotIn("--remote-generator", command)
                    self.assertTrue(result["recovered"])
                    self.assertFalse(result["complete"] or result["passed"])
                else:
                    self.assertIn(mode + " --seed-batch-size 250 --seed-rate 500", command)
                    self.assertEqual(result, report)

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

    async def test_go_inbox_notifications_and_media_use_base_go_images(self):
        with patch.dict(os.environ, {}, clear=True):
            stack = Stack(None)
        for service, verify, metadata in (
            ("notifications", stack.verify_notifications_image, stack.notifications_metadata),
            ("inbox", stack.verify_inbox_image, stack.inbox_metadata),
            ("media", stack.verify_media_image, stack.media_metadata),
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
