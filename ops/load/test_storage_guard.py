"""Storage benchmark safety tests. No Docker daemon or Pi required."""

import asyncio
import json
import os
import signal
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import host_guard
import storage_guard as guard

NAME = "sc-load-" + "ab" * 8
PGDATA = "/var/lib/postgresql/18/docker"
ROOT = Path("/var/lib/docker")


def fixture():
    return SimpleNamespace(
        name=NAME,
        env={"COMPOSE_PROJECT_NAME": NAME, "DOCKER_HOST": "unix:///docker.sock"},
        command=["docker", "compose", "-p", NAME, "--env-file", os.devnull],
        backend=Path("."),
        docker_root=ROOT,
        compose=AsyncMock(),
        storage_meta={},
        reference_state=["reference 0 true healthy"],
    )


def config():
    return {
        "name": NAME,
        "networks": {"default": {"name": NAME + "_default"}},
        "volumes": {v: {"name": NAME + "_" + v} for _, v in guard.MOUNTS.values()},
        "services": {
            role: {
                "ports": [{"host_ip": "127.0.0.1"}],
                "volumes": [{"type": "volume", "source": volume, "target": path}],
            }
            for role, (path, volume) in guard.MOUNTS.items()
        },
    }


def containers(**db_changes):
    rows = []
    for role, (path, volume) in guard.MOUNTS.items():
        name = NAME + "_" + volume
        mount = {
            "Destination": path,
            "Name": name,
            "Source": str(ROOT / "volumes" / name / "_data"),
            "Type": "volume",
            "RW": True,
        }
        if role == "db":
            mount.update(db_changes)
        rows.append(
            f'{NAME}\t{role}\tsha256:abc\t{{"5432/tcp":[{{"HostIp":"127.0.0.1"}}]}}\t'
            + json.dumps([mount])
        )
    return "\n".join(rows)


