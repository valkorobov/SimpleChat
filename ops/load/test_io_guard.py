"""Replay counter deltas without root, a Docker daemon, or sleeps on the Pi."""

import asyncio
import json
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import io_guard
from io_guard import POLICY, Observer, SafetyStop

DEVICE = "mmcblk0"


def baseline():
    return {
        "at_us": 0,
        "disk": {
            DEVICE: {
                "dev": "179:0",
                "reads": 0,
                "writes": 0,
                "flushes": 0,
                "sectors_read": 0,
                "sectors_written": 0,
                "read_ms": 0,
                "write_ms": 0,
                "io_ms": 0,
                "weighted_ms": 0,
                "in_flight": 0,
            }
        },
        "host": {
            "cpu": {"idle": 0, "iowait": 0},
            "pressure_us": {"io": 0},
            "Dirty": 10,
            "Writeback": 20,
        },
    }


def tick(previous, *, psi=0, flight=0, **increments):
    row = deepcopy(previous)
    row["at_us"] += 1_000_000
    for k, v in increments.items():
        row["disk"][DEVICE][k] += v
    row["disk"][DEVICE]["in_flight"] = flight
    row["host"]["cpu"]["idle"] += 95
    row["host"]["cpu"]["iowait"] += 5
    if "io" in row["host"]["pressure_us"]:
        row["host"]["pressure_us"]["io"] += psi
    return row


