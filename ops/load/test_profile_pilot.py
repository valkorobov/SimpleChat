"""Guardrails for the external Raspberry Pi driver. No network or Docker access."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import profile_pilot as pilot


class ProfilePilotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dest = Path(temp.name)
        self.argv = [
            "pilot",
            "--ssh",
            "test",
            "--root",
            "test",
            "--output-dir",
            str(self.dest),
            "--series",
        ]

    def launch(self, *args):
        with (
            patch("sys.argv", self.argv + list(args)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            pilot.main()

    def test_orders_and_resume_only_at_block_boundary(self):
        with patch.object(pilot, "measure") as run:
            self.launch("read", "mixed", "control", "fast", "background")
            names = [c.args[2] for c in run.call_args_list]
            self.assertEqual(len(set(names)), 42)
            self.assertEqual(
                names[:6], ["read1B", "read1C", "read2C", "read2B", "read3B", "read3C"]
            )
            self.assertEqual(
                names[-6:],
                [
                    "background1On",
                    "background1Off",
                    "background2Off",
                    "background2On",
                    "background3On",
                    "background3Off",
                ],
            )
            run.reset_mock()
            self.launch("read", "mixed", "--start-block", "6")
            self.assertEqual([c.args[2] for c in run.call_args_list], names[10:24])
            run.reset_mock()
            self.launch("fast", "--block", "4")
            self.assertEqual([c.args[3] for c in run.call_args_list], list("CB"))

    def test_incomplete_measurement_stops_before_next_stand_and_prevents_overwrite(self):
        def interrupt(argv, env, check):
            self.assertIn("--guard-simplechat", argv)
            self.assertIn("--strict", argv)
            self.assertIn("--profile-stop-after-warmup", argv)
            self.assertIn("--profile-background-pair", argv)
            self.assertEqual(env["LOAD_PROFILE_OWNER"], "identity")
            Path(argv[-1]).write_text(json.dumps({"complete": False}))
            return pilot.subprocess.CompletedProcess(argv, 1)

        with patch("subprocess.run", side_effect=interrupt) as run:
            with self.assertRaisesRegex(RuntimeError, "background2Off"):
                self.launch("background", "--block", "2")
            with self.assertRaises(FileExistsError):
                self.launch("background", "--block", "2")
            run.assert_called_once()

    def test_no_multi_series_block_selection(self):
        with contextlib.redirect_stderr(io.StringIO()), patch.object(pilot, "measure") as run:
            with self.assertRaises(SystemExit):
                self.launch("read", "fast", "--block", "3")
            run.assert_not_called()

    def test_direct_identity_requires_go_profile_in_background(self):
        def wrong_build(argv, env, check):
            self.assertEqual(env["LOAD_PROFILE_OWNER"], "identity")
            Path(argv[-1]).write_text(
                json.dumps(dict(complete=True, profile_impl="identity", profile_owner="identity"))
            )
            return pilot.subprocess.CompletedProcess(argv, 0)

        with patch("subprocess.run", side_effect=wrong_build) as run:
            with self.assertRaisesRegex(RuntimeError, "read2C"):
                self.launch("read", "--block", "2")
            run.assert_called_once()
