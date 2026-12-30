"""Protect the benchmark comparison against invalid pairs and unconfirmed writes."""

import unittest
from copy import deepcopy

from compare_chat_read import compare


def report(impl, index, cost):
    cpu = {"stack_seconds": 10, "seconds": {"chat": 1, "chat-read": cost}}
    memory = {"pss_start_mib": 1, "pss_end_mib": 2}
    return {
        "backend_sha256": "same",
        "chat_read": "both",
        "chat_workers": 1,
        "chat_send_concurrency": 4,
        "chat_read_impl": impl,
        "chat_read_sha256": impl,
        "rounds": 1,
        "modes": ["v1"],
        "seconds": 1,
        "cases": ["write"],
        "messages_per_second": [5],
        "started_utc": index,
        "finished_utc": index + 1,
        "diagnostics": False,
        "strict": True,
        "generator": "ssh",
        "host": "pi",
        "publication": "normal",
        "latency_401_ms": {},
        "passed": False,
        "complete": True,
        "accepted": 5,
        "written": 5,
        "queues": {"lag": {"realtime": 0}, "outbox": 0},
        "runs": [
            {
                "case": "write",
                "rate": 5,
                "mode": "v1",
                "scheduled": 5,
                "accepted": 5,
                "retries": 1,
                "seconds": 1,
                "complete": True,
                "cpu": cpu,
                "host": {"cpu_busy_pct": 50},
                "until_drained": {"seconds": 2, "cpu": cpu},
                "memory": {"chat-read": memory, "chat": memory},
                "postgres_peak": {"chat_total": 2},
                "send_audit": {"written": 5, "confirmed": 5},
                "client": {"retries_skipped": 0},
                "operations": {"send": {"201": 5}, "retry": {"200": 1}},
                "errors": {"slow_send": 1},
                "milliseconds": {"send": {"p50": 100, "p95": 400}},
            }
        ],
    }


class ComparisonTests(unittest.TestCase):
    def test_order_and_normalization(self):
        result = compare(
            [report("python", 0, 3), report("go", 1, 1), report("go", 2, 3), report("python", 3, 6)]
        )
        self.assertEqual(result["medians"]["go"]["write_5"]["reader_cpu_s_per_1000"], 400)
        self.assertEqual(result["medians"]["python"]["write_5"]["reader_cpu_s_per_1000"], 900)
        self.assertFalse(result["runs"][0]["passed"])

    def test_invalid_pairs(self):
        a, b = report("python", 0, 3), report("go", 1, 1)
        for changes in (
            {"started_utc": 0},
            {"chat_workers": 2},
            {"chat_read": "off"},
            {"chat_read_impl": "python"},
            {"complete": False},
            {"runs": []},
        ):
            with self.assertRaises(ValueError):
                compare([a, b | changes])
        for changes in (
            {"send_audit": {"written": 5, "confirmed": 4}},
            {"reference": {"unchanged": False}},
            {"errors": {"wrong_profile": 1}},
        ):
            altered = deepcopy(b)
            altered["runs"][0].update(changes)
            with self.assertRaises(ValueError):
                compare([a, altered])
