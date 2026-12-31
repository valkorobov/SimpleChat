import json
import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import compare_topology as compare
import topology


def sample(label, index=0, case="write"):
    mode = {"A": "shared", "B": "chat", "C": "chat-notifications"}[label]
    layout, settings, limits, instances = {}, {}, {}, {}
    chat = topology.destination(mode, "chat")
    for service, (shared, wal, cap) in topology.BUDGETS[mode].items():
        layout[service] = dict(
            shared_buffers_kib=shared,
            wal_buffers_kib=wal,
            max_connections=cap,
            reserved_connections=3,
            app_connections=15,
        )
        limits[service] = dict(capacity=cap, reserved=3, client_peak=12)
        settings[service] = dict(
            shared_buffers=shared,
            wal_buffers=wal,
            wal_init_zero="on",
            wal_recycle="on",
            autovacuum="on",
            work_mem="4MB",
            wal_sync_method="fdatasync",
            segment_bytes=16 * 1024**2,
            track_io_timing="off",
            track_wal_io_timing="off",
        )
        instances[service] = {
            "start_bytes": {},
            "segment_changes": [{"segments": 1}],
            "io": {"wal_init": {"writes": int(service == "db")}},
        }
    counts = {"send 201": 600, "retry 200": 60}
    if case == "combined":
        counts.update({"list 200": 60, "history 200": 60, "search 200": 240, "denied 404": 24})
    pss = dict(end_mib=100, samples=2, missing=0)
    window = {
        "case": case,
        "round": 1,
        "rate": 10,
        "confirmed": 600,
        "admitted": 660,
        "waited": 33,
        "wait_total_ms": 330,
        "pushes": 6540,
        "notifications_received": 6540,
        "session_rpc": dict(
            resolve=984, resolve_inbox=counts.get("list 200", 0), security_preview=0
        ),
        "http_ms": {k: dict(n=n, p50=60, p95=300, p99=750, p100=950) for k, n in counts.items()},
        "above_300_ms": {"send 201": 30},
        "notification_tail": dict(
            first_ms=5, complete_first=False, pending_first=10, polls=4, lower_ms=400, upper_ms=605
        ),
        "storage": {
            "instances": instances,
            "pg": dict(insert_lsn=1234, write_lsn=1220, flush_lsn=1200),
            "disk": {"mmcblk0": {"write_bytes": 2048}},
        },
        "postgres_usage": {
            "limits": limits,
            "pss": dict(stack=pss, postgres=pss, services=dict.fromkeys(layout, pss)),
            "cpu_s": dict(stack=18),
            "cpu_drained_s": dict(stack=24, postgres=3),
            "cpu_per_1000": dict(stack=30),
            "cpu_drained_per_1000": dict(stack=40, postgres=5),
        },
        "safety": {"cpu_busy_pct": 45},
    }
    start = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index * 2)
    return {
        "storage_topology": mode,
        "chat_instance": chat,
        "started_utc": start.isoformat(),
        "finished_utc": (start + timedelta(minutes=1)).isoformat(),
        "stand": {
            "images": dict.fromkeys(layout, "postgres"),
            "rootfs_sha256": dict.fromkeys(layout, "layers"),
            "binary_sha256": {},
            "volumes": {"physical": "mmcblk0"},
            "os": "Linux",
            "instances": layout,
        },
        "instance_settings": settings,
        "source": {"backend_sha256": "same"},
        "config": {},
        "complete": True,
        "passed": False,
        "seconds": 60,
        "session": "go",
        "diagnostics": False,
        "windows": [window],
    }


def raw(result):
    http = result["windows"][0]["http_ms"]
    operations = {k.split()[0]: {k.split()[1]: v["n"]} for k, v in http.items()}
    return {
        "session_workload": "standard",
        "session_pool_limits": {"identity": 7, "session": 8},
        "modes": ["v1"],
        "chat_write_impl": "go",
        "latency_401_ms": {"n": 15},
        "rounds": 1,
        "warmup": [{"operations": {"history": {"200": 1}, "list": {"200": 1}}, "errors": {}}],
        "runs": [{"operations": operations}],
    }


def series_inputs(count=3):
    blocks, runs = [], {}
    for i, order in enumerate(("ABC", "BCA", "CAB", "CBA", "ACB", "BAC")[:count]):
        blocks.append([])
        for label in order:
            name = f"{label}{i}"
            blocks[-1].append(name)
            runs[name] = sample(label, len(runs))
    return blocks, runs


