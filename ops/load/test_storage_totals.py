"""Window boundaries, counter availability and I/O attribution."""

import json
import unittest
from copy import deepcopy

from storage_totals import totals


def linux(t):
    return {
        "start_us": t * 1_000_000,
        "end_us": t * 1_000_000 + 5_000,
        "host": {
            "cpu": {"user": 10 * t, "system": 15 * t, "idle": 70 * t, "iowait": 5 * t},
            "pressure_us": {"cpu": 10 * t, "io": 11 * t},
            "pswpin": 5 * t,
            "pswpout": 7 * t,
            "Dirty": 50_000 * t,
            "Writeback": 20_000 * t,
            "procs_running": 4,
            "procs_blocked": 1,
            "MemAvailable": 1_000_000_000 - t,
        },
        "disk": {
            "mmcblk0": {
                "dev": "179:0",
                "reads": t,
                "writes": 3 * t,
                "flushes": t,
                "sectors_read": t,
                "sectors_written": 16 * t,
                "read_ms": t,
                "write_ms": 3 * t,
                "flush_ms": t * t,
                "in_flight": 10 - t,
                "io_ms": t,
                "weighted_ms": 2 * t,
            }
        },
    }


def storage():
    samples = []
    for t, phase in enumerate(["probe_start", "offer", None, "responses", "drain"]):
        row = linux(t)
        if phase:
            row["phase"] = phase
        row["pg"] = {
            "insert_lsn": 1000 * t + 1,
            "write_lsn": 1000 * t,
            "flush_lsn": 1000 * t - (50 if t == 2 else 0),
            "segment": t // 2,
            "wal": {"wal_bytes": 1000 * t, "wal_records": 10 * t, "stats_reset": None},
            "checkpointer": {"num_done": t // 2, "sync_time": 50 * t},
            "bgwriter": {"buffers_clean": 3 * t},
            "io": {"wal": {"write_time": 3 * t, "read_time": None, "fsyncs": 2 * t}},
            "database": {"chat_db": {"xact_commit": t, "blk_read_time": 20 * t}},
        }
        row["cgroups"] = {
            "db": {
                "cpu_us": 100 * t,
                "throttled_us": 0,
                "io": {"179:0": {"wbytes": 4096 * t, "rbytes": 256 * t}},
            },
            "redis": {"cpu_us": 20 * t, "throttled_us": 0, "io": {}},
        }
        samples.append(row)
    return {
        "phases": {"offer": 990_000, "responses": 3_000_000, "drain": 4_000_000},
        "settings": {"track_io_timing": "off", "track_wal_io_timing": "on"},
        "samples": samples,
        "cost": {"interval_us": 100_000, "missed": 2, "local_sampling_cpu_us": 987},
    }


class WindowTests(unittest.TestCase):
    def test_deltas_use_intervening_samples_not_only_endpoints(self):
        raw = storage()
        unchanged = deepcopy(raw)
        result = totals(raw)
        self.assertEqual(raw, unchanged)
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["seconds"], 2)
        self.assertEqual(result["boundary_error_us"], [10_000, 0])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["reset"], [])
        pg = result["pg"]
        self.assertEqual(pg["max_flush_gap_bytes"], 50)
        self.assertEqual(pg["max_unflushed_bytes"], 51)
        self.assertEqual(pg["start_bytes"]["insert_lsn"], 1001)
        self.assertEqual(pg["insert_lsn"], 2_000)
        self.assertEqual(pg["wal"]["wal_bytes"], 2_000)
        self.assertEqual(pg["io"]["wal"]["write_time"], 6)
        self.assertNotIn("read_time", pg["io"]["wal"])
        self.assertIsNone(pg["database"]["chat_db"]["blk_read_time"])
        self.assertEqual(pg["bgwriter"]["buffers_clean"], 6)
        self.assertEqual(pg["checkpointer"]["num_done"], 1)
        self.assertEqual(pg["segment_changes"], [{"after_ms": 10, "at_ms": 1015, "segments": 1}])
        self.assertEqual(result["host"]["cpu_pct"], 25)
        self.assertEqual(result["host"]["iowait_pct"], 5)
        self.assertEqual(result["host"]["pswpout"], 14)
        self.assertEqual(result["host"]["pressure_us"]["io"], 22)
        self.assertEqual(result["host"]["available_min_bytes"], 999_999_997)
        self.assertEqual(result["host"]["dirty_bytes"]["max"], 150_000)
        disk = result["disk"]["mmcblk0"]
        self.assertEqual(disk["write_bytes"], 16_384)
        self.assertEqual(disk["weighted_ms"], 4)
        self.assertEqual(disk["in_flight_max"], 9)
        self.assertEqual(disk["unassigned_write_bytes"], 8_192)
        self.assertEqual(disk["peaks"][0]["start_ms"], 1010)
        self.assertEqual(disk["peaks"][0]["flush_ms"], 5)
        self.assertEqual(result["cgroups"]["db"]["cpu_us"], 200)
        self.assertEqual(result["cost"]["whole_probe_missed"], 2)

    def test_ambient_window_without_db_or_cgroups(self):
        raw = {"phases": {"start": 10, "end": 5_005_000}, "samples": [linux(i) for i in range(6)]}
        result = totals(raw, "start", "end")
        self.assertNotIn("pg", result)
        self.assertNotIn("cgroups", result)
        self.assertEqual(result["seconds"], 5)
        self.assertEqual(result["cost"]["observed_hz"], 1)
        self.assertEqual(len(result["disk"]["mmcblk0"]["peaks"]), 3)

    def test_actual_phase_beats_nearer_unlabelled_sample(self):
        raw = storage()
        raw["phases"]["offer"] = 20_000
        self.assertEqual(totals(raw)["seconds"], 2)
        raw["samples"][1].pop("phase")
        self.assertEqual(totals(raw)["seconds"], 3)
        with self.assertRaises(ValueError):
            totals(raw, "responses", "offer")
        raw["phases"]["offer"] = 2_980_000
        with self.assertRaises(ValueError):
            totals(raw)

    def test_control_does_not_infer_peaks(self):
        raw = storage()
        raw["samples"].pop(2)
        raw["cost"]["interval_us"] = None
        result = totals(raw)
        self.assertEqual(result["disk"]["mmcblk0"]["peaks"], [])
        self.assertEqual(result["cost"]["observed_hz"], 0)

    def test_fast_samples_included_for_disk_only(self):
        raw = storage()
        fast = deepcopy(raw["samples"][1])
        fast["start_us"], fast["end_us"] = 1_100_000, 1_110_000
        for key in ("host", "pg", "phase", "cgroups"):
            del fast[key]
        fast["disk"]["mmcblk0"]["in_flight"] = 20
        raw["samples"].insert(2, fast)
        result = totals(raw)
        self.assertEqual(result["cost"]["samples"], 4)
        self.assertEqual(result["cost"]["full_samples"], 3)
        self.assertEqual(result["cost"]["max_sample_us"], 10_000)
        self.assertEqual(result["disk"]["mmcblk0"]["in_flight_max"], 20)

    def test_resets_or_missing_fields_in_middle_are_not_zeroes(self):
        raw = storage()
        row = raw["samples"][2]
        row["host"]["cpu"]["iowait"] = 0
        row["pg"]["wal"]["stats_reset"] = "reset"
        row["pg"]["flush_lsn"] = 0
        del row["host"]["pressure_us"]["io"]
        row["disk"]["mmcblk0"].pop("flush_ms")
        row["cgroups"]["db"]["io"] = None
        result = totals(raw)
        self.assertIn("host.cpu.iowait", result["reset"])
        self.assertIn("pg.wal", result["reset"])
        self.assertIn("disk.mmcblk0.flush_ms", result["missing"])
        self.assertIn("cgroups.db.io", result["missing"])
        self.assertIsNone(result["host"]["iowait_pct"])
        self.assertIsNone(result["host"]["pressure_us"]["io"])
        self.assertIsNone(result["pg"]["wal"])
        self.assertIsNone(result["pg"]["max_flush_gap_bytes"])
        self.assertIsNone(result["disk"]["mmcblk0"]["flush_ms"])
        self.assertIsNone(result["cgroups"]["db"]["write_bytes"])

    def test_new_cgroup_io_charges_do_not_double_count_partitions(self):
        raw = storage()
        raw["samples"][3]["cgroups"]["redis"]["io"] = {
            "179:0": {"rbytes": 0, "wbytes": 10_000},
            "179:2": {"rbytes": 0, "wbytes": 10_000},
        }
        result = totals(raw)
        self.assertEqual(result["cgroups"]["redis"]["write_bytes"], 10_000)
        self.assertIn("cgroups.redis.unmapped_device", result["missing"])
        disk = result["disk"]["mmcblk0"]
        self.assertEqual(disk["unassigned_write_bytes"], 0)
        self.assertEqual(disk["excess_cgroup_write_bytes"], 1808)

    def test_unmatched_cgroup_device_is_unknown_but_empty_io_is_zero(self):
        raw = storage()
        for sample in raw["samples"]:
            io = sample["cgroups"]["db"]["io"]
            io["179:2"] = io.pop("179:0")
        result = totals(raw)
        self.assertIsNone(result["cgroups"]["db"]["write_bytes"])
        self.assertEqual(result["cgroups"]["redis"]["write_bytes"], 0)
        self.assertEqual(result["disk"]["mmcblk0"]["unassigned_write_bytes"], 16_384)
