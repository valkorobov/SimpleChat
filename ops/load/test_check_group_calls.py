"""Regression checks for group media reports. No Docker or browser required."""

import unittest
from unittest.mock import patch

from check_group_calls import compare, summary


def browser():
    rows = []
    for i in range(3):
        start = {
            "audio": 2,
            "video": int(i > 0),
            "bytesReceived": 2,
            "bytesSent": 2,
            "framesDecoded": 0,
        }
        end = dict(start, bytesReceived=8, bytesSent=4, framesDecoded=4 if i else 0)
        rows.append(
            {
                "before": start,
                "after": end,
                "firstAudioMs": 100,
                "firstVideoMs": 200 if i else None,
            }
        )
    return {"clients": 3, "cameras": 1, "seconds": 1000, "measurements": rows}


def probe():
    received = {
        "audio": 2,
        "video": 2,
        "minSamples": 100,
        "minFrames": 10,
        "recv": 30,
        "sent": 10,
        "paths": ["udp"],
    }
    return {
        "size": 3,
        "mode": "video",
        "route": "auto",
        "scenario": "revoke",
        "duration": 6,
        "receiveMbps": 0.3,
        "publishMbps": 0.1,
        "disconnectMs": 900,
        "blockedOriginalAndRefresh": True,
        "receivers": [received.copy() for _ in range(3)],
        "firstMs": [{"audio": 100, "video": 500} for _ in range(3)],
    }


class CheckGroups(unittest.TestCase):
    @patch("check_group_calls.violations", return_value=[])
    def test_control_requires_matching_stack_and_backend(self, _):
        base = {
            "smoke": False,
            "backend_sha256": "v1",
            "wss": 300,
            "typing": False,
            "presence": False,
            "revision": {},
            "milliseconds": {
                key: {"p95": 10}
                for key in (
                    "steady.send",
                    "steady.display",
                    "steady.list",
                    "steady.history",
                    "catchup_100",
                )
            },
        }
        cpu = {"livekit": 1, "calls": 1, "chat": 1, "realtime": 1}
        media = dict(base, group_call={"cpu_percent": cpu, "clients": 3})
        control = dict(
            base,
            group_control={
                "cpu_percent": cpu,
                "clients": 0,
                "cameras": 0,
                "prepared": 3,
            },
        )
        self.assertIn("4.00", compare(media, control)[-1])
        with self.assertRaises(ValueError):
            compare(media, dict(control, backend_sha256="v2"))
        with self.assertRaises(ValueError):
            compare(media, dict(control, wss=10))

    def test_only_viewers_count_first_frame(self):
        audio, video = summary([browser()])
        self.assertIn("n=3", audio)
        self.assertIn("n=2", video)
        row = browser()
        row["measurements"][2]["after"]["framesDecoded"] = 0
        with self.assertRaises(ValueError):
            summary([row])

    def test_full_stack_must_pass_text_and_media(self):
        row = {"smoke": False, "group_call": browser()}
        with (
            patch("check_group_calls.violations", return_value=["chat failed"]),
            self.assertRaisesRegex(ValueError, "chat failed"),
        ):
            summary([row])
        with patch("check_group_calls.violations", return_value=[]):
            summary([row])
            row["group_call"]["seconds"] = 30
            with self.assertRaises(ValueError):
                summary([row])

    def test_turn_revoke_and_loss_of_control(self):
        for change in (
            {"route": "turn"},
            {"blockedOriginalAndRefresh": False},
            {"scenario": "outage", "disconnectMs": 30001},
            {"scenario": "reconnect", "reconnectMs": float("nan")},
            {"receivers": []},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                summary([probe() | change])

    def test_acceptance_rejects_small_or_slow_samples(self):
        with self.assertRaises(ValueError):
            summary([probe()] * 9, True)
        with self.assertRaises(ValueError):
            summary([probe()] * 9 + [probe() | {"scenario": "leave"}], True)
        rows = [probe() for _ in range(10)]
        rows[0]["firstMs"][0]["audio"] = 2100
        self.assertIn("p95 100.0", summary(rows, True)[0])
        rows[1]["firstMs"][0]["audio"] = 2200
        with self.assertRaises(ValueError):
            summary(rows, True)


if __name__ == "__main__":
    unittest.main()
