import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import compare_profile as compare
import test_compare_inbox as fixtures


def fixture(
    side, index, *, rate=8, owner="session", pause=False, background=False, go_background=False
):
    """Supply the validated storage shape, leaving route and pair checks active."""
    raw = fixtures.run("go", index, idle=True)
    r = raw["result"]
    stand = r["stand"]
    impl = {"A": "python", "B": "go", "C": "go" if go_background else "identity"}[side]
    profile = {
        "profile_impl": impl,
        "profile_session_owner": "local" if side == "C" else owner,
        "profile_owner": "identity" if side == "C" else "profile",
        "profile_image": "new" if impl == "go" else raw["identity_image"],
        "profile_stopped": pause,
        "profile_background_pair": background,
    }
    if pause:
        profile["profile_recovery"] = {"lag": 1, "recovered_ms": 1820}
    if background:
        raw["profile_directory_rows_after_drain"] = 1000
    raw["profile_post_warmup_seconds"] = 30
    r.update(profile)
    raw.update(
        profile,
        session="go",
        notifications_impl="go",
        notifications_image="notifier",
        passed=True,
    )
    raw["idle"]["seconds"] = 90.2
    r["idle"]["host"] = {}
    stand["images"].update(profile=profile["profile_image"], notifications="notifier")
    stand["binary_sha256"]["notifications"] = fixtures.OTHER
    stand["rootfs_sha256"].update(
        profile=fixtures.OTHER if impl == "go" else fixtures.HASH,
        notifications=fixtures.OTHER,
    )
    r["source"]["notifications_sha256"] = fixtures.OTHER
    if impl == "go":
        stand["binary_sha256"]["profile"] = "c" * 64
        r["source"]["profile_sha256"] = "d" * 64
    w, row = r["windows"][0], raw["runs"][0]
    w.update(rate=rate, schedule_p95_ms=1)
    w["storage"]["host"] = {"iowait_pct": 0}
    w["storage"]["instances"]["db"].update(
        insert_lsn=1234, database={"profile_db": {"xact_commit": 12}}
    )
    raw["messages_per_second"] = [rate]
    reads = 240
    if rate == 8:
        reads = 480
        raw["cases"] = ["profile"]
        w.update(
            case="profile",
            profile_reads=reads,
            confirmed=0,
            admitted=0,
            pushes=0,
            notifications_received=0,
        )
        w.pop("notification_tail")
        http = w["http_ms"]
        w["http_ms"] = {op: deepcopy(http["search 200"]) for op in ("me 200", "search 200")}
        row["operations"] = {op: {"200": 240} for op in ("me", "search")}
        w["session_rpc"].update(resolve=0, resolve_inbox=0)
    else:
        n = rate * 60
        w.update(
            confirmed=n,
            admitted=n + 60,
            pushes=n * 109 // 10,
            notifications_received=n * 109 // 10,
        )
        w["http_ms"]["send 201"]["n"] = row["operations"]["send"]["201"] = n
        row["send_audit"] = {"by_status": {"201 confirmed": n}}
        w["session_rpc"]["resolve"] = n + 144
    w["session_rpc"].update(
        profile_me=reads - 240 if side == "C" else 0,
        profile_search=240 if side == "C" else 0,
        profile_lookup=0 if side == "C" else reads,
        identity_resolve=reads if owner == "identity" and side != "C" else 0,
    )
    if side != "C" and owner == "session":
        w["session_rpc"]["resolve"] += reads
    row["milliseconds"] = {
        f"{op}_{kind}_rpc": {"n": 240, "p50": 1, "p95": 2, "p99": 3, "p100": 4}
        for op in ("me", "search")
        if op in row["operations"] and side != "C"
        for kind in ("resolve", "lookup")
    }
    for op in ("me", "search"):
        if op in row["operations"]:
            row["milliseconds"][op + "_schedule"] = {"n": 240, "p95": 1.3}
    for measurement in (r["idle"], w):
        usage = measurement["postgres_usage"]
        pss = usage["pss"]

        def mem(mib):
            return {
                "start_mib": mib,
                "end_mib": mib,
                "peak_mib": mib + 1,
                "samples": 2,
                "missing": 0,
            }

        services = {"identity": 8, "session": 4, "db": 13}
        if not pause:
            services["profile"] = 2 if impl == "go" else 5
        size = 0 if pause else 22 if impl == "go" else 82
        pss.update(stack=mem(420 + size), postgres=mem(40), profile_group=mem(120 + size))
        pss["services"] = {
            k: mem({"identity": 100, "session": 20, "profile": size}.get(k, 40)) for k in services
        }
        for key in ("cpu_s", "cpu_per_1000", "cpu_drained_per_1000"):
            usage[key].update(
                services=deepcopy(services), stack=sum(services.values()), postgres=13
            )
    return raw