class ObservationTests(unittest.TestCase):
    def test_device_deduplication_units_idle_and_tail(self):
        report = {}
        obs = Observer([DEVICE, DEVICE], report)
        row = baseline()
        obs._sample(row)
        for i in range(65):
            row = tick(row, writes=2, sectors_written=2048, write_ms=i * 2, psi=30000)
            obs._sample(row)
        obs._sample(tick(row))
        obs.finish()
        obs.finish()
        self.assertEqual(len(report["tail"]), 60)
        interval = report["tail"][-2]
        self.assertEqual(interval["iowait_pct"], 5)
        self.assertEqual(interval["psi_io_pct"], 3)
        self.assertEqual(interval["disk"][DEVICE]["write_mib_s"], 1)
        self.assertIsNone(report["tail"][-1]["disk"][DEVICE]["write_ms"])
        self.assertEqual(report["total"]["samples"], 66)
        self.assertEqual(report["total"]["disk"][DEVICE]["writes"], 130)
        self.assertEqual(report["total"]["disk"][DEVICE]["p95_write_ms"], 61)
        self.assertEqual(len(report["stages"]), 1)
        json.dumps(report, allow_nan=False)

    def test_stage_boundaries_are_independent_of_sample_clock(self):
        report = {}
        obs = Observer([DEVICE], report)
        obs.stage("metadata")
        start = baseline()
        boundary = tick(start, writes=7, write_ms=70)
        boundary["at_us"] = 300000
        end = tick(boundary, writes=30, write_ms=90)
        end["at_us"] = 1000000
        obs._sample(start)
        with patch.object(obs, "_read", return_value=boundary):
            obs.stage("history")
        obs._sample(end)
        obs.finish()
        meta, history = report["stages"]
        self.assertEqual(meta["duration_s"], 0.3)
        self.assertEqual(history["duration_s"], 0.7)
        self.assertEqual(history["disk"][DEVICE]["writes"], 30)
        self.assertEqual(report["total"]["disk"][DEVICE]["writes"], 37)

    def test_archived_pi_data_preserves_mean_latency(self):
        archive = Path(__file__).with_name("realtime-go-results.json")
        run = json.loads(archive.read_text())["attempts"]["host-stop"]["main102-1A"]
        # The archive has window totals, not individual seconds. Only validate
        # the arithmetic here. Consecutive-sample decisions use synthetic rows.
        mixed = run["windows"]["mixed"]
        start = baseline()
        end = tick(start)
        end["at_us"] = int(mixed["duration_s"] * 1e6)
        end["disk"][DEVICE].update(mixed["io"])
        d = io_guard._interval(start, end)["disk"][DEVICE]
        self.assertAlmostEqual(d["read_ms"], 45.5, places=1)
        self.assertAlmostEqual(d["write_ms"], 343.1, places=1)

    def test_stalled_busy_device_without_psi_and_flush_progress(self):
        report = {}
        obs = Observer([DEVICE], report)
        row = baseline()
        row["host"]["pressure_us"] = {}
        obs._sample(row)
        for flushed in (0, 1, 0):
            row = tick(row, flight=1, flushes=flushed)
            obs._sample(row)
        with self.assertRaisesRegex(SafetyStop, "io_stalled"):
            obs._sample(tick(row, flight=1))
        self.assertEqual(report["psi_missing"], 4)
        self.assertIsNone(report["tail"][-1]["psi_io_pct"])

    def test_reset_gap_and_device_change(self):
        start = tick(baseline(), writes=2)
        for reason in ("io_counter_reset", "io_device_changed", "io_sample_gap"):
            with self.subTest(reason=reason):
                obs = Observer([DEVICE], {})
                obs._sample(start)
                end = tick(start)
                if reason == "io_counter_reset":
                    end["disk"][DEVICE]["writes"] = 1
                elif reason == "io_device_changed":
                    end["disk"][DEVICE]["dev"] = "8:0"
                else:
                    end["at_us"] += 2000000
                with self.assertRaisesRegex(SafetyStop, reason):
                    obs._sample(end)
                obs.finish()

    def test_severe_latency_requires_two_consecutive_samples_per_disk(self):
        obs = Observer([DEVICE], {})
        row = baseline()
        obs._sample(row)
        for delay in (151, 150, 151):
            row = tick(row, reads=1, read_ms=delay)
            obs._sample(row)
        with self.assertRaisesRegex(SafetyStop, "io_latency"):
            obs._sample(tick(row, writes=1, write_ms=151))


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_background_records_last_quiet_span_without_retry(self):
        for spike, stable in ((29, True), (31, False)):
            obs = Observer([DEVICE], {})
            row = baseline()
            obs._sample(row)
            for second in range(1, 61):
                row = tick(row, weighted_ms=1200 if second == spike else 20)
                obs._sample(row)
            await asyncio.wait_for(obs.background(60), 1)
            self.assertEqual(obs.report["quiet_s"], 60 - spike)
            self.assertIs(obs.report["stable"], stable)

    async def test_cancel_records_partial_interval_without_second_policy_sample(self):
        report = {}
        obs = Observer([DEVICE], report)
        start = baseline()
        after = tick(start, writes=1, write_ms=210)
        final = tick(after, writes=2, write_ms=600)
        final["at_us"] = 1_100_000
        with (
            patch.object(io_guard, "_read", side_effect=[start, after, final]),
            patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError()]),
            self.assertRaises(asyncio.CancelledError),
        ):
            await obs.run()
        obs.finish()
        self.assertEqual(report["total"]["duration_s"], 1.1)
        self.assertEqual(report["total"]["disk"][DEVICE]["writes"], 3)
        self.assertEqual(report["total"]["samples"], 1)

    async def test_stop_includes_first_reason_and_triggering_sample(self):
        report = {}
        obs = Observer([DEVICE], report)
        obs.stage("seed")
        start = baseline()
        after = tick(start, writes=1, write_ms=230)
        final = tick(after, writes=1, write_ms=180)
        with (
            patch.object(io_guard, "_read", side_effect=[start, after, final]),
            patch("asyncio.sleep"),
            self.assertRaisesRegex(SafetyStop, "io_latency"),
        ):
            await obs.run()
        obs.finish()
        self.assertEqual(report["stop"]["stage"], "seed")
        self.assertEqual(report["tail"][-1]["disk"][DEVICE]["write_ms"], 180)

    async def test_unavailable_device_stops_before_first_interval(self):
        report = {}
        obs = Observer([DEVICE], report)
        with (
            patch.object(io_guard, "diskstats", return_value={}),
            patch.object(io_guard, "host", return_value={}),
        ):
            with self.assertRaisesRegex(SafetyStop, "io_device_missing"):
                await obs.run()
        obs.finish()
        self.assertEqual(report["stop"]["reason"], "io_device_missing")

    async def test_pause_until_ten_clean_seconds_and_reduce_rate(self):
        report = {}
        obs = Observer([DEVICE], report)
        row = baseline()
        obs._sample(row)
        for i in range(3):
            row = tick(row, writes=1, write_ms=51)
            obs._sample(row)
            self.assertEqual(obs.pause, i == 2)
        task = asyncio.create_task(obs.before_batch())
        await asyncio.sleep(0)
        for _ in range(9):
            row = tick(row)
            obs._sample(row)
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        obs._sample(tick(row))
        self.assertEqual(await asyncio.wait_for(task, 1), 0.5)
        self.assertEqual(await obs.before_batch(), 0.5)
        self.assertEqual(report["pauses"], 1)

    async def test_queue_pressure_and_pause_timeout(self):
        report = {}
        obs = Observer([DEVICE], report)
        row = baseline()
        obs._sample(row)
        row = tick(row, weighted_ms=1000)
        obs._sample(row)
        obs._sample(tick(row, weighted_ms=1300, psi=110000))
        self.assertEqual(report["tail"][-1]["warnings"][DEVICE], "queue_pressure")
        with (
            patch.dict(POLICY, max_pause_s=0),
            self.assertRaisesRegex(SafetyStop, "io_pause_timeout"),
        ):
            await obs.before_batch()
        self.assertEqual(report["rate_factor"], 1)

    async def test_settle_requires_new_samples_and_restores_quiet_period(self):
        obs = Observer([DEVICE], {})
        row = baseline()
        obs._sample(row)
        with patch.object(io_guard, "monotonic_us", return_value=0):
            task = asyncio.create_task(obs.settle(seconds=2))
            await asyncio.sleep(0)
            for delay in (0, 151, 0):
                row = tick(row, writes=1, write_ms=delay)
                obs._sample(row)
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            obs._sample(tick(row))
            await asyncio.wait_for(task, 1)
        with self.assertRaisesRegex(SafetyStop, "io_settle_timeout"):
            await obs.settle(timeout=0)