class PlacementTests(unittest.TestCase):
    def test_lock_excludes_second_run_and_releases_on_exit(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "lock"
            with guard.lock(path):
                with self.assertRaises(RuntimeError), guard.lock(path):
                    self.fail("Concurrent project admitted")
            with guard.lock(path):
                self.assertTrue(path.is_file())

    def test_rendered_config_is_isolated(self):
        guard.verify_config(NAME, config())
        for address in ("0.0.0.0", "::", None):
            data = config()
            data["services"]["db"]["ports"][0]["host_ip"] = address
            with self.assertRaises(RuntimeError):
                guard.verify_config(NAME, data)
        for override in (
            {"name": "simplechat_pgdata"},
            {"external": True},
            {"driver_opts": {"device": "/srv/db", "o": "bind"}},
        ):
            data = config()
            data["volumes"]["pgdata"].update(override)
            with self.assertRaises(RuntimeError):
                guard.verify_config(NAME, data)

    def test_more_specific_mount_and_parent_device(self):
        mounts = [
            {"target": "/", "maj:min": "179:2"},
            {"target": str(ROOT), "maj:min": "8:1", "fstype": "ext4", "vfs-options": "rw,noatime"},
        ]
        blocks = [
            {"kname": "sda", "maj:min": "8:0", "type": "disk", "tran": "usb"},
            {"kname": "sda1", "maj:min": "8:1", "pkname": "sda", "type": "part"},
        ]
        mount, details = guard.placement(ROOT / "volumes", mounts, blocks)
        self.assertEqual(mount, ROOT)
        self.assertEqual(details["physical"], "sda")
        self.assertEqual(details["transport"], "usb")
        self.assertNotIn(str(ROOT), json.dumps(details))
        with self.assertRaises(RuntimeError):
            guard.placement(ROOT, mounts, blocks[1:])

    def test_disk_reserve_and_device_change(self):
        mount = Path("/")
        st_dev = mount.stat().st_dev
        number = f"{os.major(st_dev)}:{os.minor(st_dev)}"
        fs = SimpleNamespace(
            f_bavail=guard.RESERVE_BYTES, f_frsize=1, f_favail=guard.RESERVE_INODES
        )
        with patch("os.statvfs", return_value=fs):
            guard.space(mount, number)
            with self.assertRaises(RuntimeError):
                guard.space(mount, number, initial=True)
            with self.assertRaises(RuntimeError):
                guard.space(mount, "invalid")
            fs.f_favail -= 1
            with self.assertRaises(RuntimeError):
                guard.space(mount, number)
            fs.f_favail += 1
            fs.f_bavail -= 1
            with self.assertRaises(RuntimeError):
                guard.space(mount, number)

    def test_device_errors_distinguish_zero_from_missing(self):
        info = {"device": "mmcblk0p2", "physical": "mmcblk0", "filesystem": "ext4"}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "fs/ext4/mmcblk0p2/errors_count"
            path.parent.mkdir(parents=True)
            for content, expected in (("", None), ("0\n", 0), ("17\n", 17)):
                path.write_text(content)
                counters = guard.io_errors({"179:2": info}, root)
                self.assertEqual(counters["179:2"], {"ext4": expected, "disk": None})

    def test_actual_ports_mounts_and_ownership(self):
        stack = fixture()
        lines = containers()
        data = guard.container_info(stack, lines)
        self.assertEqual(set(data["mounts"]), {"db", "kafka", "redis"})
        self.assertNotIn(str(ROOT), json.dumps(data))
        for bad in (
            lines.replace("127.0.0.1", "0.0.0.0"),
            lines.replace(NAME, "simplechat"),
            lines.splitlines()[0],
            containers(Type="bind"),
            containers(Name="simplechat_pgdata"),
            containers(Source="/var/lib/postgresql"),
            containers(Destination=PGDATA),
        ):
            with self.assertRaises(RuntimeError):
                guard.container_info(stack, bad)


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_wal_path_must_match_test_volume(self):
        stack = fixture()
        db = AsyncMock()
        with patch.object(guard, "inspect", return_value=containers()):
            db.fetchval.side_effect = [PGDATA, "18.0"]
            stack.compose.side_effect = ["id", PGDATA + "\n" + PGDATA + "/pg_wal"]
            await guard.verify_containers(stack, db)
            self.assertEqual(stack.storage_meta["postgres_version"], "18.0")
            for path, wal in ((PGDATA, "/other"), ("/tmp", "/tmp/pg_wal")):
                db.fetchval.side_effect = [path]
                stack.compose.side_effect = ["id", path + "\n" + wal]
                with self.assertRaises(RuntimeError):
                    await guard.verify_containers(stack, db)

    async def test_reject_remote_host_or_concurrent_project_before_compose(self):
        stack = fixture()
        with patch.object(guard, "inspect", return_value="existing volume") as inspect:
            stack.env["DOCKER_HOST"] = "ssh://example"
            with self.assertRaises(RuntimeError):
                await guard.preflight(stack, False)
            inspect.assert_not_called()
            stack.env["DOCKER_HOST"] = "unix:///docker.sock"
            with self.assertRaises(RuntimeError):
                await guard.preflight(stack, True)
            stack.compose.assert_not_called()

    async def test_cleanup_rejects_wrong_project_or_labels(self):
        stack = fixture()
        with patch.object(guard, "inspect", side_effect=["", "volume", "simplechat"]):
            with self.assertRaisesRegex(RuntimeError, "labels"):
                await guard.cleanup(stack)
            stack.command[3] = "simplechat"
            with self.assertRaisesRegex(RuntimeError, "project"):
                await guard.cleanup(stack)
            stack.compose.assert_not_called()

    async def test_cancellation_cannot_interrupt_cleanup(self):
        stack = fixture()
        started, finish = asyncio.Event(), asyncio.Event()

        async def compose(*args):
            if args[0] == "config":
                return json.dumps(config())
            self.assertEqual(args, ("down", "--volumes", "--rmi", "local"))
            started.set()
            await finish.wait()

        async def run():
            async with guard.project(stack, False):
                self.assertIsNone(stack.reference_state)

        stack.compose.side_effect = compose
        with (
            patch.object(guard, "inspect", return_value=""),
            patch.object(guard, "lock", nullcontext),
        ):
            task = asyncio.create_task(run())
            await asyncio.wait_for(started.wait(), 2)
            for _ in range(3):
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(stack.storage_meta["cleaned"])

    async def test_guard_runs_before_build_and_after_down(self):
        stack = fixture()
        stack.compose.return_value = json.dumps(config())
        host = {"MemAvailable": 1024**3, "temperature_mC": 62000}
        with (
            patch.object(guard, "lock", nullcontext),
            patch.object(guard.platform, "system", return_value="Linux"),
            patch.object(
                guard, "devices", return_value=[(Path("/"), {"major_minor": "179:2"})] * 2
            ),
            patch.object(guard, "space", return_value={}),
            patch.object(guard, "io_errors", return_value={}),
            patch.object(guard, "inspect", side_effect=["", "", "", str(ROOT)] + [""] * 6),
            patch.object(host_guard, "host_memory", return_value=host),
            patch.object(host_guard, "host_status", return_value=host),
            patch.object(host_guard, "swap_pages", return_value={"pswpin": 1, "pswpout": 0}),
            patch.object(host_guard, "state", return_value=stack.reference_state) as state,
        ):
            async with guard.project(stack, True):
                self.assertEqual(state.await_count, 2)
                self.assertFalse(stack.storage_meta["cleaned"])
            self.assertGreater(state.await_count, 2)
            self.assertTrue(stack.storage_meta["cleaned"])
            self.assertTrue(stack.storage_meta["reference_unchanged"])

    async def test_cancelled_build_terminates_cli_plugin_before_return(self):
        proc = SimpleNamespace(
            pid=123,
            returncode=None,
            communicate=AsyncMock(side_effect=[asyncio.CancelledError, (b"", b"")]),
            wait=AsyncMock(),
        )
        with (
            patch.object(asyncio, "create_subprocess_exec", return_value=proc),
            patch.object(os, "killpg") as kill,
            self.assertRaises(asyncio.CancelledError),
        ):
            await guard.run_compose(fixture(), ["up"])
        kill.assert_called_once_with(123, signal.SIGTERM)
        proc.wait.assert_awaited_once()
