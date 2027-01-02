import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from presence_arm64 import overlay
from tinyasr.compare import LATENCY, MIXED, compare
from tinyasr.integration import intersect, stage_files


def sample_report():
    job = {"wall_s": 24, "reuse_ms": 70, "polls": 8, "text": "PRIVATE"}
    windows = {}
    for key in ("idle", "connect", "stable", *MIXED, "idle_after"):
        row = {
            "duration_s": 60,
            "phase": key,
            "wss": 102,
            "host": {
                "mem_available_min_bytes": 2**30,
                "temperature_max_mC": 62000,
                "pswpin_pages": 0,
                "pswpout_pages": 0,
            },
            "cpu_s": {"stack": 85, "transcription": 0.3},
            "pss": {"services": {"transcription": {"peak_mib": 163, "end_mib": 158}}},
            "errors": {},
            "headers": {"X-Session-Token": "PRIVATE"},
        }
        windows[key] = row
        if key in MIXED:
            row.update(
                phase="mixed",
                rate=5,
                seconds=60,
                accepted=300,
                delivered=300,
                retries=60,
                operations={"list": {"200": 60}, "history": {"200": 60}},
                milliseconds={metric: {"p95": 100} for metric in (*LATENCY, "schedule", "history")},
            )
            if key.startswith("B"):
                row["transcription"] = dict(job, overlap_s=21, wait_s=0.1, job_s=21)
    return {
        "series": "transcription",
        "complete": True,
        "passed": True,
        "connections": 102,
        "voice_count": 11,
        "idle_off_cpu_pct": 35,
        "quota": "75000 100000",
        "storage": {"cleaned": True, "reference_unchanged": True, "guarded": True},
        "smoke": dict(job, deleted=True),
        "queue": [job, job],
        "single": job,
        "long": job,
        "windows": windows,
    }


class IntegrationReportTests(unittest.TestCase):
    def test_only_synthetic_files_are_visible_to_media_probe(self):
        with TemporaryDirectory() as originals, TemporaryDirectory() as copied:
            source, staged = Path(originals), Path(copied)
            for name in ("voice-5", "voice-30", "voice-300", "crowd-01"):
                (source / f"{name}.m4a").write_bytes(b"fixture")
            self.assertEqual(stage_files(source, staged), {5: 7, 30: 7, 300: 7})
            self.assertEqual(
                sorted(p.name for p in staged.iterdir()),
                ["voice-30.m4a", "voice-300.m4a", "voice-5.m4a"],
            )

    def test_pairs_by_number_median_of_relative_changes_and_no_text(self):
        report = sample_report()
        for i, delta in enumerate([99, -10, 10, 10, 0, 40], 1):
            report["windows"][f"A{i}"]["milliseconds"]["send"]["p95"] = i * 100
            report["windows"][f"B{i}"]["milliseconds"]["send"]["p95"] = i * (100 + delta)
        result = compare(report)
        self.assertEqual(result["median_delta_pct"]["send"], 10)
        self.assertTrue(result["pass"])
        self.assertNotIn("PRIVATE", json.dumps(result))
        report["windows"]["B2"]["milliseconds"]["send"]["p95"] = 225
        self.assertFalse(compare(report)["checks"]["latency"])

    def test_zero_overlap_errors_or_missing_message_fail(self):
        for name, changes, check in (
            ("B3", {"operations": {"send": {"503": 1}}}, "workload"),
            ("A4", {"errors": {"failed": 2}}, "workload"),
            ("B4", {"delivered": 299}, "workload"),
            ("idle_after", {"duration_s": 20}, "idle"),
        ):
            report = sample_report()
            report["windows"][name].update(changes)
            self.assertFalse(compare(report)["checks"][check])
        report = sample_report()
        report["windows"]["B1"]["transcription"]["overlap_s"] = 0
        self.assertFalse(compare(report)["checks"]["overlap"])

    def test_incomplete_or_unsafe_cannot_qualify(self):
        report = sample_report()
        report["storage"]["cleaned"] = False
        with self.assertRaises(ValueError):
            compare(report)
        report = sample_report()
        del report["windows"]["A5"]
        with self.assertRaises(ValueError):
            compare(report)
        with self.assertRaises(ValueError):
            overlay("sc-asr-integration-12345678:worker\nRUN echo error")

    def test_monotonic_window_shifted_to_host(self):
        self.assertEqual(intersect((1000000, 4000000), {"offset_us": 2000000}, 4.5, 8), 1.5)
        self.assertEqual(intersect((1000000, 4000000), {"offset_us": 2000000}, 6, 8), 0)
