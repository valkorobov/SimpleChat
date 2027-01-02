import unittest
from copy import deepcopy

from compare_session import compare
from test_compare_chat_write import writer


def sample(mode, order, cost=1.0):
    data = writer("go", order)
    go = mode == "go"
    data.update(
        session=mode,
        latency_401_ms={"n": 15},
        identity_image="identity",
        session_workload="standard",
        session_pool_limits={"identity": 7 if go else 15, "session": 8 if go else 0},
        session_image="session" if go else None,
        session_sha256="hash" if go else None,
        session_binary_sha256="binary" if go else None,
    )
    row = data["runs"][0]
    row["client"]["send_in_flight_peak"] = 2
    row["milliseconds"]["schedule"] = {"p50": 1.0, "p95": 1.1, "p99": 1.4}
    row["client"]["milliseconds_by_status"] = {
        "send 201": {"n": 5, "p50": 98, "p95": 392, "p99": 495},
        "retry 200": {"n": 1, "p50": 102, "p95": 102, "p99": 102},
    }
    row["reference"] = {"unchanged": True}
    row["postgres_peak"]["identity_total"] = 4
    row["session_rpc"] = {"resolve": 6, "security_preview": 0, "resolve_inbox": 0, "updated": 0}
    row["identity_total"] = {
        "cpu_seconds": cost,
        "pss_end_mib": 86 if go else 80,
        "pss_peak_mib": 95,
        "cpu_seconds_per_1000_confirmed": {"identity_total": cost * 200},
    }
    for cpu in [row["cpu"], row["until_drained"]["cpu"]]:
        cpu["seconds"]["identity"] = cost if not go else cost / 2
        if go:
            cpu["seconds"]["session"] = cost / 2
    return data


class CompareSession(unittest.TestCase):
    def setUp(self):
        self.runs = [sample(mode, i) for i, mode in enumerate(("split", "combined", "go"))]

    def test_http_modes_with_same_session_process_for_realtime(self):
        for report in self.runs[:2]:
            report.update(
                session_pool_limits={"identity": 7, "session": 8},
                session_image="session",
                session_sha256="hash",
                session_binary_sha256="binary",
            )
            row = report["runs"][0]
            for sample in (row["cpu"], row["until_drained"]["cpu"]):
                sample["seconds"]["identity"] = 0.9
                sample["seconds"]["session"] = 0.1
        self.assertEqual(compare(self.runs)["order"], ["ABC"])
        self.runs[1]["session_binary_sha256"] = "other"
        with self.assertRaisesRegex(ValueError, "Different Session builds"):
            compare(self.runs)

    def test_paired_median_includes_identity_and_ignores_execution_order(self):
        data = self.runs + [sample("combined", 3, 2), sample("go", 4, 1), sample("split", 5, 2)]
        result = compare(data)
        self.assertEqual(result["order"], ["ABC", "BCA"])
        window = result["windows"]["write_5"]
        self.assertEqual(window["identity_cpu_s_per_1000"]["BC_pct"]["median"], -25)
        self.assertEqual(window["identity_pss_mib"]["AC_mib"]["blocks"], [6, 6])
        self.assertEqual(window["send_p95_ms"]["A"]["median"], 392)
        self.assertEqual(window["retry_p99_ms"]["C"]["median"], 102)
        self.assertFalse(result["runs"][0]["passed"])

    def test_invalid_schedule_or_incomplete_timing(self):
        for key in ("late", "missing", "touch"):
            runs = deepcopy(self.runs)
            row = runs[0]["runs"][0]
            if key == "late":
                row["milliseconds"]["schedule"]["p95"] = 51
            elif key == "missing":
                row["client"]["milliseconds_by_status"]["send 201"]["n"] = 4
            else:
                row["session_rpc"]["updated"] = 1
            with self.assertRaises(ValueError):
                compare(runs)

    def test_mismatch_and_incomplete_block(self):
        for changes in (
            {"backend_sha256": "other"},
            {"session_workload": "activity"},
            {"diagnostics": True},
            {"latency_401_ms": {"n": 14}},
            {"warmup": []},
            {"session_pool_limits": {"identity": 15, "session": 8}},
            {"complete": False},
            {"session_binary_sha256": None},
            {"started_utc": 1},
        ):
            with self.assertRaises(ValueError):
                compare(self.runs[:2] + [self.runs[2] | changes])
        with self.assertRaises(ValueError):
            compare(self.runs[:2])
        with self.assertRaises(ValueError):
            compare(self.runs[:2] + [sample("combined", 2)])

    def test_wrong_owner_and_ignored_python_cost(self):
        invalid = deepcopy(self.runs)
        invalid[2]["runs"][0]["session_rpc"]["resolve"] = 0
        with self.assertRaises(RuntimeError):
            compare(invalid)
        self.runs[2]["runs"][0]["until_drained"]["cpu"]["seconds"]["identity"] = 0
        with self.assertRaises(ValueError):
            compare(self.runs)
