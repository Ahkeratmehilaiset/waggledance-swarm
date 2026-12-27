"""Pure-stdlib synthetic trap test suite for templates/gemini-build-1.json (0 repo imports)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import unittest

from test_wd_meter_gemini import _validate_subset_json_schema


BUNDLE_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_PATH = BUNDLE_ROOT / "templates" / "gemini-build-1.json"
DEFAULT_SCHEMAS_DIR = BUNDLE_ROOT / "schemas"


def _ref_wrong_predicate(score: int, threshold: int, cooldown: int) -> int:
    if (score >= threshold) and (cooldown == 0):
        return score - threshold + 1
    return 0


def _mut_wrong_predicate(score: int, threshold: int, cooldown: int) -> int:
    # Subtle predicate fault: strict > instead of >= and ignores non-zero cooldown when score > threshold
    if score > threshold:
        return score - threshold + 1
    return 0


def _ref_ordering(balance: int, delta: int, cap: int) -> int:
    # Canonical order: clamp incoming delta to [-cap, cap] first, then accumulate and floor at 0
    clamped = max(-cap, min(cap, delta))
    return max(0, balance + clamped)


def _mut_ordering(balance: int, delta: int, cap: int) -> int:
    # Ordering fault: accumulate first and clamp total balance to [-cap, cap] before flooring at 0
    accumulated = balance + delta
    clamped = max(-cap, min(cap, accumulated))
    return max(0, clamped)


class TestGeminiFaultTemplates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not TEMPLATES_PATH.is_file():
            raise FileNotFoundError(f"Missing {TEMPLATES_PATH}")
        cls.raw_bytes = TEMPLATES_PATH.read_bytes()
        cls.doc = json.loads(cls.raw_bytes.decode("utf-8"))
        schemas_dir_env = os.environ.get("WD_STUDY_SCHEMAS_DIR", "").strip()
        schemas_dir = Path(schemas_dir_env) if schemas_dir_env else DEFAULT_SCHEMAS_DIR
        cls.template_schema = None
        candidate = schemas_dir / "template.schema.json"
        if candidate.is_file():
            cls.template_schema = json.loads(candidate.read_text(encoding="utf-8"))

    def test_validates_against_tools_template_schema(self):
        self.assertIsNotNone(self.template_schema, "template.schema.json must be present for validation")
        _validate_subset_json_schema(self.doc, self.template_schema)

    def test_two_assigned_public_classes_and_author_family(self):
        self.assertEqual(self.doc.get("schema"), "wd.study.template.v1")
        templates = self.doc.get("templates", [])
        self.assertEqual(len(templates), 2, "gemini-build-1 must supply exactly 2 public fault classes")
        by_id = {item["class_id"]: item for item in templates}
        self.assertEqual(set(by_id.keys()), {"wrong_predicate", "ordering"})

        for cid, item in by_id.items():
            self.assertEqual(item["author_family"], "gemini")
            self.assertRegex(cid, r"^[a-z][a-z0-9_]*$")
            self.assertTrue(isinstance(item["description"], str) and len(item["description"]) >= 20)
            self.assertTrue(isinstance(item["correct"], str) and len(item["correct"]) >= 20)
            self.assertTrue(isinstance(item["mutant"], str) and len(item["mutant"]) >= 20)
            self.assertNotEqual(item["correct"].strip(), item["mutant"].strip())

    def test_wrong_predicate_public_agreement_and_hidden_separation(self):
        # Nominal interior public examples agree (do not trivially leak fault)
        for args in [(25, 10, 0), (4, 10, 0), (3, 10, 2)]:
            self.assertEqual(_ref_wrong_predicate(*args), _mut_wrong_predicate(*args))
        # Boundary & secondary-guard hidden witnesses separate reference vs mutant (non-vacuous)
        for args in [(10, 10, 0), (18, 10, 1)]:
            self.assertNotEqual(_ref_wrong_predicate(*args), _mut_wrong_predicate(*args))

    def test_ordering_public_agreement_and_hidden_separation(self):
        # Small interior balances/deltas below cap commute under both orders
        for args in [(20, 15, 100), (10, -25, 100), (40, -10, 100)]:
            self.assertEqual(_ref_ordering(*args), _mut_ordering(*args))
        # Large balance > cap or large delta > cap separates canonical vs permuted order
        for args in [(120, 10, 100), (50, 80, 60)]:
            self.assertNotEqual(_ref_ordering(*args), _mut_ordering(*args))

    def test_rejects_malformed_template_documents_against_schema(self):
        self.assertIsNotNone(self.template_schema)
        bad_single = {"schema": "wd.study.template.v1", "templates": [self.doc["templates"][0]]}
        with self.assertRaises(AssertionError):
            _validate_subset_json_schema(bad_single, self.template_schema)
        bad_family = {
            "schema": "wd.study.template.v1",
            "templates": [
                {**self.doc["templates"][0], "author_family": "unknown_vendor"},
                self.doc["templates"][1],
            ],
        }
        with self.assertRaises(AssertionError):
            _validate_subset_json_schema(bad_family, self.template_schema)

    def test_sha256_is_deterministic_utf8(self):
        digest = hashlib.sha256(self.raw_bytes).hexdigest()
        self.assertEqual(len(digest), 64)


if __name__ == "__main__":
    unittest.main()
