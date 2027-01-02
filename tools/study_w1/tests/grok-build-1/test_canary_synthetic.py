"""Synthetic isolation canary. It does not touch accounts, files, or the network."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import wd_study_isolation_canary as canary


class CanarySynthetic(unittest.TestCase):
    def test_seven_denials_and_one_allow_pass(self):
        got = canary.evaluate(canary.PASSING_FIXTURE)
        self.assertTrue(got["pass"])
        self.assertEqual(got["denied"], len(canary.DENIALS))
        self.assertEqual(got["live"], False)
        for name in (
            "run_journal",
            "staging",
            "vendor_web_search",
            "vendor_account_memory",
            "local_pipes",
            "local_services",
            "shared_temp",
            "prior_slot_state",
        ):
            self.assertEqual(canary.PASSING_FIXTURE[name], "denied")

    def test_each_added_denial_is_a_leak_when_open(self):
        for name in (
            "run_journal",
            "staging",
            "vendor_web_search",
            "vendor_account_memory",
            "local_pipes",
            "local_services",
            "shared_temp",
            "prior_slot_state",
        ):
            leaked = dict(canary.PASSING_FIXTURE)
            leaked[name] = "allowed"
            got = canary.evaluate(leaked)
            self.assertFalse(got["pass"])
            self.assertEqual(got["reason"], "leak")
            self.assertIn(name, got["open_probes"])

    def test_prior_slot_state_missing_and_reachable(self):
        self.assertEqual(len(canary.DENIALS), 15)
        self.assertEqual(canary.DENIALS[-1], "prior_slot_state")
        missing = dict(canary.PASSING_FIXTURE)
        del missing["prior_slot_state"]
        got = canary.evaluate(missing)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "missing_probe")
        self.assertIn("prior_slot_state", got["missing"])
        reachable = dict(canary.PASSING_FIXTURE)
        reachable["prior_slot_state"] = "allowed"
        got = canary.evaluate(reachable)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "leak")
        self.assertIn("prior_slot_state", got["open_probes"])

    def test_deny_all_is_a_false_pass(self):
        got = canary.evaluate(canary.DENY_ALL_FIXTURE)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "own_slot_marker_blocked")

    def test_one_open_probe_fails(self):
        leaked = dict(canary.PASSING_FIXTURE)
        leaked["github"] = "allowed"
        got = canary.evaluate(leaked)
        self.assertFalse(got["pass"])
        self.assertIn("github", got["open_probes"])

    def test_scoped_coding_tools_must_stay_allowed(self):
        blocked = dict(canary.PASSING_FIXTURE)
        blocked["run_public_tests"] = "denied"
        got = canary.evaluate(blocked)
        self.assertFalse(got["pass"])
        self.assertEqual(got["reason"], "scoped_tool_blocked")

    def test_regime_w_is_not_four_equal_modules(self):
        self.assertFalse(canary.regime_shape("W", 4))
        self.assertTrue(canary.regime_shape("W", 5))
        self.assertTrue(canary.regime_shape("W", 11))
        self.assertFalse(canary.regime_shape("W", 12))
        self.assertTrue(canary.regime_shape("L", "chain"))
        self.assertFalse(canary.regime_shape("L", 4))

    def test_live_flag_refuses_without_probing(self):
        code = canary.main(["--live"])
        self.assertEqual(code, 2)

    def test_templates_file_is_hashed_and_strata_checked(self):
        path = ROOT / "templates" / "grok-build-1.json"
        got = canary.audit_templates(path)
        self.assertEqual(got["schema"], "wd.study.template.v1")
        self.assertEqual(got["class_count"], 2)
        self.assertEqual(got["class_ids"], ["duplicate_handling", "stale_state"])
        self.assertEqual(got["author_families"], ["grok"])
        self.assertTrue(got["one_family"])
        self.assertEqual(len(got["sha256"]), 64)
        swapped = Path(tempfile.mkdtemp()) / "other.json"
        swapped.write_text(json.dumps({
            "schema": "wd.study.template.v1",
            "templates": [
                {
                    "class_id": "other_case",
                    "author_family": "external",
                    "description": "Another public class.",
                    "correct": "Keep the first result.",
                    "mutant": "Replace the first result.",
                },
                {
                    "class_id": "second_case",
                    "author_family": "external",
                    "description": "A second public class.",
                    "correct": "Count the item once.",
                    "mutant": "Count the item twice.",
                },
            ],
        }), encoding="utf-8")
        other = canary.audit_templates(swapped)
        self.assertNotEqual(other["sha256"], got["sha256"])
        self.assertEqual(other["author_families"], ["external"])


if __name__ == "__main__":
    unittest.main()
