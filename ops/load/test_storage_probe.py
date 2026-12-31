"""Small deterministic tests and an opt-in disposable PostgreSQL 18 lock test."""

import asyncio
import json
import os
import secrets
import subprocess
import tempfile
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import asyncpg
import storage_probe as probe
import topology


class LinuxCounters(unittest.TestCase):
    def test_device_counters_omit_partitions_and_preserve_missing_flushes(self):
        with tempfile.TemporaryDirectory() as root:
            counters = Path(root) / "diskstats"
            self.assertEqual(probe.diskstats(counters), {})
            counters.write_text(
                "179 0 mmcblk0 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17\n"
                "179 2 mmcblk0p2 1 2 3 4 5 6 7 8 9 10 11\n"
                "8 0 sda 1 2 3 4 5 6 7 8 9 10 11\n"
                "8 1 sda1 1 2 3 4 5 6 7 8 9 10 11\n"
            )
            data = probe.diskstats(counters)
            self.assertEqual(set(data), {"mmcblk0", "sda"})
            self.assertEqual(data["mmcblk0"]["dev"], "179:0")
            self.assertEqual(data["mmcblk0"]["sectors_written"], 7)
            self.assertEqual(data["mmcblk0"]["in_flight"], 9)
            self.assertEqual(data["mmcblk0"]["flush_ms"], 17)
            self.assertNotIn("flush_ms", data["sda"])

    def test_host_and_cgroups_belong_to_fixture(self):
        with tempfile.TemporaryDirectory() as root:
            proc = Path(root)
            (proc / "meminfo").write_text(
                "MemAvailable: 10000 kB\nDirty: 80 kB\nWriteback: 20 kB\n"
            )
            (proc / "stat").write_text("cpu 1 2 3 4 5 6 7 8 9\nprocs_running 3\nprocs_blocked 2\n")
            (proc / "vmstat").write_text("pswpin 2\npswpout 4\n")
            reading = probe.host(proc)
            self.assertEqual(reading["Dirty"], 80 * 1024)
            self.assertEqual(reading["procs_running"], 3)
            self.assertEqual(reading["cpu"]["iowait"], 5)
            self.assertEqual(reading["pswpout"], 4)
            (proc / "12").mkdir()
            (proc / "12/cgroup").write_text("0::/system.slice/docker-abc.scope\n")
            self.assertIsNone(probe.cgroup_path(12, "xyz", proc, proc))
            path = probe.cgroup_path(12, "abc", proc, proc)
            self.assertIsNone(probe.cgroup(path)["io"])
            path.mkdir(parents=True)
            (path / "cpu.stat").write_text("usage_usec 33\n")
            (path / "io.stat").write_text("179:2 rbytes=4 wbytes=8 wios=3\n8:1 rbytes=1 wbytes=9\n")
            sample = probe.cgroup(path)
            self.assertEqual(sample["cpu_us"], 33)
            self.assertEqual(sample["io"]["179:2"]["wios"], 3)
            self.assertEqual(sample["io"]["8:1"]["wbytes"], 9)
            (proc / "12/cgroup").write_text("0::/../docker-abc.scope\n")
            self.assertIsNone(probe.cgroup_path(12, "abc", proc, proc))

    def test_logs_keep_only_checkpoint_events_inside_the_probe(self):
        offset = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp()) * 1_000_000
        raw = (
            b"2026-12-01T00:00:00.900000000Z [1] LOG:  checkpoint starting: time\n"
            b"2026-12-01T00:00:01.000000000Z [2] DETAIL:  private secret\n"
            b"2026-12-01T00:00:02.123456000Z [3] LOG:  checkpoint complete: wrote 17 buffers\n"
        )
        self.assertEqual(
            probe.checkpoint_events(raw, offset, 1_000_000, 3_000_000),
            [{"event": "complete", "at_us": 2_123_456}],
        )

    def test_reset_and_missing_stats(self):
        data = {
            "insert_lsn": 123,
            "write_lsn": 122,
            "flush_lsn": 111,
            "wal": {"stats_reset": None},
            "bgwriter": {"stats_reset": None},
            "checkpointer": {"stats_reset": None},
            "database": {"chat_db": {"stats_reset": None}},
            "io": {"wal": {"stats_reset": None}},
        }
        probe.check_reset(data, data)
        for key in ("insert_lsn", "write_lsn", "flush_lsn", "wal", "database", "io"):
            after = deepcopy(data)
            if key.endswith("_lsn"):
                after[key] -= 1
            elif key == "wal":
                after[key]["stats_reset"] = "reset"
            elif key == "database":
                after[key].clear()
            else:
                after[key]["wal"]["stats_reset"] = "reset"
            with self.assertRaises(RuntimeError):
                probe.check_reset(data, after)


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_instances_share_one_host_and_disk_sample(self):
        project = "sc-load-" + "0" * 16
        owners = topology.instances("chat-notifications")
        ports = {service: 51000 + i for i, service in enumerate(owners)}
        clients = {port: AsyncMock(name=service) for service, port in ports.items()}
        owner_sets = {clients[ports[name]]: services for name, services in owners.items()}
        stack = SimpleNamespace(
            name=project,
            storage_topology="chat-notifications",
            pg_owners=owners,
            env={"COMPOSE_PROJECT_NAME": project, "LOAD_DB_PASSWORD": "fake"},
            port=AsyncMock(side_effect=lambda service, _port: ports[service]),
        )
        barrier = asyncio.Barrier(len(owners))

        async def sample(conn, _size):
            await barrier.wait()
            return {"database": {owner + "_db": {} for owner in owner_sets[conn]}}

        result = {}
        with (
            patch.object(
                probe, "containers", AsyncMock(return_value=(dict.fromkeys(owners, "cid"), {}))
            ),
            patch.object(
                asyncpg, "connect", AsyncMock(side_effect=lambda **kw: clients[kw["port"]])
            ),
            patch.object(probe, "settings", AsyncMock(return_value={"segment_bytes": 100})),
            patch.object(probe, "counters", sample),
            patch.object(probe, "check_reset") as reset,
            patch.object(probe, "host", return_value={}) as host,
            patch.object(probe, "diskstats", return_value={}) as disk,
        ):
            async with asyncio.timeout(3), probe.Probe(stack, result, False):
                pass
        storage = result["storage"]
        self.assertEqual(len(storage["samples"]), 3)
        self.assertEqual(storage["chat_instance"], "db-chat")
        self.assertEqual(storage["instances"]["db-chat"]["owners"], ["chat"])
        self.assertEqual(disk.call_count, 3)
        self.assertEqual(host.call_count, 3)
        self.assertEqual(reset.call_count, 6)
        for before, after in [call.args for call in reset.call_args_list]:
            self.assertEqual(before["database"], after["database"])
        for client in clients.values():
            client.close.assert_awaited_once()

    async def test_connect_failure_closes_other_instances(self):
        project = "sc-load-" + "f" * 16
        stack = SimpleNamespace(
            name=project,
            storage_topology="chat",
            pg_owners=topology.instances("chat"),
            env={"COMPOSE_PROJECT_NAME": project, "LOAD_DB_PASSWORD": "fake"},
            port=AsyncMock(return_value=54321),
        )
        conn = AsyncMock()
        with (
            patch.object(probe, "containers", AsyncMock(return_value=({}, {}))),
            patch.object(asyncpg, "connect", AsyncMock(side_effect=[conn, ConnectionError()])),
            patch.object(probe, "settings", AsyncMock(return_value={})),
            self.assertRaises(ConnectionError),
        ):
            async with probe.Probe(stack, {}, False):
                self.fail("Incomplete PostgreSQL sample")
        conn.close.assert_awaited_once()

    async def test_cancelled_window_skips_extra_queries_and_logs(self):
        result = {}
        sample = probe.Probe(None, result, True)
        db = sample.databases["db"] = AsyncMock()
        sample.task = asyncio.create_task(asyncio.sleep(60))
        with patch.object(sample, "snapshot", AsyncMock()) as snapshot:
            cancelled = asyncio.CancelledError()
            suppressed = await sample.__aexit__(type(cancelled), cancelled, None)
            self.assertFalse(suppressed)
            snapshot.assert_not_awaited()
        db.close.assert_awaited_once()
        self.assertTrue(sample.task.cancelled())
        self.assertNotIn("storage", result)

    async def test_invalid_project_rejected_before_connection(self):
        with self.assertRaises(RuntimeError):
            async with probe.Probe(SimpleNamespace(name="simplechat"), {}, True):
                self.fail("Joined a non-fixture project")
        with self.assertRaises(ValueError):
            probe.Probe(None, {}, True, interval_ms=0)

    async def test_control_no_steady_polling(self):
        stack = SimpleNamespace(
            name="sc-load-abcd1234abcd1234",
            env={"COMPOSE_PROJECT_NAME": "sc-load-abcd1234abcd1234", "LOAD_DB_PASSWORD": "fake"},
            port=AsyncMock(return_value=54321),
        )
        db = AsyncMock()
        result = {}
        with (
            patch.object(probe, "containers", AsyncMock(return_value=({"db": "cid"}, {}))),
            patch.object(asyncpg, "connect", AsyncMock(return_value=db)),
            patch.object(probe, "settings", AsyncMock(return_value={"segment_bytes": 100})),
            patch.object(probe, "counters", AsyncMock(return_value={})),
            patch.object(probe, "check_reset"),
        ):
            async with probe.Probe(stack, result, False) as window:
                window.mark("offered")
                await window.snapshot("done")
                self.assertIsNone(window.task)
        db.fetch.assert_not_awaited()
        db.close.assert_awaited_once()
        data = result["storage"]
        self.assertEqual(
            [s["phase"] for s in data["samples"]],
            ["probe_start", "done", "post_drain", "probe_end"],
        )
        self.assertNotIn("activity", data["samples"][0])
        self.assertNotIn("fake", json.dumps(data))

    @unittest.skipUnless(os.getenv("SIMPLECHAT_TEST_STORAGE_POSTGRES") == "1", "opt-in Docker test")
    async def test_postgres_18_real_blocker(self):
        project = "sc-load-" + secrets.token_hex(8)
        password = secrets.token_hex(32)
        env = os.environ | {
            "COMPOSE_PROJECT_NAME": project,
            "POSTGRES_PASSWORD": password,
            "LOAD_DB_PASSWORD": password,
        }

        async def docker(*args):
            result = await asyncio.to_thread(
                subprocess.run,
                ["docker", *args],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=60,
                check=True,
                text=True,
            )
            return result.stdout.strip()

        cid = await docker(
            "run",
            "--rm",
            "-d",
            "--pull=never",
            "--label",
            f"com.docker.compose.project={project}",
            "--label",
            "com.docker.compose.service=db",
            "--tmpfs",
            "/var/lib/postgresql",
            "-p",
            "127.0.0.1::5432",
            "-e",
            "POSTGRES_USER=simplechat",
            "-e",
            "POSTGRES_PASSWORD",
            "postgres:18-alpine",
            "-c",
            "track_io_timing=on",
            "-c",
            "track_wal_io_timing=on",
            "-c",
            "log_checkpoints=on",
        )
        self.addAsyncCleanup(docker, "stop", "-t", "1", cid)
        port = int((await docker("port", cid, "5432/tcp")).split(":")[-1])
        stack = SimpleNamespace(
            name=project,
            env=env,
            port=AsyncMock(return_value=port),
            compose=AsyncMock(return_value=cid),
        )

        async def connect():
            conn = await asyncpg.connect(
                host="127.0.0.1",
                port=port,
                user="simplechat",
                database="postgres",
                password=password,
                command_timeout=5,
            )
            self.addAsyncCleanup(conn.close)
            return conn

        async with asyncio.timeout(30):
            while True:
                try:
                    first = await connect()
                    break
                except (OSError, asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError):
                    await asyncio.sleep(0.25)
        await first.execute("CREATE DATABASE chat_db")
        second = await connect()
        await first.execute("CREATE TABLE probe_private(id int)")
        result = {}
        async with probe.Probe(stack, result, True) as sample:
            async with first.transaction():
                await first.execute("LOCK TABLE probe_private IN ACCESS EXCLUSIVE MODE")
                pending = asyncio.create_task(
                    second.execute("INSERT INTO probe_private VALUES (42)")
                )
                await asyncio.sleep(0.25)
                row = await sample.snapshot("blocked")
            await pending
            await first.execute("CHECKPOINT")
        backend = next(a for a in row["activity"] if a["pid"] == second.get_server_pid())
        self.assertEqual(backend["blockers"], [first.get_server_pid()])
        self.assertIn("relation", backend["locks"])
        self.assertEqual(backend["wait"], "Lock.relation")
        data = result["storage"]
        self.assertEqual(data["settings"]["track_wal_io_timing"], "on")
        self.assertEqual(data["settings"]["track_io_timing"], "on")
        self.assertIn("wal", row["pg"]["io"])
        self.assertIn("wal_init", row["pg"]["io"])
        self.assertIn("chat_db", row["pg"]["database"])
        self.assertIn("num_done", row["pg"]["checkpointer"])
        self.assertEqual(
            [event["event"] for event in data["checkpoint_events"]], ["starting", "complete"]
        )
        self.assertGreater(len(data["samples"]), 4)
        raw = json.dumps(data)
        self.assertNotIn("probe_private", raw)
        self.assertNotIn(password, raw)