class CompareProfile(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.counter = 0
        summary = patch(
            "compare_profile.profile_storage.summarize",
            side_effect=lambda raw: raw["result"],
        )
        summary.start()
        self.addCleanup(summary.stop)

    def save(self, data):
        self.counter += 1
        path = self.folder / f"run{self.counter}.json"
        path.write_text(json.dumps(data))
        return path

    def block(self, order="ABC", **kwargs):
        files = [self.save(fixture(i, self.counter, **kwargs)) for i in order]
        return ["block", *reversed(files)]

    def test_missing_pss_rejected_only_outside_the_comparison(self):
        raw = fixture("B", 0)
        raw["complete"] = True
        raw["storage_meta"] = {"cleaned": True, "reference_unchanged": True}
        with self.assertRaisesRegex(ValueError, "Complete run"):
            compare.interrupted(raw)
        raw["idle"]["memory"] = {"stack_pss": {"services": {"redis": {"missing": 10}}}}
        summary = compare.interrupted(raw)
        self.assertEqual(summary["stage"], "pss")
        self.assertEqual(summary["missing_pss_samples"], {"idle": {"redis": 10}})

    def test_keep_only_safe_failure_stages(self):
        attempt = dict(
            op="snapshot",
            stage="headers",
            outcome="timeout",
            status=0,
            pool_us=30,
            total_us=4000000,
            message="secret",
        )
        item = {"source": "inbox", "attempts": [attempt], "status": 503, "url": "secret"}
        row = compare.interrupted_window({"list_failures": [item]})
        self.assertNotIn("secret", json.dumps(row))
        self.assertEqual(row["list_failures"][0]["attempts"][0]["stage"], "headers")

    def test_missing_rpc_timings(self):
        raw = fixture("A", 0)
        raw["runs"][0]["milliseconds"]["me_lookup_rpc"]["n"] -= 1
        with self.assertRaisesRegex(ValueError, "RPC timings"):
            compare.validate(raw)

    def test_incomplete_block_set_not_marked_complete(self):
        result = compare.report([self.block("CAB")])
        read = result["groups"]["read"]
        self.assertFalse(result["main_complete"])
        self.assertFalse(read["complete"])
        self.assertEqual(read["orders"], ["CAB"])
        self.assertEqual(read["paired"]["AB"]["idle_profile_end_mib"]["median"], -60)
        self.assertEqual(read["medians"]["A"]["profile_group_peak_mib"], 203)
        self.assertEqual(read["medians"]["B"]["profile_group_drained_cpu"], 14)
        self.assertEqual(read["medians"]["C"]["profile_group_drained_cpu"], 17)
        self.assertNotIn("private-host", json.dumps(result))
        self.assertNotIn("python-id", json.dumps(result))
        self.assertEqual(len(result["builds"]), 2)

    def test_balanced_orders_and_distinct_scenarios(self):
        blocks = []
        for order in compare.compare_topology.ORDERS:
            blocks.extend([self.block(order), self.block(order, rate=5)])
        blocks.extend([self.block(rate=10), self.block(owner="identity")])
        r = compare.report(blocks)
        self.assertTrue(r["main_complete"])
        self.assertEqual(r["groups"]["read"]["paired"]["AB"]["profile_drained_cpu"]["decreased"], 6)
        self.assertEqual(r["groups"]["control"]["orders"], ["ABC"])
        self.assertFalse(r["groups"]["fast"]["complete"])
        self.assertFalse(
            compare.report([self.block() for _ in range(6)])["groups"]["read"]["complete"]
        )

    def test_go_route_pairs_use_same_profile_build_and_both_orders(self):
        pairs = [
            self.block(order, go_background=True, rate=rate)
            for order in ("BC", "CB") * 3
            for rate in (8, 5)
        ]
        result = compare.report(route_pairs=pairs)
        self.assertTrue(result["main_complete"])
        self.assertEqual(len(result["builds"]), 1)
        read = result["groups"]["read"]
        self.assertEqual(read["orders"], ["BC", "CB"] * 3)
        self.assertEqual(read["paired"]["BC"]["idle_profile_end_mib"]["median"], 0)
        self.assertNotIn("A", read["medians"])
        unbalanced = [self.block("BC", go_background=True) for _ in range(6)]
        self.assertFalse(compare.report(route_pairs=unbalanced)["groups"]["read"]["complete"])

    def test_go_route_pair_rejects_archived_or_different_background_profile(self):
        with self.assertRaisesRegex(ValueError, "background Profile"):
            compare.report(route_pairs=[self.block("BC")])
        with self.assertRaisesRegex(ValueError, "mix archived"):
            compare.report([self.block()], route_pairs=[self.block("BC", go_background=True)])
        pair = self.block("BC", go_background=True)
        direct = json.loads(pair[1].read_text())
        direct["result"]["stand"]["binary_sha256"]["profile"] = fixtures.HASH
        pair[1].write_text(json.dumps(direct))
        with self.assertRaisesRegex(ValueError, "Changed Profile build"):
            compare.report(route_pairs=[pair])

    def test_background_pair_uses_same_go_binary_as_route_pair(self):
        route = self.block("BC", go_background=True)
        active = self.save(fixture("C", self.counter, go_background=True, background=True))
        paused = self.save(
            fixture("C", self.counter, go_background=True, background=True, pause=True)
        )
        result = compare.report(route_pairs=[route], background=[(active, paused)])
        bg = result["groups"]["background"]
        self.assertEqual(bg["paired"]["CP"]["profile_group_end_mib"]["median"], -22)
        archived = self.save(fixture("C", self.counter, background=True, pause=True))
        with self.assertRaisesRegex(ValueError, "Changed background"):
            compare.report(background=[(active, archived)])

    def test_paired_not_pooled_and_latency_misses(self):
        blocks = []
        for first, second in ((100, 80), (200, 300), (600, 60)):
            block = self.block(rate=5)
            for path, p95 in zip(block[2:], (second, first), strict=True):
                raw = json.loads(path.read_text())
                w = raw["result"]["windows"][0]
                w["http_ms"]["list 200"]["p95"] = p95
                if p95 > 500:
                    w["errors"] = {"slow_list": 1}
                    raw["result"]["passed"] = raw["passed"] = False
                path.write_text(json.dumps(raw))
            blocks.append(block)
        mixed = compare.report(blocks)["groups"]["mixed"]
        self.assertEqual(mixed["medians"]["A"]["list_p95_ms"], 200)
        self.assertEqual(
            mixed["paired"]["AB"]["list_p95_ms"],
            {"median": -20, "range": [-90, 50], "decreased": 2},
        )

    def test_require_consecutive_windows_across_all_series(self):
        first, second = self.block(), self.block("BCA")
        # Exchange A windows between two otherwise valid triples.
        first[3], second[1] = second[1], first[3]
        with self.assertRaisesRegex(ValueError, "Interleaved"):
            compare.report([first, second])
        on = self.save(fixture("C", self.counter, background=True))
        mixed = self.block(rate=5)
        off = self.save(fixture("C", self.counter, background=True, pause=True))
        with self.assertRaisesRegex(ValueError, "Interleaved"):
            compare.report([mixed], background=[(on, off)])

    def test_interrupted_attempt_breaks_a_block(self):
        first = self.block()
        attempt = self.save(
            {
                "started_utc": "2026-01-01T00:01:05+00:00",
                "passed": False,
                "complete": False,
                "runs": [],
            }
        )
        with self.assertRaisesRegex(ValueError, "Interleaved"):
            compare.report([first], stopped=[attempt])

    def test_reject_wrong_resolver_build_or_reused_data(self):
        for path, value in (
            (("profile_image",), "wrong"),
            (("result", "windows", 0, "session_rpc", "profile_lookup"), 0),
            (("result", "source", "backend_sha256"), fixtures.OTHER),
            (("result", "stand", "binary_sha256", "notifications"), fixtures.HASH),
            (("result", "stand", "binary_sha256", "profile"), fixtures.HASH),
            (
                (
                    "result",
                    "windows",
                    0,
                    "postgres_usage",
                    "pss",
                    "profile_group",
                    "missing",
                ),
                1,
            ),
            (("idle", "seconds"), 30),
            (("profile_post_warmup_seconds",), 10),
        ):
            first, second = self.block(), self.block("BCA")
            file = second[3]
            raw = json.loads(file.read_text())
            dest = raw
            for item in path[:-1]:
                dest = dest[item]
            dest[path[-1]] = value
            file.write_text(json.dumps(raw))
            with self.subTest(path=path), self.assertRaises((ValueError, RuntimeError)):
                compare.report([first, second])
        with self.assertRaisesRegex(ValueError, "Each block requires"):
            compare.report([self.block("ABA")])
        first = self.block()
        duplicate = [
            "dup",
            *(self.save(json.loads(file.read_text())) for file in first[1:]),
        ]
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            compare.report([first, duplicate])

    def test_direct_cost_and_recovery(self):
        pairs = []
        for i in range(3):
            active = self.save(fixture("C", self.counter + (i % 2), background=True))
            paused = self.save(fixture("C", self.counter - (i % 2), pause=True, background=True))
            pairs.append((active, paused))
        r = compare.report(background=pairs)
        bg = r["groups"]["background"]
        self.assertTrue(bg["complete"])
        self.assertEqual(bg["orders"], ["CP", "PC", "CP"])
        self.assertEqual(bg["paired"]["CP"]["profile_group_end_mib"]["median"], -82)
        self.assertEqual(bg["recovery_ms"]["median"], 1820)
        for key in bg["blocks"][0]["runs"].values():
            self.assertEqual(r["runs"][key]["profile_directory_rows_after_drain"], 1000)
        self.assertNotIn("profile_end_mib", bg["medians"]["P"])
        with self.assertRaises(ValueError):
            compare.report(background=[pairs[0][::-1]])
        ordinary = self.save(fixture("C", self.counter))
        with self.assertRaisesRegex(ValueError, "matching background warmup"):
            compare.report(background=[(ordinary, paused)])
        block = self.block()
        block[1] = active
        with self.assertRaisesRegex(ValueError, "outside a background pair"):
            compare.report([block])

    def test_require_full_directory_verification_for_both_sides(self):
        for stopped in (False, True):
            pair = []
            for pause in (False, True):
                raw = fixture("C", self.counter, background=True, pause=pause)
                if pause == stopped:
                    del raw["profile_directory_rows_after_drain"]
                pair.append(self.save(raw))
            with self.assertRaisesRegex(ValueError, "full directory"):
                compare.report(background=[pair])

    def test_scout_and_setup_failure_do_not_enter_pairs(self):
        scout = fixture("B", 0)
        scout.pop("idle")
        scout["result"].pop("idle")
        setup = {
            "passed": False,
            "complete": False,
            "runs": [],
            "exception_type": "RuntimeError",
            "message": "secret",
        }
        r = compare.report(extra=[self.save(scout)], stopped=[self.save(setup)])
        self.assertEqual(r["extra"], ["run1"])
        self.assertEqual(r["stopped"]["run2"]["stage"], "setup")
        self.assertNotIn("secret", json.dumps(r))
        self.assertFalse(any(g["blocks"] for g in r["groups"].values()))
