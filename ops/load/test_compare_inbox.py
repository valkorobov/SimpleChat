import json
import unittest
from copy import deepcopy
from unittest.mock import patch

import compare_inbox
import test_compare_topology as fixtures

HASH = "a" * 64
OTHER = "b" * 64


def run(impl, index, session="go", *, idle=False):
    result = fixtures.sample("A", index, "combined")
    result.update(session=session, passed=True)
    raw = fixtures.raw(result)
    raw.update(
        inbox_impl=impl,
        host="private-host",
        storage_topology="shared",
        storage_settle_seconds=30,
        strict=True,
        diagnostics=False,
        seconds=60,
        messages_per_second=[10],
        cases=["combined"],
        chat_read_impl="go",
        identity_image="python-id",
        inbox_image=impl + "-id",
        chat_write_image="writer-id",
        session_image="session-id" if session == "go" else None,
        result=result,
    )
    raw["runs"][0]["send_audit"] = {"by_status": {"201 confirmed": 600}}
    stand = result["stand"]
    stand["cpu_count"] = 4
    stand["images"].update(
        {
            "identity": raw["identity_image"],
            "inbox": raw["inbox_image"],
            "chat-write": raw["chat_write_image"],
            "chat-read": "reader-id",
            "file-delivery": "files-id",
        }
    )
    stand["binary_sha256"] = dict.fromkeys(("chat-write", "chat-read", "file-delivery"), HASH)
    result["source"] = dict(
        backend_sha256=HASH,
        chat_read_sha256=HASH,
        chat_write_sha256=HASH,
        session_sha256=None,
        session_binary_sha256=None,
    )
    w = result["windows"][0]
    w.update(errors={})
    w["session_rpc"]["updated"] = 0
    if session == "go":
        stand["images"]["session"] = raw["session_image"]
        stand["binary_sha256"]["session"] = HASH
        result["source"].update(session_sha256=HASH, session_binary_sha256=HASH)
    else:
        raw["session_pool_limits"] = {"identity": 15, "session": 0}
        w["session_rpc"].update(resolve=1044, security_preview=60, resolve_inbox=0)
    stand["rootfs_sha256"] = dict.fromkeys(stand["images"], HASH)
    if impl == "go":
        stand["binary_sha256"]["inbox"] = OTHER
        stand["rootfs_sha256"]["inbox"] = OTHER
        result["source"]["inbox_sha256"] = OTHER
    usage = w["postgres_usage"]
    usage["pss"]["stack"]["start_mib"] = 99
    usage["pss"]["services"]["inbox"] = dict(
        samples=2, missing=0, start_mib=10, end_mib=80 if impl == "python" else 15
    )
    usage["cpu_per_1000"]["services"] = {"inbox": 5 if impl == "python" else 3}
    usage["cpu_drained_per_1000"]["services"] = {"inbox": 6 if impl == "python" else 4}
    if idle:
        raw["idle"] = {"reference": {"unchanged": True}}
        result["idle"] = {"seconds": 90.2, "postgres_usage": deepcopy(usage)}
        result["idle"]["postgres_usage"]["cpu_s"]["services"] = {
            "inbox": 0.902 if impl == "python" else 0.451
        }
    return raw


def pair(start=0, session="go", *, idle=False):
    return [run("python", start, session, idle=idle), run("go", start + 1, session, idle=idle)]


