import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tinyasr.analyze import errors, mixed, read_run, score, score_golos, tokens


class AnalysisTest(unittest.TestCase):
    def test_public_comparison_uses_the_same_24_clips_and_no_prompt(self):
        rows = [
            {"file": f"{group}-{i:02}", "words": 2, "edits": 1, "seconds": 1, "prompt": False}
            for group in ("crowd", "farfield")
            for i in range(12)
        ]
        run = {"startup": {"threads": 4, "beam": 1}, "observations": rows}
        score_golos(run, threads=4, beam=1)
        self.assertEqual(run["total"]["n"], 24)
        self.assertEqual(run["farfield"]["words"], 24)
        with self.assertRaises(ValueError):
            score_golos(run, threads=4, beam=4)
        rows[0]["prompt"] = True
        with self.assertRaises(ValueError):
            score_golos(run, threads=4, beam=1)
        rows[0] = rows[1]
        with self.assertRaises(ValueError):
            score_golos(run, threads=4, beam=1)

    def test_interrupted_is_separate_and_requires_cleanup(self):
        row = {
            "duration_s": 30,
            "cpu_s": {"stack": 15},
            "rpc": {},
            "milliseconds": {"send": {"n": 150}},
            "private": "omit",
        }
        report = {
            "series": "asr",
            "complete": False,
            "passed": False,
            "connections": 102,
            "rtt_ms": {},
            "storage": {"reference_unchanged": True, "cleaned": True},
            "windows": dict.fromkeys(("connect", "stable", "A1", "B1"), row),
        }
        with self.assertRaises(ValueError):
            mixed(report)
        result = mixed(report, interrupted=True)
        self.assertNotIn("omit", str(result))
        self.assertEqual(result["windows"]["A1"]["stack_cpu_pct"], 50)
        report["complete"] = True
        with self.assertRaises(ValueError):
            mixed(report)
        report["windows"].update(B2=row, A2=row)
        self.assertTrue(mixed(report)["complete"])
        report["storage"]["cleaned"] = False
        with self.assertRaises(ValueError):
            mixed(report)

    def test_scoring(self):
        self.assertEqual(tokens("Ёжик, git-версия 2!"), ["ежик", "git", "версия", "2"])
        self.assertEqual(errors(["а", "б", "в"], ["а", "г"]), 2)
        self.assertEqual(errors([], ["привет"]), 1)
        self.assertEqual(errors(["а", "б"], []), 2)
        self.assertEqual(errors(tokens("чей-то дом"), tokens("чей то дом")), 0)
        rows = [{"seconds": 2, "words": 4, "edits": 1}, {"seconds": 4, "words": 1, "edits": 0}]
        self.assertEqual(
            score(rows),
            {"n": 2, "exact": 1, "words": 5, "edits": 1, "wer_pct": 20.0, "median_s": 3.0},
        )

    def test_guard_and_redaction(self):
        with TemporaryDirectory() as root:
            data = Path(root) / "test.jsonl"
            lines = [
                {"threads": 1},
                {"file": "clip", "text": "Скрытый текст", "seconds": 5, "cpu_s": 3},
            ]
            data.write_text("".join(json.dumps(line) + "\n" for line in lines))
            with self.assertRaises(ValueError):
                read_run(data, {"clip": "пример"})
            with data.open("a") as out:
                print(json.dumps({"reference_unchanged": 19}), file=out)
            result = read_run(data, {"clip": "этот текст"})
            row = result["observations"][0]
            self.assertNotIn("text", row)
            self.assertEqual((row["edits"], row["cpu_pct"]), (1, 60.0))
