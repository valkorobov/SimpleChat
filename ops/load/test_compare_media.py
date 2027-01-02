"""Rejection of incomparable runs and the direction of paired deltas."""

import json
import unittest
from copy import deepcopy
from pathlib import Path

import compare_media as compare


def arm(i):
    impl = compare.ORDER[i]
    go = impl == "go"
    windows = {}
    for name, count in compare.OBJECTS.items():
        seconds = 90 if name == "idle" else 60
        metrics = {
            "seconds": seconds,
            "empty_queue_checks": 45,
            "memory": {
                "pss_mib": 25 if go else 105,
                "peak_rss_mib": 200,
                "samples": 90,
                "pss_samples": 90,
            },
            "cpu_s": {"media": 0.1 if go else 0.2, "chat": 1},
            "cpu_60_s": {"media": 0.1, "chat": 1},
            "scan_ms": {"n": count if name in compare.SCANNED else 0},
            "job_ms": {"n": count},
            "retries": 0,
        }
        windows[name] = {
            "objects": count,
            "bytes": 300 * compare.MIB,
            "metrics": metrics,
            "seconds": seconds,
            "scheduled_seconds": seconds,
            "text_ms": {
                k: {"n": n, "p95": 7} for k, n in (("send", 300), ("delivery", 300), ("list", 60))
            },
            "ready_ms": {"n": count, "p95": 130},
            "attach_download_ms": {"n": count},
        }
    return {
        "impl": impl,
        "image": impl,
        "quick": False,
        "complete": True,
        "started": i,
        "project": {"images": {"media": impl, "chat": "same"}, "cleaned": True},
        "verified": {
            "jobs": 280,
            "dlq": 0,
            "cancelled": 20,
            "objects": 623,
            "drain": {"outbox": 0, "lag": {"media": 0}},
        },
        "poll_interval_ms": 50,
        "ffmpeg": "version",
        "signatures_sha256": "hash",
        "clamd": "same",
        "machine": {},
        "vm_disk_kib": 10000000,
        "inputs": {},
        "windows": windows,
        "startup_s": 32,
        "control_total_ms": 100,
    }


class Paired(unittest.TestCase):
    def setUp(self):
        self.series = [arm(i) for i in range(12)]

    def test_published_results_can_be_recalculated_offline(self):
        archive = compare.read(Path(__file__).with_name("media-go-mac.json"))
        self.assertEqual(json.loads(json.dumps(compare.recalculate(archive))), archive)
        archive["arms"][0]["windows"]["single"]["bytes"] -= 1
        with self.assertRaisesRegex(ValueError, "Workload size"):
            compare.recalculate(archive)

    def test_reverse_order_is_still_relative_to_python(self):
        report = compare.pairs(self.series)
        self.assertTrue(report["memory_met"])
        self.assertTrue(report["cpu_target_met"])
        self.assertEqual(report["regressions"], [])
        self.assertEqual(report["metrics"]["idle_cpu_pct"]["ba_pct"]["median"], -50)
        self.assertEqual(report["metrics"]["idle_pss_mib"]["saving_mib"]["median"], 80)

    def test_threshold_requires_four_pairs(self):
        for i in (1, 2, 5):
            self.series[i]["windows"]["idle"]["metrics"]["memory"]["pss_mib"] = 70
        self.assertFalse(compare.pairs(self.series)["memory_met"])

    def test_regression_in_one_metric_survives_aggregation(self):
        for d in self.series:
            if d["impl"] == "go":
                d["windows"]["single"]["seconds"] *= 1.08
        self.assertEqual(compare.pairs(self.series)["regressions"], ["single_objects_s"])

    def test_invalid_arms(self):
        for changes in (
            {"quick": True},
            {"complete": False},
            {"impl": "python"},
            {"inputs": {"one": "changed"}},
            {"signatures_sha256": "changed"},
            {"machine": {"power": "different"}},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                invalid = deepcopy(self.series)
                invalid[1].update(changes)
                compare.pairs(invalid)
        with self.assertRaises(ValueError):
            compare.pairs(self.series[:-1])
        self.series[1]["windows"]["single"]["metrics"]["job_ms"]["n"] = 99
        with self.assertRaises(ValueError):
            compare.pairs(self.series)
