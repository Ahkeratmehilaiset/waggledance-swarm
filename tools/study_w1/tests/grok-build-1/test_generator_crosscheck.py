"""Cross-check of the declarative I1 generator.

Default path is Path(__file__).resolve().parents[2] / wd_study_gen_i1.py.
WD_STUDY_GEN_I1 may point at a peer generator. No operator_map sidecar.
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

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[2]
GEN_PATH = Path(os.environ.get("WD_STUDY_GEN_I1", ROOT / "wd_study_gen_i1.py"))
SEED = "0123456789abcdef" * 4
NN = {"op": "non_null", "items": {"stream": "inputs"}}
MARKERS = (
    "isolated_fault_source",
    "reference_modules",
    "author_family",
    "operator_map",
    '"stale"',
    '"dedup"',
    '"inclusive"',
    '"denominator"',
    '"strict_only"',
    '"sum_first"',
    '"param"',
)


def load_gen():
    spec = importlib.util.spec_from_file_location("wd_study_gen_i1_peer", GEN_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["wd_study_gen_i1_peer"] = module
    spec.loader.exec_module(module)
    return module


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def external_doc():
    present = {"op": "sum", "items": NN}
    distinct = {"op": "sum", "items": {"op": "unique", "items": NN}}
    return {
        "schema": "wd.study.template.v1",
        "templates": [
            {
                "class_id": "external_present_total",
                "author_family": "external",
                "description": "A total of present readings versus a total of distinct present readings.",
                "params": {},
                "correct": "The result is the sum of the present inputs.",
                "mutant": "The result is the sum of the distinct present inputs.",
                "correct_expr": present,
                "mutant_expr": distinct,
            },
            {
                "class_id": "external_scaled_present_total",
                "author_family": "external",
                "description": "The same totals, each multiplied by a declared scale.",
                "params": {"scale": [3, 3]},
                "correct": "The result is {scale} times the sum of the present inputs.",
                "mutant": "The result is {scale} times the sum of the distinct present inputs.",
                "correct_expr": {"op": "mul", "a": present, "b": {"param": "scale"}},
                "mutant_expr": {"op": "mul", "a": distinct, "b": {"param": "scale"}},
            },
        ],
    }


def write_doc(path, doc):
    path.write_text(json.dumps(doc), encoding="utf-8")
    return sha256(path)


def module_body(mod):
    source = mod["source"]
    if isinstance(source, str):
        source = json.loads(source)
    return source


def depends_on(mod):
    body = module_body(mod)
    if "depends_on" in body:
        return body["depends_on"]
    return mod.get("depends_on")


class GeneratorCrosscheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gen = load_gen()

    def _require_declarative(self):
        self.assertTrue(
            hasattr(self.gen, "replay_public_trace"),
            "peer generator has no replay_public_trace",
        )

    def _generate(self, templates_path, root, templates_sha, n_w=4, n_l=4):
        return self.gen.generate_study_dataset(
            seed_hex=SEED,
            templates_path=templates_path,
            templates_sha256=templates_sha,
            tasks_out=root / "tasks",
            key_out=root / "key",
            n_w=n_w,
            n_l=n_l,
            leak_n=8,
        )

    def test_sha_mismatch_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "templates.json"
            digest = write_doc(path, external_doc())
            self.assertEqual(len(digest), 64)
            with self.assertRaises(ValueError):
                self._generate(path, root, "0" * 64)
            self.assertFalse((root / "tasks").exists())
            self.assertFalse((root / "key").exists())

    def test_nested_template_key_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = external_doc()
            doc["templates"][0]["nested"] = {"hidden": "x"}
            path = root / "nested.json"
            with self.assertRaises(ValueError):
                self._generate(path, root, write_doc(path, doc))
            self.assertFalse((root / "tasks").exists())
            self.assertFalse((root / "key").exists())

    def test_identical_expressions_write_nothing(self):
        self._require_declarative()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = external_doc()
            for row in doc["templates"]:
                row["mutant_expr"] = row["correct_expr"]
            path = root / "vacuous.json"
            with self.assertRaises(ValueError) as caught:
                self._generate(path, root, write_doc(path, doc))
            self.assertIn("failed semantic check", str(caught.exception))
            self.assertFalse((root / "tasks").exists())
            self.assertFalse((root / "key").exists())

    def test_external_2a_has_no_map_and_public_has_no_fault_marker(self):
        self._require_declarative()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "external-2a.json"
            digest = write_doc(path, external_doc())
            manifest = self._generate(path, root, digest, n_w=8, n_l=8)
            self.assertEqual(manifest["templates_sha256"], digest)
            self.assertFalse(manifest.get("operator_map_sha256"))
            public_text = "\n".join(
                item.read_text(encoding="utf-8")
                for item in (root / "tasks").rglob("*")
                if item.is_file()
            )
            self.assertNotIn(SEED, public_text)
            for marker in MARKERS:
                self.assertNotIn(marker, public_text)
            totals = {"W": 0, "L": 0}
            faults = {"W": 0, "L": 0}
            examples = 0
            seen = set()
            for task_path in sorted((root / "tasks" / "tasks").glob("*.json")):
                pub = json.loads(task_path.read_text(encoding="utf-8"))
                ora = json.loads((root / "key" / "oracles" / task_path.name).read_text(encoding="utf-8"))
                regime = pub["regime"]
                totals[regime] += 1
                modules = pub["modules"]
                self.assertGreaterEqual(len(modules), 5)
                self.assertLessEqual(len(modules), 11)
                self.assertNotEqual(len(modules), 4)
                links = [depends_on(mod) for mod in modules]
                if regime == "W":
                    self.assertTrue(all(link is None for link in links))
                else:
                    self.assertIsNone(links[0])
                    for index, link in enumerate(links[1:], start=1):
                        self.assertEqual(link, modules[index - 1]["module_id"])
                for example in pub.get("public_examples") or []:
                    examples += 1
                    self.assertEqual(self.gen.replay_public_trace(pub, example), example["expected"])
                    self.assertEqual(
                        self.gen.evaluate_module_trace(
                            ora["reference_modules"], example["module_id"], example["inputs"]
                        ),
                        example["expected"],
                    )
                last_id = modules[-1]["module_id"]
                for fault in ora["faults"]:
                    faults[regime] += 1
                    seen.add(fault["class_id"])
                    witness = fault["witness"]
                    if regime == "L":
                        self.assertEqual(witness["module_id"], last_id)
                    else:
                        self.assertEqual(witness["module_id"], fault["target_module_id"])
                    self.assertEqual(
                        self.gen.evaluate_module_trace(
                            ora["reference_modules"], witness["module_id"], witness["inputs"]
                        ),
                        witness["expected"],
                    )
                    self.assertNotEqual(
                        self.gen.replay_public_trace(pub, witness),
                        witness["expected"],
                    )
            self.assertEqual(totals, {"W": 8, "L": 8})
            self.assertGreater(faults["W"], 0)
            self.assertGreater(faults["L"], 0)
            self.assertGreater(examples, 0)
            self.assertEqual(seen, {"external_present_total", "external_scaled_present_total"})


if __name__ == "__main__":
    unittest.main()