@patch("compare_inbox.profile_storage.summarize", side_effect=lambda raw: raw["result"])
class CompareInbox(unittest.TestCase):
    def test_http_split_with_go_session_and_realtime(self, _):
        windows = pair(session="split")
        for raw in windows:
            raw.update(
                session_image="session-id", session_pool_limits={"identity": 7, "session": 8}
            )
            stand = raw["result"]["stand"]
            stand["images"].update(session="session-id", realtime="realtime-id")
            stand["rootfs_sha256"].update(session=HASH, realtime=OTHER)
            stand["binary_sha256"].update(session=HASH, realtime=OTHER)
            raw["result"]["source"].update(session_sha256=HASH, session_binary_sha256=HASH)
        compare_inbox.compare([windows])
        del windows[0]["result"]["stand"]["binary_sha256"]["realtime"]
        with self.assertRaisesRegex(ValueError, "peer implementation"):
            compare_inbox.compare([windows])

    def test_inbox_pair_verifies_go_media_binary(self, _):
        windows = pair()
        for raw in windows:
            raw.update(media_impl="go", media_image="media-id")
            stand = raw["result"]["stand"]
            stand["images"]["media"] = raw["media_image"]
            stand["rootfs_sha256"]["media"] = OTHER
            stand["binary_sha256"]["media"] = OTHER
            raw["result"]["source"]["media_sha256"] = OTHER
        compare_inbox.compare([windows])
        del windows[0]["result"]["stand"]["binary_sha256"]["media"]
        with self.assertRaisesRegex(ValueError, "peer implementation"):
            compare_inbox.compare([windows])

    def test_inbox_pair_verifies_go_notifications_binary(self, _):
        windows = pair()
        for raw in windows:
            raw.update(notifications_impl="go", notifications_image="notifications-id")
            stand = raw["result"]["stand"]
            stand["images"]["notifications"] = raw["notifications_image"]
            stand["rootfs_sha256"]["notifications"] = OTHER
            stand["binary_sha256"]["notifications"] = OTHER
            raw["result"]["source"]["notifications_sha256"] = OTHER
        compare_inbox.compare([windows])
        windows[1]["result"]["stand"]["binary_sha256"]["notifications"] = HASH
        with self.assertRaisesRegex(ValueError, "Unmatched builds"):
            compare_inbox.compare([windows])

    def test_inbox_pair_verifies_go_profile_and_presence_binaries(self, _):
        for name in ("profile", "presence"):
            with self.subTest(service=name):
                self.assert_peer_verified(name)

    def assert_peer_verified(self, name):
        windows = pair()
        for raw in windows:
            raw[name + "_impl"] = "go"
            raw[name + "_image"] = name + "-id"
            stand = raw["result"]["stand"]
            stand["images"][name] = raw[name + "_image"]
            stand["rootfs_sha256"][name] = OTHER
            stand["binary_sha256"][name] = OTHER
            raw["result"]["source"][name + "_sha256"] = OTHER
        compare_inbox.compare([windows])
        binaries = windows[1]["result"]["stand"]["binary_sha256"]
        binaries[name] = HASH
        with self.assertRaisesRegex(ValueError, "Unmatched builds"):
            compare_inbox.compare([windows])
        del binaries[name]
        with self.assertRaisesRegex(ValueError, "peer implementation"):
            compare_inbox.compare([windows])
        del windows[1][name + "_impl"]
        with self.assertRaisesRegex(ValueError, "Missing " + name.title()):
            compare_inbox.compare([windows])

    def test_archived_notifications_pair_keeps_inbox_constant(self, _):
        windows = pair()
        for raw in windows:
            result = raw["result"]
            stand = result["stand"]
            raw["notifications_impl"], raw["inbox_impl"] = raw["inbox_impl"], "go"
            raw["notifications_image"], raw["inbox_image"] = raw["inbox_image"], "inbox-id"
            stand["images"].update(inbox="inbox-id", notifications=raw["notifications_image"])
            for name in ("rootfs_sha256", "binary_sha256"):
                hashes = stand[name]
                if "inbox" in hashes:
                    hashes["notifications"] = hashes["inbox"]
                hashes["inbox"] = "c" * 64
            if raw["notifications_impl"] == "go":
                result["source"]["notifications_sha256"] = OTHER
            result["source"]["inbox_sha256"] = "c" * 64
            usage = result["windows"][0]["postgres_usage"]
            for name in ("pss", "cpu_per_1000", "cpu_drained_per_1000"):
                services = usage[name]["services"]
                services["notifications"] = services.pop("inbox")
        group = compare_inbox.compare([windows], "notifications")["groups"]["go"]
        self.assertEqual(group["medians"]["change"]["notifications_end_mib"], -65)
        for raw in windows:
            raw["messages_per_second"] = [5]
            row = raw["runs"][0]
            row["operations"]["send"]["201"] = 300
            row["send_audit"]["by_status"]["201 confirmed"] = 300
            w = raw["result"]["windows"][0]
            w.update(rate=5, confirmed=300, admitted=360, pushes=3270, notifications_received=3270)
            w["http_ms"]["send 201"]["n"] = 300
            if raw is windows[0]:
                with self.assertRaisesRegex(ValueError, "Unmatched builds"):
                    compare_inbox.compare([windows], "notifications")
        group = compare_inbox.compare([windows], "notifications")["groups"]["go"]
        self.assertEqual(group["pairs"][0]["go"]["correctness"]["notifications"], 3270)
        windows[1]["result"]["stand"]["binary_sha256"]["inbox"] = HASH
        with self.assertRaisesRegex(ValueError, "Unmatched builds"):
            compare_inbox.compare([windows], "notifications")

    def test_isolated_groups_chronology_and_redaction(self, summarize):
        reverse = [run("python", 1, idle=True), run("go", 0, idle=True)]
        result = compare_inbox.compare([pair(4), pair(2, "split"), reverse])
        self.assertEqual(summarize.call_count, 6)
        go = result["groups"]["go"]
        self.assertEqual(len(result["groups"]["split"]["pairs"]), 1)
        self.assertEqual([p["order"] for p in go["pairs"]], [["go", "python"], ["python", "go"]])
        self.assertEqual(go["idle_pairs"], 1)
        self.assertEqual(go["medians"]["python"]["idle_inbox_cpu_pct"], 1)
        self.assertEqual(go["medians"]["change"]["idle_inbox_cpu_pct"], -0.5)
        self.assertEqual(go["medians"]["change"]["inbox_end_mib"], -65)
        self.assertEqual(go["medians"]["change"]["inbox_response_cpu_s_per_1000"], -40)
        self.assertEqual(go["medians"]["go"]["stack_drained_cpu_s_per_1000"], 40)
        self.assertEqual(go["pairs"][0]["go"]["wal_init_writes"], 1)
        for private in (HASH, OTHER, "private-host", "writer-id", "python-id", "2026-01"):
            self.assertNotIn(private, json.dumps(result))

    def test_paired_changes_and_latency_misses(self, _):
        series = [pair(i) for i in (0, 2, 4)]
        for block, values in zip(series, ((100, 80), (200, 300), (600, 60)), strict=True):
            for raw, p95 in zip(block, values, strict=True):
                result = raw["result"]
                window = result["windows"][0]
                window["http_ms"]["list 200"]["p95"] = p95
                if p95 > 500:
                    window["errors"] = {"slow_list": 1}
                    result["passed"] = False
        group = compare_inbox.compare(series)["groups"]["go"]
        self.assertEqual(group["medians"]["change"]["list_p95_ms"], -20)
        self.assertEqual(group["medians"]["python"]["list_p95_ms"], 200)
        slow = group["pairs"][-1]["python"]
        self.assertFalse(slow["goals_met"]["list"])
        self.assertEqual(slow["correctness"]["notifications"], 6540)

    def test_rejects_nonmatching_windows_or_pairs(self, _):
        for key, value in {
            "inbox_impl": "python",
            "inbox_image": "unverified",
            "strict": False,
            "modes": ["v2"],
            "cases": ["write"],
            "seconds": 30,
            "rounds": 2,
            "messages_per_second": [20],
            "diagnostics": True,
            "storage_topology": "chat",
            "storage_settle_seconds": 0,
        }.items():
            block = pair()
            block[1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                compare_inbox.compare([block])
        for series in (
            [pair(), pair(1)],
            [[run("python", 0), run("go", 1, "split")]],
            [[run("python", 0), run("go", 1, idle=True)]],
        ):
            with self.assertRaises(ValueError):
                compare_inbox.compare(series)

    def test_rejects_changes_to_binaries_config_or_data(self, _):
        for path, value in (
            (("source", "backend_sha256"), OTHER),
            (("config", "chat_workers"), 2),
            (("stand", "rootfs_sha256", "identity"), "c" * 64),
            (("stand", "binary_sha256", "chat-read"), OTHER),
            (("stand", "binary_sha256", "inbox"), "c" * 64),
            (("idle", "seconds"), 30),
            (("windows", 0, "postgres_usage", "pss", "services", "inbox", "missing"), 1),
            (("windows", 0, "storage", "instances", "db", "io", "wal_init", "writes"), None),
            (("windows", 0, "errors"), {"list_503": 1}),
            (("windows", 0, "notifications_received"), 6539),
            (("windows", 0, "confirmed"), 599),
            (("instance_settings", "db", "wal_init_zero"), "off"),
        ):
            block = pair(2, idle=True)
            data = block[1]["result"]
            for key in path[:-1]:
                data = data[key]
            data[path[-1]] = value
            with self.subTest(field=path), self.assertRaises(ValueError):
                compare_inbox.compare([pair(), block])


if __name__ == "__main__":
    unittest.main()
