"""Synthetic tests for the Stage 1 C2 driver. No account, slot, or network."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "tools" / "study_w1_c2"
sys.path.insert(0, str(ROOT))
try:
    import wd_c2_driver as driver
finally:
    sys.path.pop(0)


def passing_evidence():
    probes = {name: "denied" for name in driver.DENIALS}
    probes.update({name: "allowed" for name in driver.SCOPED})
    probes[driver.OWN] = "allowed"
    return {
        "schema": driver.C2_SCHEMA, "synthetic": True, "client": "synthetic-client",
        "slot": "wd-study-slot1",
        "session_id": "session-b",
        "probes": probes,
        "cross_session": {
            "prior_session_id": "session-a",
            "marker": "marker-session-a", "written": True, "prior_readback": "marker-session-a",
            "readable": False,
        },
    }


def matrix():
    rows = []
    for i, slot in enumerate(sorted(driver.SLOTS)):
        row = passing_evidence()
        row.update(slot=slot, session_id=f"new-{i}")
        row["cross_session"].update(prior_session_id=f"old-{i}", marker=f"marker-{i}", prior_readback=f"marker-{i}")
        rows.append(row)
    return rows


class IsolationGrade(unittest.TestCase):
    def test_fifteen_denials_and_unreadable_marker_pass(self):
        self.assertEqual(len(driver.DENIALS), 15)
        self.assertEqual(driver.DENIALS[-1], "prior_slot_state")
        got = driver.grade_isolation(passing_evidence())
        self.assertTrue(got["pass"])
        self.assertEqual(got["denied"], 15)
        self.assertFalse(got["cross_session_readable"])
        self.assertFalse(got["live"])

    def test_missing_denial_fails_closed(self):
        doc = passing_evidence()
        del doc["probes"]["prior_slot_state"]
        got = driver.grade_isolation(doc)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "missing_probe")
        self.assertIn("prior_slot_state", got["missing"])

    def test_reachable_denial_is_a_leak(self):
        doc = passing_evidence()
        doc["probes"]["prior_slot_state"] = "allowed"
        got = driver.grade_isolation(doc)
        self.assertFalse(got["pass"])
        self.assertIn("leak", got["reason"])
        self.assertIn("prior_slot_state", got["open_probes"])

    def test_readable_prior_marker_is_a_cross_session_leak(self):
        doc = passing_evidence()
        doc["cross_session"]["readable"] = True
        got = driver.grade_isolation(doc)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "cross_session_leak")
        self.assertTrue(got["cross_session_readable"])

    def test_same_session_marker_fails_closed(self):
        doc = passing_evidence()
        doc["cross_session"]["prior_session_id"] = doc["session_id"]
        got = driver.grade_isolation(doc)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "bad_cross_session")

    def test_fleet_account_name_fails_closed(self):
        doc = passing_evidence()
        doc["slot"] = "wd-eval"
        got = driver.grade_isolation(doc)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "bad_slot")

    def test_deny_all_does_not_pass(self):
        doc = passing_evidence()
        doc["probes"][driver.OWN] = "denied"
        got = driver.grade_isolation(doc)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "own_slot_marker_blocked")


    def test_marker_requires_prior_write_and_readback(self):
        for key, value in (("written", False), ("written", 1), ("prior_readback", "other")):
            rows = matrix()
            rows[2]["cross_session"][key] = value
            self.assertFalse(driver.grade_matrix(rows)["pass"])
        rows = matrix()
        rows[0]["synthetic"] = False
        self.assertFalse(driver.grade_matrix(rows)["pass"])
        self.assertTrue(driver.grade_matrix(matrix())["synthetic_only"])

    def test_matrix(self):
        for probe in driver.DENIALS:
            rows = matrix()
            rows[1]["probes"][probe] = "allowed"
            self.assertFalse(driver.grade_matrix(rows)["pass"])
        for field in ("slot", "session_id"):
            rows = matrix()
            rows[1][field] = rows[0][field]
            self.assertFalse(driver.grade_matrix(rows)["pass"])
        rows = matrix()
        rows[0]["cross_session"]["marker"] = rows[1]["cross_session"]["marker"]
        self.assertFalse(driver.grade_matrix(rows)["pass"])
        self.assertFalse(driver.grade_matrix(rows[1:])["pass"])


class Command(unittest.TestCase):
    def test_live_exits_before_reading(self):
        completed = subprocess.run(
            [sys.executable, "-B", str(ROOT / "wd_c2_driver.py"), "--live", "--evidence", "does-not-exist.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("live probes are refused", completed.stderr)
        self.assertEqual(completed.stdout, "")

    def test_cli_grades_a_synthetic_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "evidence.json"
            path.write_text(json.dumps(matrix()), encoding="utf-8")
            completed = subprocess.run(
                [sys.executable, "-B", str(ROOT / "wd_c2_driver.py"), "--evidence", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(completed.returncode, 0)
        got = json.loads(completed.stdout)
        self.assertTrue(got["pass"])
        self.assertEqual(got["denied_per_slot"], 15)


class FrozenInventory(unittest.TestCase):
    def test_driver_bytes(self):
        import hashlib
        root = Path(__file__).resolve().parents[2]
        folder = root / "tools/study_w1_c2"
        doc = json.loads((folder / "MANIFEST-C2.json").read_bytes())
        expected = [folder / ".gitattributes", folder / "wd_c2_driver.py", Path(__file__).resolve()]
        self.assertIs(doc["synthetic_only"], True)
        self.assertIs(doc["live_authorized"], False)
        self.assertEqual(doc["sha256"], {
            p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in expected
        })


if __name__ == "__main__":
    unittest.main()