class CompareTopology(unittest.TestCase):
    def test_paired_median_uses_the_denominator_in_each_block(self):
        blocks, runs = series_inputs()
        for i, (a, b, c) in enumerate(((100, 80, 40), (200, 300, 150), (1000, 100, 50))):
            for key, value in zip("ABC", (a, b, c), strict=True):
                runs[f"{key}{i}"]["windows"][0]["http_ms"]["send 201"]["p95"] = value
        result = compare.series("write", blocks, runs)
        self.assertEqual(result["paired"]["AB"]["send_p95_ms"], {"median": -20, "range": [-90, 50]})
        self.assertEqual(result["paired"]["BC"]["send_p95_ms"]["median"], -50)
        self.assertEqual(result["paired"]["AC"]["send_p95_ms"]["median"], -60)
        wal = result["chat_wal_windows"]
        self.assertEqual(wal["A"]["new_segment"], 3)
        self.assertEqual(
            wal["B"], dict(boundaries=3, no_boundary=0, new_segment=0, boundary_without_init=3)
        )

    def test_requires_full_balanced_blocks_including_reverse_order(self):
        blocks, runs = series_inputs(6)
        self.assertEqual(len(compare.series("write", blocks, runs)["blocks"]), 6)
        for invalid in [blocks[:2], blocks[:4], blocks[:2] + [blocks[2][::-1]], blocks[::-1]]:
            with self.assertRaises(ValueError):
                compare.series("write", invalid, runs)

    def test_exclude_mixed_or_incomplete_series(self):
        blocks, runs = series_inputs()
        for changes in (
            {"seconds": 15},
            {"session": "split"},
            {"diagnostics": True},
            {"complete": False},
            {"idle": {}},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                compare.series("write", blocks, runs | {"B1": runs["B1"] | changes})
        with self.assertRaises(ValueError):
            compare.series("combined", blocks, runs)
        pg = runs["C1"]["windows"][0]["storage"]["instances"]["db-chat"]
        pg["io"]["wal_init"]["writes"] = None
        with self.assertRaisesRegex(ValueError, "WAL"):
            compare.series("write", blocks, runs)

    def test_tail_gain_requires_nonoverlapping_worst_case_bounds(self):
        a = dict(complete_first=False, lower_ms=500, upper_ms=701)
        b = dict(complete_first=False, lower_ms=200, upper_ms=400)
        self.assertTrue(compare.tail_benefit(a, b))
        self.assertFalse(compare.tail_benefit(a, b | {"upper_ms": 401}))
        self.assertIsNone(compare.tail_benefit(a | {"lower_ms": 0}, b))
        self.assertIsNone(compare.tail_benefit(a | {"complete_first": True}, b))

    def test_normalization_and_missing_denominators(self):
        result = compare.metrics(sample("C", case="combined"))
        self.assertEqual(result["cpu_response"], 30)
        self.assertEqual(result["cpu_drained"], 40)
        self.assertEqual(result["postgres_cpu_drained"], 5)
        self.assertEqual(result["slow_send_pct"], 5)
        self.assertEqual(result["waited_pct"], 5)
        self.assertEqual(result["mean_wait_ms"], 0.5)
        self.assertEqual(compare.delta("slow_send_pct", 5, 3), -2)
        self.assertEqual(compare.delta("stack_end_mib", 50, 60), 10)
        self.assertEqual(compare.delta("cpu_drained", 50, 60), 20)
        self.assertIsNone(compare.delta("mean_wait_ms", 0, 10))
        self.assertIsNone(compare.distribution([None, 10, 5]))

    def test_verify_resources_and_workload(self):
        r = sample("C", case="combined")
        source = raw(r)
        compare.verify(source, r)
        for field, value in (
            ("stand.images.db-chat", "wrong"),
            ("stand.instances.db.shared_buffers_kib", 65536),
            ("instance_settings.db-notifications.wal_sync_method", "fsync"),
            ("postgres_usage.limits.db-notifications.client_peak", 21),
            ("postgres_usage.pss.postgres.missing", 1),
            ("http_ms.denied 404.n", 23),
            ("notifications_received", 6539),
            ("notification_tail.lower_ms", 606),
            ("notification_tail.polls", 0),
            ("notification_tail.first_ms", 606),
            ("list_failures", [{"status": 503}]),
        ):
            invalid = deepcopy(r)
            target = (
                invalid
                if field.startswith(("stand.", "instance_settings."))
                else invalid["windows"][0]
            )
            *keys, key = field.split(".")
            for part in keys:
                target = target[part]
            target[key] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                compare.verify(source, invalid)
        source["warmup"][0]["errors"] = {"status": 503}
        with self.assertRaises(ValueError):
            compare.verify(source, r)

    def test_partial_diagnostic_peak_never_substitutes_for_control_or_database_sample(self):
        r = sample("C")
        usage = r["windows"][0]["postgres_usage"]
        layout = r["stand"]["instances"]
        peak = dict(start_mib=100, end_mib=150, missing=1, samples=62, peak_mib=None)
        usage["pss"].update(periodic=True, stack=peak)
        compare.resources(usage, layout, diagnostic=True)
        with self.assertRaises(ValueError):
            compare.resources(usage, layout)
        usage["pss"]["postgres"] = peak
        with self.assertRaises(ValueError):
            compare.resources(usage, layout, diagnostic=True)

    def test_report_rejects_reuse_overlaps_and_build_drift(self):
        blocks, runs = series_inputs()

        def report():
            files = {}
            for name, result in runs.items():
                files[name] = Mock(stem=name)
                files[name].read_text.return_value = json.dumps(raw(result) | {"summary": result})
            paths = [[files[name] for name in block] for block in blocks]
            with patch.object(compare.profile_storage, "summarize", lambda x: x["summary"]):
                return compare.report({"write": paths}, [], [], None)

        self.assertEqual(len(report()["runs"]), 9)
        runs["C1"]["source"]["backend_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "Non-matching"):
            report()
        runs["C1"]["source"]["backend_sha256"] = "same"
        runs["C1"]["started_utc"] = runs["B1"]["started_utc"]
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            report()
        blocks[-1][-1] = "B0"
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            report()

    def test_safety_stop_requires_cleanup_and_keeps_only_observed_data(self):
        safety = {"mem_available_min_bytes": 485 * 1024**2}
        meta = dict(guarded=True, reference_unchanged=True, cleaned=True)
        data = dict(
            complete=False,
            passed=False,
            generator="ssh",
            storage_topology="shared",
            storage_meta=meta,
            started_utc="start",
            finished_utc="end",
            runs=[dict(complete=False, host=safety)],
        )
        self.assertEqual(compare.interrupted(data)["windows"], [])
        self.assertEqual(compare.interrupted(data)["safety"], safety)
        meta["cleaned"] = False
        with self.assertRaises(ValueError):
            compare.interrupted(data)
        meta["cleaned"] = True
        safety["mem_available_min_bytes"] = 512 * 1024**2
        with self.assertRaises(ValueError):
            compare.interrupted(data)
