import unittest
from copy import deepcopy

from compare_chat_write import compare
from fixture import GROUPS
from test_compare_chat_read import report


def writer(impl, index):
    row = report("go", index, 1)
    row.update(
        chat_write_impl=impl,
        chat_write_sha256=impl,
        chat_write="off" if impl == "python" else "all",
        chat_pool_limits={"chat": 15, "chat-read": 15},
        recover=False,
        warmup=[{"operations": {"history": {"200": 1}, "list": {"200": 1}}}],
        queues={"lag": dict.fromkeys(GROUPS, 0), "outbox": 0, "inbox": 5},
    )
    run = row["runs"][0]
    run["client"]["send_starts_per_second"] = [5]
    run["client"]["milliseconds_by_status"] = {"retry 200": {"n": 1, "p95": 102}}
    run["cpu"]["generator_seconds"] = 0.1
    run["drain"] = {"seconds": 0.5}
    run["outbox_end"] = {"pending": 2, "oldest_seconds": 0.2}
    run["admission"] = {"admitted": 6, "waited": 1, "rejected": 0}
    run["send_audit"]["pushes"] = 5
    run["milliseconds"]["send"]["p99"] = 500
    if impl == "go":
        row["chat_pool_limits"].update({"chat": 7, "chat-write": 8})
        row["chat_write_image"] = "sha256:example"
        run["memory"]["chat-write"] = {"pss_start_mib": 9, "pss_end_mib": 10}
        run["cpu"]["seconds"]["chat-write"] = 0.4
    return row


class CompareWriter(unittest.TestCase):
    def test_writer_and_remaining_chat_costs_are_separate(self):
        result = compare([writer("go", 0), writer("python", 1)])
        group = result["medians"]["go"]["write_5"]
        self.assertEqual(group["writer_pss_mib"], 10)
        self.assertEqual(group["chat_total_pss_mib"], 14)
        self.assertEqual(group["chat_total_cpu_s_per_1000"], 480)
        self.assertEqual(group["writer_cpu_s_per_1000"], 80)
        self.assertEqual(group["send_p99_ms"], 500)
        self.assertEqual(group["stack_cpu_to_response_s_per_1000"], 2000)
        self.assertEqual(result["runs"][0]["windows"]["write_5"]["retry_ms"]["p95"], 102)

    def test_tampered_pair_is_rejected(self):
        a = writer("python", 0)
        b = writer("go", 1)
        for key, value in (
            ("chat_pool_limits", {"chat": 15, "chat-read": 15, "chat-write": 8}),
            ("chat_read_sha256", "different"),
            ("strict", False),
            ("warmup", []),
            ("queues", {"lag": {"realtime": 0}, "outbox": 0, "inbox": 5}),
        ):
            with self.assertRaises(ValueError):
                compare([a, b | {key: value}])
        altered = deepcopy(b)
        altered["runs"][0]["admission"]["admitted"] = 5
        with self.assertRaises(ValueError):
            compare([a, altered])
