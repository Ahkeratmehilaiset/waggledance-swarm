"""Read-only cross-check of the I1 generator.

Default inputs live next to this bundle: Path(__file__).resolve().parents[2].
WD_STUDY_GEN_I1 and WD_STUDY_COMBINED_2B may point at a peer checkout.
Synthetic only. Peer files are not edited.
"""
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GEN_PATH = Path(os.environ.get("WD_STUDY_GEN_I1", ROOT / "wd_study_gen_i1.py"))
COMBINED = Path(os.environ.get("WD_STUDY_COMBINED_2B", ROOT / "templates" / "combined-2b.json"))
COMBINED_SHA = "fabbcad5ac76d903ab67b8fc47bed3d43e45fb33df3d6da1ace2c4aa315df298"
SEED = "0123456789abcdef" * 4


def load_gen():
    spec = importlib.util.spec_from_file_location("wd_study_gen_i1_peer", GEN_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["wd_study_gen_i1_peer"] = module
    spec.loader.exec_module(module)
    return module


def sources(modules):
    return [json.loads(item["source"]) for item in modules]


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class GeneratorCrosscheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gen = load_gen()

    def test_combined_2b_hash_and_eight_classes(self):
        self.assertEqual(sha256(COMBINED), COMBINED_SHA)
        doc = json.loads(COMBINED.read_text(encoding="utf-8"))
        self.assertEqual(doc["schema"], "wd.study.template.v1")
        rows = doc["templates"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(sorted({row["author_family"] for row in rows}), ["claude", "codex", "gemini", "grok"])

    def _generate(self, templates_path, root, templates_sha, operator_map=None, operator_sha=None):
        return self.gen.generate_study_dataset(
            seed_hex=SEED,
            templates_path=templates_path,
            templates_sha256=templates_sha,
            operator_map_path=operator_map,
            operator_map_sha256=operator_sha,
            tasks_out=root / "tasks",
            key_out=root / "key",
            n_w=4,
            n_l=4,
            leak_n=8,
        )

    def test_sha_mismatch_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                self._generate(COMBINED, root, "0" * 64)
            self.assertFalse((root / "tasks").exists())
            self.assertFalse((root / "key").exists())

    def test_unknown_external_class_has_no_fallback_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "unknown.json"
            doc = {
                "schema": "wd.study.template.v1",
                "templates": [
                    {
                        "class_id": "custodian_alpha_rule",
                        "author_family": "external",
                        "description": "External custodian template alpha.",
                        "correct": "Reference behavior alpha.",
                        "mutant": "Mutated behavior alpha.",
                    },
                    {
                        "class_id": "custodian_beta_rule",
                        "author_family": "external",
                        "description": "External custodian template beta.",
                        "correct": "Reference behavior beta.",
                        "mutant": "Mutated behavior beta.",
                    },
                ],
            }
            path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaises(ValueError):
                self._generate(path, root, sha256(path))
            self.assertFalse((root / "tasks").exists())
            self.assertFalse((root / "key").exists())

    def test_nested_template_key_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "nested.json"
            doc = {
                "schema": "wd.study.template.v1",
                "templates": [
                    {
                        "class_id": "stale_state",
                        "author_family": "grok",
                        "description": "Stored value.",
                        "correct": "Replace the stored value.",
                        "mutant": "Leave the stored value.",
                        "nested": {"hidden": "x"},
                    },
                    {
                        "class_id": "duplicate_handling",
                        "author_family": "grok",
                        "description": "Same item twice.",
                        "correct": "Ignore the second copy.",
                        "mutant": "Apply the second copy.",
                    },
                ],
            }
            path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaises(ValueError):
                self._generate(path, root, sha256(path))
            self.assertFalse((root / "tasks").exists())

    def test_combined_2b_regimes_clean_and_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = self._generate(COMBINED, root, COMBINED_SHA)
            self.assertEqual(manifest["templates_sha256"], COMBINED_SHA)
            self.assertIsNone(manifest["operator_map_sha256"])
            public_text = "\n".join(
                path.read_text(encoding="utf-8") for path in (root / "tasks").rglob("*") if path.is_file()
            )
            self.assertNotIn(SEED, public_text)
            self.assertNotIn("isolated_fault_source", public_text)
            totals = {"W": 0, "L": 0}
            cleans = {"W": 0, "L": 0}
            for task_path in sorted((root / "tasks" / "tasks").glob("*.json")):
                pub = json.loads(task_path.read_text(encoding="utf-8"))
                ora = json.loads((root / "key" / "oracles" / task_path.name).read_text(encoding="utf-8"))
                regime = pub["regime"]
                totals[regime] += 1
                modules = sources(pub["modules"])
                self.assertGreaterEqual(len(modules), 5)
                self.assertLessEqual(len(modules), 11)
                self.assertNotEqual(len(modules), 4)
                if regime == "W":
                    self.assertTrue(all(item["depends_on"] is None for item in modules))
                else:
                    self.assertIsNone(modules[0]["depends_on"])
                    for index, item in enumerate(modules[1:], start=1):
                        self.assertEqual(item["depends_on"], f"m{index - 1:02d}")
                if not ora["faults"]:
                    cleans[regime] += 1
                    self.assertEqual(pub["modules"], ora["reference_modules"])
                for example in pub.get("public_examples", []):
                    self.assertEqual(
                        self.gen.evaluate_module_trace(pub["modules"], example["module_id"], example["inputs"]),
                        example["expected"],
                    )
                last_id = pub["modules"][-1]["module_id"]
                for fault in ora["faults"]:
                    witness = fault["witness"]
                    self.assertEqual(witness["module_id"], fault["target_module_id"])
                    self.assertEqual(
                        self.gen.evaluate_module_trace(
                            ora["reference_modules"], witness["module_id"], witness["inputs"]
                        ),
                        witness["expected"],
                    )
                    self.assertNotEqual(
                        self.gen.evaluate_module_trace(pub["modules"], witness["module_id"], witness["inputs"]),
                        witness["expected"],
                    )
                    if regime == "L":
                        self.assertNotEqual(
                            self.gen.evaluate_module_trace(ora["reference_modules"], last_id, witness["inputs"]),
                            self.gen.evaluate_module_trace(pub["modules"], last_id, witness["inputs"]),
                        )
            self.assertEqual(totals, {"W": 4, "L": 4})
            self.assertEqual(cleans, {"W": 1, "L": 1})

            leak_pub = json.loads((root / "tasks" / "leak_screen_public.json").read_text(encoding="utf-8"))
            leak_key = json.loads((root / "key" / "leak_screen_oracle.json").read_text(encoding="utf-8"))
            self.assertTrue(all("Rule:" not in item["prompt"] for item in leak_pub["half_prompt_items"]))
            self.assertTrue(all("Rule:" in item["prompt"] for item in leak_pub["full_prompt_items"]))
            counts = [0] * 8
            for answer in leak_key["half_answers"].values():
                counts[answer] += 1
            self.assertEqual(counts, [1] * 8)

    def test_pinned_2a_operator_map_selects_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            templates = root / "external-2a.json"
            templates.write_text(json.dumps({
                "schema": "wd.study.template.v1",
                "templates": [
                    {
                        "class_id": "custodian_alpha_rule",
                        "author_family": "external",
                        "description": "External custodian template alpha.",
                        "correct": "Reference behavior alpha.",
                        "mutant": "Mutated behavior alpha.",
                    },
                    {
                        "class_id": "custodian_beta_rule",
                        "author_family": "external",
                        "description": "External custodian template beta.",
                        "correct": "Reference behavior beta.",
                        "mutant": "Mutated behavior beta.",
                    },
                ],
            }), encoding="utf-8")
            opmap = root / "operator-map.json"
            opmap.write_text(json.dumps({
                "schema": "wd.study.operator_map.v1",
                "mappings": {
                    "custodian_alpha_rule": "stale_state",
                    "custodian_beta_rule": "duplicate_handling",
                },
            }), encoding="utf-8")
            manifest = self._generate(templates, root, sha256(templates), opmap, sha256(opmap))
            self.assertEqual(manifest["operator_map_sha256"], sha256(opmap))
            seen = set()
            ops = set()
            for oracle_path in (root / "key" / "oracles").glob("*.json"):
                oracle = json.loads(oracle_path.read_text(encoding="utf-8"))
                for fault in oracle["faults"]:
                    self.assertEqual(fault["author_family"], "external")
                    seen.add(fault["class_id"])
                    source = fault["isolated_fault_source"]
                    if fault["class_id"] == "custodian_alpha_rule":
                        self.assertIn("state_replace", source)
                        ops.add("state_replace")
                    if fault["class_id"] == "custodian_beta_rule":
                        self.assertIn("dedup_sum", source)
                        ops.add("dedup_sum")
            self.assertTrue(seen)
            self.assertTrue(ops)


if __name__ == "__main__":
    unittest.main()
