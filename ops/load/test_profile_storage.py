import unittest

import topology
from profile_storage import (
    around,
    instance_observations,
    occupied,
    overlap_ms,
    pair_changes,
    topology_metadata,
)


def stand_report(mode):
    instances = topology.instances(mode)
    chat = topology.destination(mode, "chat")
    settings = dict(fsync="on", synchronous_commit="on", full_page_writes="on")
    return {
        "storage_topology": mode,
        "storage_meta": {
            "topology": mode,
            "instances": {k: {"owners": list(v)} for k, v in instances.items()},
        },
        "runs": [
            {
                "storage": {
                    "chat_instance": chat,
                    "instances": {
                        k: dict(owners=list(v), settings=settings.copy())
                        for k, v in instances.items()
                    },
                    "settings": settings,
                }
            }
        ],
    }


class TestProfileStorage(unittest.TestCase):
    def test_ownership_durability_and_checkpoint_completion(self):
        for mode in ("shared", "chat", "chat-notifications"):
            with self.subTest(mode=mode):
                report = stand_report(mode)
                done = dict.fromkeys(topology.instances(mode), 1)
                done["db"] = 0
                report["checkpoint_wait"] = {"done": done, "seconds": 720, "complete": False}
                stats = topology_metadata(report)
                self.assertEqual(stats["chat_instance"], topology.destination(mode, "chat"))
                self.assertEqual(stats["instance_settings"].keys(), done.keys())
                self.assertFalse(stats["checkpoint_wait"]["complete"])
                report["checkpoint_wait"]["complete"] = True
                with self.assertRaisesRegex(ValueError, "checkpoint"):
                    topology_metadata(report)
                del report["checkpoint_wait"]
                settings = report["runs"][0]["storage"]["instances"]["db"]["settings"]
                settings["fsync"] = "off"
                with self.assertRaises(ValueError):
                    topology_metadata(report)
                settings["fsync"] = "on"
                report["storage_meta"]["instances"]["db"]["owners"] = []
                with self.assertRaisesRegex(ValueError, "owners"):
                    topology_metadata(report)

    def test_waits_and_checkpoints_keep_instance_boundaries(self):
        storage = stand_report("chat")["runs"][0]["storage"]
        storage["phases"] = {"offer": 1000, "responses": 4000}
        storage["instances"]["db"]["checkpoint_events"] = [{"at_us": 2000, "event": "start"}]
        storage["instances"]["db-chat"]["checkpoint_events"] = None
        storage["samples"] = [
            {
                "instances": {
                    name: {
                        "activity_start_us": 1300,
                        "activity_end_us": 1800,
                        "waits": {wait: 1},
                        "chains": {},
                    }
                    for name, wait in (
                        ("db", "sc_notifications/active/IO.WalInitSync"),
                        ("db-chat", "sc_chat_write/active/IO.WalSync"),
                    )
                }
            }
        ]
        tail = {
            "instances": {
                name: dict(wal={}, checkpointer={}, io={"wal": {}}) for name in storage["instances"]
            }
        }
        observed = instance_observations(storage, tail)
        self.assertEqual(observed["db"]["wal_init_sync"][0]["roles"], {"sc_notifications": 1})
        self.assertEqual(observed["db"]["checkpoint_events"][0]["at_ms"], 1)
        self.assertEqual(observed["db-chat"]["wal_init_sync"], [])
        self.assertIsNone(observed["db-chat"]["checkpoint_events"])

    def test_four_slots_touching_and_multiple_commits(self):
        slots = [(0, 10000), (1000, 6000), (1500, 13000), (3000, 3500), (3500, 4000), (5000, 9000)]
        full = occupied(slots, 4)
        self.assertEqual(full, [(3000, 4000), (5000, 6000)])
        self.assertEqual(overlap_ms(full, 3250, 5500), 1.25)
        self.assertEqual(occupied([(10, 11), (11, 12)], 2), [])
        self.assertEqual(occupied([(0, 3), (1, 4), (2, 5)], 1), [(0, 5)])

    def test_bracketing_includes_uncertainty_and_rejects_resets(self):
        def sample(t, w):
            return {"start_us": t, "disk": {"mmcblk0": {"dev": "179:0", "writes": w}}}

        samples = [sample(0, 1), sample(100, 4), sample(200, 2)]
        stats = around(samples, "mmcblk0", 10, 70)
        self.assertEqual(stats["writes"], 3)
        self.assertEqual(stats["extra_ms"], [0.01, 0.03])
        self.assertIsNone(stats["flushes"])
        self.assertIsNone(around(samples, "mmcblk0", 110, 150)["writes"])
        self.assertIsNone(around(samples, "mmcblk0", 50, 230))

    def test_pair_uses_control_as_denominator(self):
        def stand(probe, value):
            return {
                "stand": {"volumes": {"physical": "mmcblk0"}, "binary_sha256": {}},
                "source": {},
                "config": {},
                "complete": True,
                "seconds": 25,
                "session": "go",
                "diagnostics": probe,
                "windows": [
                    {
                        "case": "write",
                        "rate": 10,
                        "http_ms": {"send 201": {"p95": value}},
                        "cpu_s_per_1000": {"responses": 1, "drained": 2},
                        "coordinator_cpu_s": 1,
                        "storage": {"disk": {"mmcblk0": {"write_bytes": 1}}},
                    }
                ],
            }

        a, b = stand(False, 500), stand(True, 400)
        self.assertEqual(pair_changes(a, b)["send_p95_ms"], -20)
        b["complete"] = False
        with self.assertRaises(ValueError):
            pair_changes(a, b)
        b["complete"] = True
        b["session"] = "split"
        with self.assertRaises(ValueError):
            pair_changes(a, b)
        b["session"] = "go"
        a["storage_topology"] = "shared"
        b["storage_topology"] = "chat"
        with self.assertRaises(ValueError):
            pair_changes(a, b)
