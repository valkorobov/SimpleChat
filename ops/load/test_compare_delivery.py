"""Synthetic reads.py reports, including reversed pair order and missing counters."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from compare_delivery import READER, collect, comparison, pair_runs


def report(impl, index=0):
    pss = 100 if impl == "python" else 40
    phase = {
        "verified_downloads": 2,
        "download_mib_per_second": 25,
        "rss": {READER: {"pss_start_mib": pss, "pss_end_mib": pss, "peak_mib": 120}},
        "milliseconds": {key: {"p95": 100} for key in ("send", "first_byte", "download")},
        "cpu": {
            "seconds": {READER: 0.9, "chat": 1.8},
            "stack_seconds": 2.7,
            "seconds_per_gib": {READER: 1, "stack": 3},
        },
        "seconds": 90,
        "host_metrics": {
            "mem_available_min_bytes": 4 * 1024**3,
            "temperature_max_mC": None,
            "pswpin_pages": 0,
            "pswpout_pages": 0,
        },
    }
    return {
        "host": {"system": "Linux", "machine": "aarch64"},
        "backend_sha256": "shared",
        "file_delivery": {"platform": "linux/arm64", "implementation": impl, "source_sha256": impl},
        "parallel_downloads": 3,
        "phase_seconds": 5,
        "messages_per_second": 20,
        "searches_per_second": 4,
        "rss_sample_ms": 50,
        "idle_seconds": 90,
        "checks": {"s3_permissions": True},
        "finished_utc": str(index),
        "phases": dict.fromkeys(("baseline", "idle", "10_mib", "100_mib"), phase),
    }


class ComparisonTests(unittest.TestCase):
    def test_collection_order_and_duration(self):
        with TemporaryDirectory() as root, patch("compare_delivery.subprocess.run") as run:
            reports = collect(Path(root), False, 60)
            self.assertEqual(
                [path.stem for path in reports],
                ["1-python", "1-go", "2-go", "2-python", "3-python", "3-go"],
            )
            for path, call in zip(reports, run.call_args_list, strict=True):
                args = call.args[0]
                self.assertEqual(args[args.index("--output") + 1], str(path))
                self.assertEqual(args[args.index("--seconds") + 1], "60")
                self.assertEqual(args[args.index("--idle-seconds") + 1], "90")

    def test_pair_count_and_identity(self):
        pair = [report("python"), report("go")]
        self.assertEqual(len(pair_runs(pair, smoke=True)), 1)
        for reports in (pair, pair * 3, pair + pair[:1], [report("go", i) for i in range(6)]):
            with self.assertRaises(ValueError):
                pair_runs(reports, smoke=len(reports) == 3)

    def test_mixed_conditions(self):
        for changed in (
            {"parallel_downloads": 4},
            {"backend_sha256": "other"},
            {"host": {"machine": "x86_64"}},
            {"checks": {"s3_permissions": False}},
        ):
            with self.assertRaises(ValueError):
                pair_runs([report("python"), report("go") | changed], smoke=True)

    def test_reversed_pairs_and_medians(self):
        reports = [
            report(impl, i)
            for i, impl in enumerate(("python", "go", "go", "python", "python", "go"))
        ]
        reports[1]["phases"]["idle"]["rss"][READER]["pss_start_mib"] = 100
        text = "\n".join(comparison(reports))
        self.assertIn("40.00 [40.00–100.00]", text)
        self.assertIn("-60.0%", text)
        self.assertIn("4096.00", text)
        self.assertIn("н/д", text)
        reports[-1]["file_delivery"]["source_sha256"] = "different"
        with self.assertRaises(ValueError):
            pair_runs(reports)
