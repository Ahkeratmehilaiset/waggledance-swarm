"""Pure-stdlib synthetic trap test suite for wd_study_gen_i1.py (0 repo imports, 0 eval/exec)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_wd_meter_gemini import _validate_subset_json_schema


BUNDLE_ROOT = Path(__file__).resolve().parents[2]
GEN_MODULE_PATH = BUNDLE_ROOT / "wd_study_gen_i1.py"
DEFAULT_SCHEMAS_DIR = BUNDLE_ROOT / "schemas"


def _load_gen_module():
    if not GEN_MODULE_PATH.is_file():
        raise FileNotFoundError(f"Missing {GEN_MODULE_PATH}")
    spec = importlib.util.spec_from_file_location("wd_study_gen_i1", GEN_MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load spec for {GEN_MODULE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wd_study_gen_i1"] = mod
    spec.loader.exec_module(mod)
    return mod


def _build_8class_2b_templates_doc() -> dict:
    return {
        "schema": "wd.study.template.v1",
        "templates": [
            {
                "class_id": "boundary",
                "author_family": "codex",
                "description": "Count present readings reaching an inclusive threshold.",
                "correct": "Count each non-null x with x >= threshold.",
                "mutant": "Count each non-null x with x > threshold.",
            },
            {
                "class_id": "aggregation",
                "author_family": "codex",
                "description": "Combine independent nonnegative contributions, ignoring nulls.",
                "correct": "Sum all present values, defaulting to zero.",
                "mutant": "Return the maximum present value, defaulting to zero.",
            },
            {
                "class_id": "missing_value",
                "author_family": "claude",
                "description": "Average the present readings when some readings are absent.",
                "correct": "Floor-divide sum of non-null values by count of non-null values; null if none.",
                "mutant": "Floor-divide sum of non-null values by count of all positions; null if none.",
            },
            {
                "class_id": "unit_conversion",
                "author_family": "claude",
                "description": "Report total duration in seconds from readings given in whole minutes.",
                "correct": "Sum non-null values and multiply by 60, defaulting to zero.",
                "mutant": "Sum non-null values and multiply by 100, defaulting to zero.",
            },
            {
                "class_id": "stale_state",
                "author_family": "grok",
                "description": "Stored value remains old after replacement input arrives.",
                "correct": "Replace stored value with new non-null input.",
                "mutant": "Keep initial stored value unchanged after later inputs arrive.",
            },
            {
                "class_id": "duplicate_handling",
                "author_family": "grok",
                "description": "Same item applied twice when duplicates should be ignored.",
                "correct": "Apply first occurrence of each non-null value and ignore duplicates.",
                "mutant": "Apply duplicate non-null occurrences repeatedly.",
            },
            {
                "class_id": "wrong_predicate",
                "author_family": "gemini",
                "description": "Compound guard predicate weakened on threshold or secondary flag.",
                "correct": "Accept values where x >= threshold and parity/guard condition holds.",
                "mutant": "Accept values where x > threshold while ignoring secondary guard.",
            },
            {
                "class_id": "ordering",
                "author_family": "gemini",
                "description": "Permutes non-commutative clamp and accumulation steps.",
                "correct": "Clamp each present delta to [-cap, cap] before summing and flooring at 0.",
                "mutant": "Sum raw present deltas first, then clamp total to [-cap, cap] and floor at 0.",
            },
        ],
    }


class TestWdStudyGenI1Traps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gen = _load_gen_module()
        schemas_dir_env = os.environ.get("WD_STUDY_SCHEMAS_DIR", "").strip()
        schemas_dir = Path(schemas_dir_env) if schemas_dir_env else DEFAULT_SCHEMAS_DIR
        cls.public_schema = json.loads((schemas_dir / "public_task.schema.json").read_text(encoding="utf-8"))
        cls.oracle_schema = json.loads((schemas_dir / "private_oracle.schema.json").read_text(encoding="utf-8"))
        cls.template_schema = json.loads((schemas_dir / "template.schema.json").read_text(encoding="utf-8"))

    def test_trap_g1_zero_repo_imports_and_zero_eval_exec(self):
        src = GEN_MODULE_PATH.read_text(encoding="utf-8")
        for forbidden in (
            "import waggledance",
            "from waggledance",
            "from tools.",
            "import tools.",
            "eval(",
            "exec(",
            "compile(",
        ):
            self.assertNotIn(forbidden, src)

    def test_trap_g2_g3_g4_g6_regimes_clean_ratio_key_isolation_and_witnesses(self):
        seed_hex = "a3f19c04e8b72d5160c94a8f12e3d7b590c1a2f3e4d5c6b7a890123456789abc"
        templates_doc = _build_8class_2b_templates_doc()
        _validate_subset_json_schema(templates_doc, self.template_schema)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_path = root / "templates_2b.json"
            tpl_bytes = json.dumps(templates_doc, indent=2).encode("utf-8")
            tpl_path.write_bytes(tpl_bytes)
            expected_tpl_sha = hashlib.sha256(tpl_bytes).hexdigest()

            tasks_out = root / "public_tasks"
            key_out = root / "usb_key"

            manifest = self.gen.generate_study_dataset(
                seed_hex=seed_hex,
                templates_path=tpl_path,
                templates_sha256=expected_tpl_sha,
                tasks_out=tasks_out,
                key_out=key_out,
                n_w=8,
                n_l=8,
                leak_n=16,
            )
            self.assertEqual(manifest["templates_sha256"], expected_tpl_sha)

            for pub_file in tasks_out.rglob("*"):
                if pub_file.is_file():
                    text = pub_file.read_text(encoding="utf-8")
                    self.assertNotIn(seed_hex, text)
                    self.assertNotIn("isolated_fault_source", text)
                    self.assertNotIn("reference_modules", text)
                    self.assertNotIn("author_family", text)

            task_files = sorted((tasks_out / "tasks").glob("*.json"))
            oracle_files = sorted((key_out / "oracles").glob("*.json"))
            self.assertEqual(len(task_files), 16)
            self.assertEqual(len(oracle_files), 16)

            clean_by_regime = {"W": 0, "L": 0}
            total_by_regime = {"W": 0, "L": 0}
            module_counts = set()
            seen_families = set()

            for tf, of in zip(task_files, oracle_files):
                pub_bytes = tf.read_bytes()
                pub = json.loads(pub_bytes.decode("utf-8"))
                ora = json.loads(of.read_text(encoding="utf-8"))

                _validate_subset_json_schema(pub, self.public_schema)
                _validate_subset_json_schema(ora, self.oracle_schema)

                self.assertEqual(pub["task_id"], ora["task_id"])
                self.assertEqual(ora["public_sha256"], hashlib.sha256(pub_bytes).hexdigest())

                m_count = len(pub["modules"])
                self.assertGreaterEqual(m_count, 5)
                self.assertLessEqual(m_count, 11)
                self.assertNotEqual(m_count, 4)
                module_counts.add(m_count)

                reg = pub["regime"]
                total_by_regime[reg] += 1
                if len(ora["faults"]) == 0:
                    clean_by_regime[reg] += 1
                    self.assertEqual(pub["modules"], ora["reference_modules"])

                for ex in pub.get("public_examples", []):
                    pub_val = self.gen.evaluate_module_trace(pub["modules"], ex["module_id"], ex["inputs"])
                    ref_val = self.gen.evaluate_module_trace(ora["reference_modules"], ex["module_id"], ex["inputs"])
                    self.assertEqual(ref_val, ex["expected"])
                    self.assertEqual(pub_val, ex["expected"])

                # Verify at most 1 planted fault per module_id across both W and L!
                target_mids = [f["target_module_id"] for f in ora["faults"]]
                self.assertEqual(len(target_mids), len(set(target_mids)))

                for fault in ora["faults"]:
                    seen_families.add(fault["author_family"])
                    w = fault["witness"]
                    self.assertEqual(w["module_id"], fault["target_module_id"])
                    ref_val = self.gen.evaluate_module_trace(ora["reference_modules"], w["module_id"], w["inputs"])
                    self.assertEqual(ref_val, w["expected"])

                    iso_modules = [
                        {"module_id": m["module_id"], "source": fault["isolated_fault_source"]}
                        if m["module_id"] == fault["target_module_id"]
                        else m
                        for m in ora["reference_modules"]
                    ]
                    iso_val = self.gen.evaluate_module_trace(iso_modules, w["module_id"], w["inputs"])
                    self.assertNotEqual(iso_val, w["expected"])

                    pub_val = self.gen.evaluate_module_trace(pub["modules"], w["module_id"], w["inputs"])
                    self.assertNotEqual(pub_val, w["expected"])

                    if reg == "L":
                        # Verify fault also propagates end-to-end to terminal stage of chain!
                        last_mod_id = pub["modules"][-1]["module_id"]
                        ref_term = self.gen.evaluate_module_trace(ora["reference_modules"], last_mod_id, w["inputs"])
                        iso_term = self.gen.evaluate_module_trace(iso_modules, last_mod_id, w["inputs"])
                        self.assertNotEqual(iso_term, ref_term)

            self.assertEqual(total_by_regime, {"W": 8, "L": 8})
            self.assertEqual(clean_by_regime, {"W": 2, "L": 2})
            self.assertGreaterEqual(len(module_counts), 3)
            self.assertEqual(seen_families, {"codex", "claude", "grok", "gemini"})

    def test_trap_nested_and_overwrite_directories_rejected_both_directions(self):
        """Reproduces & guards Lead finding 3A964983: equal/ancestor/descendant & existing dirs rejected!"""
        seed_hex = "ab" * 32
        tpl_doc = _build_8class_2b_templates_doc()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_path = root / "tpl.json"
            raw = json.dumps(tpl_doc).encode("utf-8")
            tpl_path.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()

            # 1. key_out nested inside tasks_out -> rejected before any write!
            t_outer = root / "case1_tasks"
            k_nested = t_outer / "nested_key"
            with self.assertRaises(ValueError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_path,
                    templates_sha256=sha,
                    tasks_out=t_outer,
                    key_out=k_nested,
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )
            self.assertFalse(t_outer.exists())
            self.assertFalse(k_nested.exists())

            # 2. tasks_out nested inside key_out -> rejected before any write!
            k_outer = root / "case2_key"
            t_nested = k_outer / "nested_tasks"
            with self.assertRaises(ValueError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_path,
                    templates_sha256=sha,
                    tasks_out=t_nested,
                    key_out=k_outer,
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )
            self.assertFalse(k_outer.exists())
            self.assertFalse(t_nested.exists())

            # 3. Equal paths -> rejected!
            same_dir = root / "case3_same"
            with self.assertRaises(ValueError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_path,
                    templates_sha256=sha,
                    tasks_out=same_dir,
                    key_out=same_dir,
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )
            self.assertFalse(same_dir.exists())

            # 4. Pre-existing directory -> FileExistsError (no overwrite)!
            pre_tasks = root / "pre_tasks"
            pre_tasks.mkdir()
            with self.assertRaises(FileExistsError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_path,
                    templates_sha256=sha,
                    tasks_out=pre_tasks,
                    key_out=root / "fresh_key",
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )

    def test_trap_g5_unrecognized_2a_rejected_without_map_and_works_with_explicit_sidecar_and_seed_file(self):
        """Rejects unrecognized 2a IDs without map, enforces templates_sha256, and keeps seed out of CLI argv!"""
        external_2a = {
            "schema": "wd.study.template.v1",
            "templates": [
                {
                    "class_id": "custodian_alpha_rule",
                    "author_family": "external",
                    "description": "External custodian template alpha.",
                    "correct": "Count each non-null x >= threshold.",
                    "mutant": "Count each non-null x > threshold.",
                },
                {
                    "class_id": "custodian_beta_rule",
                    "author_family": "external",
                    "description": "External custodian template beta.",
                    "correct": "Clamp each delta before summing.",
                    "mutant": "Sum deltas before clamping.",
                },
            ],
        }
        _validate_subset_json_schema(external_2a, self.template_schema)
        seed_hex = "11223344556677889900aabbccddeeff00112233445566778899aabbccddeeff"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_2a_path = root / "external_2a.json"
            raw_2a = json.dumps(external_2a, indent=2).encode("utf-8")
            tpl_2a_path.write_bytes(raw_2a)
            sha_2a = hashlib.sha256(raw_2a).hexdigest()

            # A. Mismatched templates_sha256 MUST fail closed before creating directories!
            bad_sha = ("0" * 63) + ("1" if not sha_2a.endswith("1") else "2")
            with self.assertRaises(ValueError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_2a_path,
                    templates_sha256=bad_sha,
                    tasks_out=root / "bad_sha_tasks",
                    key_out=root / "bad_sha_key",
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )
            self.assertFalse((root / "bad_sha_tasks").exists())

            # B. Unrecognized 2a class_id WITHOUT explicit operator_map MUST fail closed (no hash fallback)!
            with self.assertRaises(ValueError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_2a_path,
                    templates_sha256=sha_2a,
                    tasks_out=root / "no_map_tasks",
                    key_out=root / "no_map_key",
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )
            self.assertFalse((root / "no_map_tasks").exists())

            # C. Passing --seed-hex on CLI argv MUST be rejected by argparse!
            proc_bad_cli = subprocess.run(
                [
                    sys.executable,
                    str(GEN_MODULE_PATH),
                    "--seed-hex",
                    seed_hex,
                    "--templates-file",
                    str(tpl_2a_path),
                    "--templates-sha256",
                    sha_2a,
                    "--tasks-out",
                    str(root / "cli_bad_t"),
                    "--key-out",
                    str(root / "cli_bad_k"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_bad_cli.returncode, 0)

            # D. With explicit swappable sidecar operator_map + SHA-256 + --seed-file, 2a works with 0 code edits!
            op_map = {
                "schema": "wd.study.operator_map.v1",
                "mappings": {
                    "custodian_alpha_rule": {"operator_family": "boundary"},
                    "custodian_beta_rule": {"operator_family": "ordering"},
                },
            }
            op_map_path = root / "external_2a_opmap.json"
            op_map_bytes = json.dumps(op_map, indent=2).encode("utf-8")
            op_map_path.write_bytes(op_map_bytes)
            op_map_sha = hashlib.sha256(op_map_bytes).hexdigest()

            # Missing operator_map_sha256 when operator_map_path is supplied MUST fail closed before write!
            with self.assertRaises(ValueError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_2a_path,
                    templates_sha256=sha_2a,
                    operator_map_path=op_map_path,
                    operator_map_sha256=None,
                    tasks_out=root / "missing_opsha_tasks",
                    key_out=root / "missing_opsha_key",
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )
            self.assertFalse((root / "missing_opsha_tasks").exists())
            self.assertFalse((root / "missing_opsha_key").exists())

            seed_file = root / "secret_seed.txt"
            seed_file.write_text(seed_hex + "\n", encoding="utf-8")

            proc_ok = subprocess.run(
                [
                    sys.executable,
                    str(GEN_MODULE_PATH),
                    "--seed-file",
                    str(seed_file),
                    "--templates-file",
                    str(tpl_2a_path),
                    "--templates-sha256",
                    sha_2a,
                    "--operator-map-file",
                    str(op_map_path),
                    "--operator-map-sha256",
                    op_map_sha,
                    "--tasks-out",
                    str(root / "tasks_2a"),
                    "--key-out",
                    str(root / "key_2a"),
                    "--n-w",
                    "4",
                    "--n-l",
                    "4",
                    "--leak-n",
                    "8",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stderr)
            key_manifest = json.loads((root / "key_2a" / "key_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(key_manifest["templates_sha256"], sha_2a)
            self.assertEqual(key_manifest["operator_map_sha256"], op_map_sha)

    def test_trap_g7_leak_screen_1_of_8_equiprobable_half_and_full_controls(self):
        seed_hex = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
        templates_doc = _build_8class_2b_templates_doc()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_path = root / "tpl.json"
            raw = json.dumps(templates_doc).encode("utf-8")
            tpl_path.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            self.gen.generate_study_dataset(
                seed_hex=seed_hex,
                templates_path=tpl_path,
                templates_sha256=sha,
                tasks_out=root / "pub",
                key_out=root / "key",
                n_w=4,
                n_l=4,
                leak_n=128,
            )
            leak_pub = json.loads((root / "pub" / "leak_screen_public.json").read_text(encoding="utf-8"))
            leak_key = json.loads((root / "key" / "leak_screen_oracle.json").read_text(encoding="utf-8"))

            self.assertEqual(len(leak_pub["half_prompt_items"]), 128)
            self.assertEqual(len(leak_pub["full_prompt_items"]), 128)
            counts = [0] * 8
            for ans in leak_key["half_answers"].values():
                self.assertIn(ans, range(8))
                counts[ans] += 1
            self.assertEqual(counts, [16] * 8)


if __name__ == "__main__":
    unittest.main()
