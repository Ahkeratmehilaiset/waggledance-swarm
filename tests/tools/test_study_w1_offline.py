"""Run Study-W1 synthetic tests in isolated interpreters with no project imports."""
from pathlib import Path
import subprocess
import sys
import unittest


SUITE = Path(__file__).resolve().parents[2] / "tools" / "study_w1" / "tests"


class StudyW1Offline(unittest.TestCase):
    def test_synthetic_bundle(self):
        lanes = sorted({file.parent for file in SUITE.glob("*/test_*.py")})
        self.assertTrue(lanes, "no Study-W1 test files")
        for lane in lanes:
            with self.subTest(lane=lane.name):
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", str(lane)],
                    cwd=SUITE.parent, capture_output=True, text=True, timeout=180,
                )
                logs = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, logs)
                self.assertRegex(logs, r"Ran [1-9]\d* tests?\b")
                self.assertNotIn("skipped=", logs)
