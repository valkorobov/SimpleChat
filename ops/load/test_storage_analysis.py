import json
import unittest

from inbox import parse_args
from storage_analysis import correlate, strip_ids


def writer():
    return {
        "operation": "send",
        "status": 201,
        "chat-write": {
            "admission_start_us": 11,
            "admitted_us": 15,
            "released_us": 120,
            "commit_count": 2,
            "commit_0_start_us": 20,
            "commit_0_end_us": 40,
            "commit_0_pid": 12345,
            "commit_0_ok": 1,
            "commit_1_start_us": 70,
            "commit_1_end_us": 105,
            "commit_1_pid": 12345,
            "commit_1_ok": 1,
        },
    }


def sample(at, life=54321):
    return {
        "activity_start_us": at,
        "activity_end_us": at + 4,
        "activity": [
            {
                "pid": 12345,
                "backend_start_us": life,
                "role": "sc_chat_write",
                "state": "active",
                "wait": "IO.WalSync",
                "blockers": [],
                "locks": [],
            },
            {
                "pid": 22446,
                "backend_start_us": 2,
                "role": "sc_inbox",
                "state": "active",
                "wait": "Lock.transactionid",
                "blockers": [12345],
                "locks": ["transactionid"],
            },
        ],
    }


def storage(*samples):
    return {"phases": {"offer": 10, "responses": 130}, "samples": list(samples)}


class TestJoins(unittest.TestCase):
    def test_equal_pids_do_not_cross_cluster_or_lock_boundaries(self):
        rows = [writer()]
        chat = sample(25)
        other = sample(25, 10001)
        other["activity"][0]["wait"] = "IO.WalInitSync"
        # A PID on the other server cannot resolve this local lock wait.
        unowned = sample(80)
        unowned["activity"].pop(0)
        data = storage(
            {"instances": {"db": other, "db-chat": chat}},
            {"instances": {"db": sample(80, 10001), "db-chat": unowned}},
        )
        data.update(instances={"db": {}, "db-chat": {}}, chat_instance="db-chat")
        correlate(data, rows, True)
        strip_ids(rows)
        self.assertEqual(rows[0]["commit_waits"], [{"IO.WalSync": 1}, {}])
        self.assertEqual(data["coverage"]["ambiguous_processes"], 0)
        self.assertIn("WalSync/commit", str(chat["chains"]))
        self.assertIn("WalInitSync", str(other["chains"]))
        self.assertNotIn("/commit", str(other["chains"]))
        self.assertIn("> unknown", str(unowned["chains"]))
        raw = json.dumps([rows, data])
        for token in ("12345", "54321", "22446", "10001", "pid", "backend_start", "blockers"):
            self.assertNotIn(token, raw)

    def test_only_full_overlap_and_remove_ids(self):
        rows = [writer()]
        data = storage(sample(18), sample(25), sample(44), sample(80))
        correlate(data, rows, True)
        strip_ids(rows)
        self.assertEqual(rows[0]["commit_waits"], [{"IO.WalSync": 1}] * 2)
        self.assertIn("WalSync/commit", str(data["samples"][1]["chains"]))
        self.assertNotIn("/commit", str(data["samples"][0]["chains"]))
        report = json.dumps([rows, data])
        for token in ("12345", "54321", "22446", "pid", "backend_start", "blockers"):
            self.assertNotIn(token, report)

    def test_reuse_or_unrelated_clocks_are_not_matches(self):
        for linux, second in ((True, 65432), (False, 54321)):
            rows = [writer()]
            data = storage(sample(25), sample(80, second))
            correlate(data, rows, linux)
            self.assertEqual(data["coverage"]["sampled_commits"], 0)
            self.assertEqual(data["coverage"]["ambiguous_processes"], int(linux))

    def test_missing_and_invalid_records(self):
        row = writer()
        row["chat-write"]["commit_count"] = 0
        data = storage()
        correlate(data, [row, {"operation": "retry"}], True)
        self.assertEqual(data["coverage"]["missing_writes"], 2)
        for key, value in (("commit_0_ok", 0), ("released_us", 170), ("commit_1_start_us", 39)):
            row = writer()
            row["chat-write"][key] = value
            with self.assertRaises(ValueError):
                correlate(storage(), [row], True)

    def test_remote_requires_guard_and_explicit_diagnostics(self):
        from contextlib import redirect_stderr
        from io import StringIO

        default = "--output result --strict --messages-per-second 10 --cases combined --storage-diagnostics"
        for extra in (
            "",
            " --diagnostics --remote-generator",
            " --diagnostics --seconds 65",
            " --diagnostics --messages-per-second 15",
            " --diagnostics --recover",
        ):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                parse_args((default + extra).split())
        self.assertTrue(parse_args((default + " --diagnostics").split()).storage)
