"""Exercise the actual CPU and memory probes against synthetic procfs files."""

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import read_metrics as metrics
from read_metrics import READER


class CPUCostTests(unittest.TestCase):
    def test_postgres_totals_use_simultaneous_readings_and_both_cpu_boundaries(self):
        samples = [
            {"db": 2048, "chat": 1024, "db-chat": 1024},
            {"db": 1024, "chat": 512, "db-chat": 4096},
            {"db": 3072, "chat": 2048, "db-chat": 0},
        ]
        instances = {"db": {}, "db-chat": {}}
        pss = metrics.stack_pss(samples, instances)
        self.assertEqual(pss["stack"]["peak_mib"], 5.5)
        self.assertEqual(pss["postgres"]["peak_mib"], 5)
        self.assertEqual(pss["postgres"]["start_mib"], 3)
        self.assertEqual(pss["postgres"]["end_mib"], 3)
        window = {
            "memory": {"stack_pss": pss},
            "postgres_limits": instances,
            "cpu": {"seconds": {"db": 1, "db-chat": 2, "chat": 4}, "stack_seconds": 7},
        }
        idle = metrics.postgres_usage(window)
        self.assertNotIn("cpu_per_1000", idle)
        window["until_drained"] = {
            "cpu": {"seconds": {"db": 2, "db-chat": 3, "chat": 5}, "stack_seconds": 10}
        }
        window["send_audit"] = {"confirmed": 250}
        usage = metrics.postgres_usage(window)
        self.assertEqual(usage["cpu_per_1000"]["postgres"], 12)
        self.assertEqual(usage["cpu_drained_per_1000"]["postgres"], 20)
        self.assertEqual(usage["cpu_drained_per_1000"]["stack"], 40)
        del window["until_drained"]["cpu"]["seconds"]["db"]
        with self.assertRaises(ValueError):
            metrics.postgres_usage(window)
        del samples[1]["db"]
        self.assertIsNone(metrics.stack_pss(samples, instances)["postgres"]["peak_mib"])

    def test_stack_pss_uses_matched_samples_only(self):
        samples = [{"db": 2048, "chat": 1024}, {"db": 512, "chat": 3072}]
        data = metrics.stack_pss(samples)
        self.assertEqual(data["stack"]["peak_mib"], 3.5)
        self.assertEqual(data["services"]["db"]["peak_mib"], 2)
        samples.append({"db": None, "chat": 4096})
        data = metrics.stack_pss(samples)
        self.assertIsNone(data["stack"]["peak_mib"])
        self.assertIsNone(data["stack"]["end_mib"])
        self.assertEqual(data["stack"]["missing"], 1)
        self.assertEqual(data["services"]["chat"]["peak_mib"], 4)

    def test_chat_cost_uses_the_drain_tail_and_all_processes(self):
        row = {
            "cpu": {"seconds": {"chat": 1.0, "chat-read": 0.5, "inbox": 0.3}},
            "memory": {
                "chat": {"pss_start_mib": 100.5, "pss_end_mib": 120.0},
                "chat-read": {"pss_start_mib": 70.0, "pss_end_mib": None},
            },
            "until_drained": {"cpu": {"seconds": {"chat": 2, "chat-read": 1}, "stack_seconds": 4}},
            "send_audit": {"confirmed": 100, "written_unconfirmed": 10},
        }
        total = metrics.chat_usage(row)
        self.assertEqual(total["cpu_seconds"], 1.5)
        self.assertEqual(total["pss_start_mib"], 170.5)
        self.assertIsNone(total["pss_end_mib"])
        self.assertEqual(total["cpu_seconds_per_1000_confirmed"], {"chat_total": 30, "stack": 40})
        del row["cpu"]["seconds"]["chat-read"]
        self.assertEqual(metrics.chat_usage(row)["pss_end_mib"], 120.0)
        row["cpu"]["seconds"]["chat-write"] = 0.3
        row["until_drained"]["cpu"]["seconds"]["chat-write"] = 0.7
        row["memory"]["chat-write"] = {"pss_start_mib": 8.5, "pss_end_mib": 12.5}
        total = metrics.chat_usage(row)
        self.assertEqual(total["pss_end_mib"], 132.5)
        self.assertEqual(total["cpu_seconds_per_1000_confirmed"], {"chat_total": 27, "stack": 40})

    def test_seconds_and_normalization(self):
        before = {READER: 10, "db": 5}
        after = {READER: 125_010, "db": 250_005}
        report = metrics.cpu_metrics(before, after, 256)
        self.assertEqual(report["seconds"], {READER: 0.125, "db": 0.25})
        self.assertEqual(report["stack_seconds"], 0.375)
        self.assertEqual(report["seconds_per_gib"], {READER: 0.5, "stack": 1.5})
        self.assertEqual(
            metrics.cpu_metrics(before, after, 0)["seconds_per_gib"],
            {READER: None, "stack": None},
        )

    def test_never_report_partial_or_reset_counters(self):
        before = {READER: 10, "db": 5}
        for after in ({READER: 50}, {READER: 50, "db": 0}):
            with self.assertRaises(RuntimeError):
                metrics.cpu_metrics(before, after, 10)


class ObserverTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_diagnostics_watch_postgres_workers_but_not_observers(self):
        stack = SimpleNamespace(
            compose=AsyncMock(return_value="db abc"),
            session_diagnostics=True,
        )
        with tempfile.TemporaryDirectory() as root:
            proc = Path(root) / "proc"
            for pid, parent, kib in [(1, 0, 2048), (2, 1, 1024), (3, 0, 9999)]:
                path = proc / str(pid)
                path.mkdir(parents=True)
                (path / "status").write_text(
                    f"PPid: {parent}\nUid: 70 70 70 70\nGid: 71 71 71 71\n"
                )
                (path / "smaps_rollup").write_text(f"Pss: {kib} kB\n")
            (proc / "self").mkdir()
            (proc / "self" / "cgroup").write_text("0::/\n")
            (proc / "cpu.stat").write_text("usage_usec 10\n")

            async def local_probe(_, *args, **kwargs):
                if "-i" in args:
                    self.assertEqual(args[2:5], ("--user", "70:71", "abc"))
                code = args[-1].replace("/proc/", "proc/").replace("/sys/fs/cgroup/", "proc/")
                return await asyncio.create_subprocess_exec(
                    "sh", "-ec", code, cwd=root, stdout=asyncio.subprocess.PIPE, **kwargs
                )

            with patch("read_metrics.docker", local_probe):
                async with metrics.observers(stack, memory_roles=()) as sample:
                    await sample()
                    (proc / "2" / "smaps_rollup").write_text("Pss: 4096 kB\n")
                    self.assertEqual(await sample(cpu_only=True), ({"db": 10}, {}))
                    (proc / "2" / "smaps_rollup").write_text("Pss: 2048 kB\n")
                    _, result = await sample()
                    total = result["stack_pss"]["stack"]
                    self.assertEqual(total["start_mib"], 3)
                    self.assertEqual(total["peak_mib"], 6)
                    self.assertEqual(total["end_mib"], 4)
                    self.assertEqual(await sample(cpu_only=True), ({"db": 10}, {}))
                    await sample()
                    (proc / "2" / "smaps_rollup").unlink()
                    _, result = await sample()
                    self.assertEqual(result["stack_pss"]["stack"]["samples"], 2)
                    self.assertIsNone(result["stack_pss"]["stack"]["end_mib"])
                stack.storage_topology = "shared"
                stack.pg_owners = {"db": ("chat",)}
                for detailed, pilot, expected in (
                    (False, None, 4),
                    (True, None, 6),
                    (False, "profile", 6),
                ):
                    stack.storage_diagnostics = detailed
                    stack.profile_owner = pilot
                    async with metrics.observers(stack, memory_roles=("db",)) as sample:
                        (proc / "2" / "smaps_rollup").write_text("Pss: 1024 kB\n")
                        await sample()
                        (proc / "2" / "smaps_rollup").write_text("Pss: 4096 kB\n")
                        await sample(cpu_only=True)
                        (proc / "2" / "smaps_rollup").write_text("Pss: 2048 kB\n")
                        _, result = await sample()
                        self.assertEqual(result["stack_pss"]["periodic"], detailed or bool(pilot))
                        self.assertEqual(result["stack_pss"]["postgres"]["peak_mib"], expected)
                        self.assertEqual(result["db"]["pss_end_mib"], 4)

    async def test_reader_must_match_project_image(self):
        stack = SimpleNamespace(
            compose=AsyncMock(return_value="container"), name="test", delivery_source="digest"
        )
        for actual in ("image python", "wrong go", "image"):
            with (
                patch("read_metrics.inspect", side_effect=[actual, "image linux/arm64"]),
                self.assertRaisesRegex(RuntimeError, "Unexpected File Delivery"),
            ):
                await metrics.reader_metadata(stack)
        with patch("read_metrics.inspect", side_effect=["image go", "image linux/arm64"]) as run:
            metadata = await metrics.reader_metadata(stack)
            self.assertEqual(run.await_args.args[-1], "test-file-delivery-go:local")
            self.assertEqual(metadata["image_id"], "image")
            self.assertEqual(metadata["implementation"], "go")
            self.assertEqual(metadata["platform"], "linux/arm64")

    async def test_read_twice_and_handle_missing_pss(self):
        stack = SimpleNamespace(
            compose=AsyncMock(return_value="chat abc\nfile-delivery def\ndb ghi"),
            name="test",
        )
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            (directory / "group").write_text("0::/\n")
            cpu = directory / "cpu.stat"
            status = directory / "status"
            pss = directory / "smaps_rollup"
            cpu.write_text("usage_usec 56\nuser_usec 5\n")
            status.write_text("VmRSS: 5120 kB\n")
            pss.write_text("Pss_Anon: 128 kB\nPss: 4096 kB\n")

            async def local_probe(_, *args, **kwargs):
                if args[0] == "exec":
                    self.assertEqual(args[3], "sh")
                    code = args[-1].replace("/proc/self/cgroup", "group")
                    command = ["sh", "-ec", code.replace("/sys/fs/cgroup/", "")]
                else:
                    self.assertIn("--network=none", args)
                    self.assertIn("--read-only", args)
                    self.assertIn("--cap-drop=ALL", args)
                    command = [
                        sys.executable,
                        "-u",
                        "-c",
                        args[-1].replace("/proc/1", "."),
                    ]
                return await asyncio.create_subprocess_exec(
                    *command, cwd=root, stdout=asyncio.subprocess.PIPE, **kwargs
                )

            with patch("read_metrics.docker", local_probe):
                async with metrics.observers(stack) as sample:
                    first, _ = await sample()
                    cpu.write_text("usage_usec 120\nuser_usec 20\n")
                    status.write_text("VmRSS: 8192 kB\n")
                    pss.write_text("Pss: 7168 kB\n")
                    counters, no_memory = await sample(cpu_only=True)
                    self.assertEqual(counters["chat"], 120)
                    self.assertEqual(no_memory, {})
                    last, memory = await sample()
                    for role in ("chat", READER):
                        self.assertEqual(memory[role]["start_mib"], 5)
                        self.assertEqual(memory[role]["peak_mib"], 8)
                        self.assertEqual(memory[role]["pss_start_mib"], 4)
                        self.assertEqual(memory[role]["pss_end_mib"], 7)
                        self.assertEqual(memory[role]["pss_peak_mib"], 7)
                        self.assertGreaterEqual(memory[role]["samples"], 2)
                    self.assertEqual(first, dict.fromkeys(("chat", READER, "db"), 56))
                    self.assertEqual(last, dict.fromkeys(first, 120))
                    pss.write_text("")
                    await sample()
                    _, memory = await sample()
                    self.assertIsNone(memory[READER]["pss_start_mib"])
                    self.assertIsNone(memory[READER]["pss_end_mib"])
                    # Uvicorn supervisor, two workers and a resource tracker.
                    (directory / "task/1").mkdir(parents=True)
                    (directory / "task/1/children").write_text("2 3 4 ")
                    pss.write_text("Pss: 1024 kB\n")
                    for pid in ("2", "3", "4"):
                        child = directory / pid
                        child.mkdir()
                        (child / "status").write_text("VmRSS: 5120 kB\n")
                        (child / "smaps_rollup").write_text("Pss: 4096 kB\n")
                    await sample()
                    _, memory = await sample()
                    self.assertEqual(memory["chat"]["pss_end_mib"], 13)
                    self.assertEqual(memory["chat"]["peak_mib"], 23)
                stack.compose.return_value = "realtime r\ncalls c\ndb d\ncollector e"
                async with metrics.observers(
                    stack, memory_roles=("realtime", "calls"), exclude=("collector",)
                ) as sample:
                    await sample()
                    counters, memory = await sample()
                    self.assertEqual(set(counters), {"realtime", "calls", "db"})
                    self.assertEqual(set(memory), {"realtime", "calls"})
                stack.compose.return_value = "realtime r\ndb d"
                with self.assertRaisesRegex(RuntimeError, "Expected one running container"):
                    async with metrics.observers(stack, memory_roles=("realtime", "calls")):
                        self.fail("Missing Calls must invalidate the measurement")


class HostWindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_minimum_and_changed_swap_counters(self):
        with (
            patch(
                "read_metrics.swap_pages",
                side_effect=[{"pswpin": 30, "pswpout": 45}, {"pswpin": 4, "pswpout": 52}],
            ),
            patch(
                "read_metrics.host_memory",
                side_effect=[
                    {"MemAvailable": 128, "temperature_mC": 37120},
                    {"MemAvailable": 64, "temperature_mC": 36000},
                ],
            ),
        ):
            async with metrics.host_window() as result:
                await asyncio.sleep(0)
        self.assertEqual(result["mem_available_min_bytes"], 64)
        self.assertEqual(result["temperature_max_mC"], 37120)
        self.assertIsNone(result["pswpin_pages"])
        self.assertEqual(result["pswpout_pages"], 7)

    async def test_no_linux_host_metrics(self):
        with (
            patch("read_metrics.swap_pages", return_value={}),
            patch("read_metrics.host_memory", return_value={}),
        ):
            async with metrics.host_window() as result:
                pass
        self.assertTrue(all(v is None for v in result.values()))
