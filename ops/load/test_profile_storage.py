import unittest

from profile_storage import around, occupied, overlap_ms, pair_changes


class TestProfileStorage(unittest.TestCase):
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
