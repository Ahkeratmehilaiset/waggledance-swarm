"""Pure-stdlib Wave-3 synthetic trap test suite for wd_study_gen_i1.py (0 repo imports, 0 eval/exec)."""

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
    """Full declarative 4x2 2b template set executing purely from template ASTs (zero ID dispatch)."""
    nn = {"op": "non_null", "items": {"stream": "inputs"}}
    return {
        "schema": "wd.study.template.v1",
        "templates": [
            {
                "class_id": "boundary",
                "author_family": "codex",
                "description": "Inclusive vs strict threshold count on non-null readings.",
                "params": {"t": [8, 22], "off": [0, 5]},
                "correct": "Count non-null readings x satisfying x >= {t}, then add {off}.",
                "mutant": "Count non-null readings x satisfying x > {t}, then add {off}.",
                "correct_expr": {
                    "op": "add",
                    "a": {"op": "len", "items": {"op": "filter", "items": nn, "where": {"op": "ge", "a": {"var": "x"}, "b": {"param": "t"}}}},
                    "b": {"param": "off"},
                },
                "mutant_expr": {
                    "op": "add",
                    "a": {"op": "len", "items": {"op": "filter", "items": nn, "where": {"op": "gt", "a": {"var": "x"}, "b": {"param": "t"}}}},
                    "b": {"param": "off"},
                },
            },
            {
                "class_id": "aggregation",
                "author_family": "codex",
                "description": "Sum vs maximum over clamped-nonnegative present contributions.",
                "params": {"bias": [0, 7]},
                "correct": "Clamp each non-null reading at 0 from below, sum them, and add {bias}.",
                "mutant": "Clamp each non-null reading at 0 from below, take the maximum (0 if empty), and add {bias}.",
                "correct_expr": {
                    "op": "add",
                    "a": {"op": "sum", "items": {"op": "map", "items": nn, "expr": {"op": "clamp", "x": {"var": "x"}, "lo": 0, "hi": 1000000000}}},
                    "b": {"param": "bias"},
                },
                "mutant_expr": {
                    "op": "add",
                    "a": {"op": "max", "items": {"op": "map", "items": nn, "expr": {"op": "clamp", "x": {"var": "x"}, "lo": 0, "hi": 1000000000}}, "default": 0},
                    "b": {"param": "bias"},
                },
            },
            {
                "class_id": "missing_value",
                "author_family": "claude",
                "description": "Scaled mean dividing by non-null count vs total slot count.",
                "params": {"k": [2, 4]},
                "correct": "Multiply sum of non-null readings by {k} and floor-divide by count of non-null readings (null if none).",
                "mutant": "Multiply sum of non-null readings by {k} and floor-divide by total length of inputs including nulls (null if no non-null reading).",
                "correct_expr": {
                    "op": "if",
                    "cond": {"op": "eq", "a": {"op": "len", "items": nn}, "b": 0},
                    "then": None,
                    "else": {"op": "floordiv", "a": {"op": "mul", "a": {"op": "sum", "items": nn}, "b": {"param": "k"}}, "b": {"op": "len", "items": nn}},
                },
                "mutant_expr": {
                    "op": "if",
                    "cond": {"op": "eq", "a": {"op": "len", "items": nn}, "b": 0},
                    "then": None,
                    "else": {"op": "floordiv", "a": {"op": "mul", "a": {"op": "sum", "items": nn}, "b": {"param": "k"}}, "b": {"op": "len", "items": {"stream": "inputs"}}},
                },
            },
            {
                "class_id": "unit_conversion",
                "author_family": "claude",
                "description": "Sexagesimal (*60) vs centesimal (*100) scaling of summed readings.",
                "params": {"off": [1, 9]},
                "correct": "Sum non-null readings, multiply by 60, and add {off}.",
                "mutant": "Sum non-null readings, multiply by 100, and add {off}.",
                "correct_expr": {"op": "add", "a": {"op": "mul", "a": {"op": "sum", "items": nn}, "b": 60}, "b": {"param": "off"}},
                "mutant_expr": {"op": "add", "a": {"op": "mul", "a": {"op": "sum", "items": nn}, "b": 100}, "b": {"param": "off"}},
            },
            {
                "class_id": "stale_state",
                "author_family": "grok",
                "description": "Latest non-null replacement fold vs initial-sticky fold.",
                "params": {"s0": [10, 28]},
                "correct": "Initialize state to {s0} and replace state with each non-null reading in order.",
                "mutant": "Initialize state to {s0} and retain the current state without replacing on non-null readings.",
                "correct_expr": {"op": "fold", "items": nn, "init": {"param": "s0"}, "step": {"var": "x"}},
                "mutant_expr": {"op": "fold", "items": nn, "init": {"param": "s0"}, "step": {"var": "acc"}},
            },
            {
                "class_id": "duplicate_handling",
                "author_family": "grok",
                "description": "Distinct value sum vs raw repeated value sum.",
                "params": {"off": [0, 6]},
                "correct": "Sum distinct non-null readings (counting each value once) and add {off}.",
                "mutant": "Sum all non-null readings including duplicate occurrences and add {off}.",
                "correct_expr": {"op": "add", "a": {"op": "sum", "items": {"op": "unique", "items": nn}}, "b": {"param": "off"}},
                "mutant_expr": {"op": "add", "a": {"op": "sum", "items": nn}, "b": {"param": "off"}},
            },
            {
                "class_id": "wrong_predicate",
                "author_family": "gemini",
                "description": "Compound threshold-and-divisibility predicate vs strict threshold alone.",
                "params": {"t": [12, 24], "d": [2, 3]},
                "correct": "Sum non-null readings x that satisfy BOTH (x >= {t}) AND (x % {d} == 0).",
                "mutant": "Sum non-null readings x that satisfy (x > {t}).",
                "correct_expr": {
                    "op": "sum",
                    "items": {
                        "op": "filter",
                        "items": nn,
                        "where": {
                            "op": "and",
                            "a": {"op": "ge", "a": {"var": "x"}, "b": {"param": "t"}},
                            "b": {"op": "eq", "a": {"op": "mod", "a": {"var": "x"}, "b": {"param": "d"}}, "b": 0},
                        },
                    },
                },
                "mutant_expr": {
                    "op": "sum",
                    "items": {"op": "filter", "items": nn, "where": {"op": "gt", "a": {"var": "x"}, "b": {"param": "t"}}},
                },
            },
            {
                "class_id": "ordering",
                "author_family": "gemini",
                "description": "Per-item clamp before sum vs sum before cap clamp.",
                "params": {"cap": [20, 40]},
                "correct": "Clamp each non-null reading to [-{cap}, {cap}] individually, sum the clamped values, and floor the total at 0.",
                "mutant": "Sum all non-null readings raw, then clamp the combined sum to [0, {cap}].",
                "correct_expr": {
                    "op": "clamp",
                    "x": {
                        "op": "sum",
                        "items": {
                            "op": "map",
                            "items": nn,
                            "expr": {"op": "clamp", "x": {"var": "x"}, "lo": {"op": "neg", "x": {"param": "cap"}}, "hi": {"param": "cap"}},
                        },
                    },
                    "lo": 0,
                    "hi": 1000000000,
                },
                "mutant_expr": {"op": "clamp", "x": {"op": "sum", "items": nn}, "lo": 0, "hi": {"param": "cap"}},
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
        tpl_schema_path = schemas_dir / "template.schema.json"
        cls.template_schema = json.loads(tpl_schema_path.read_text(encoding="utf-8")) if tpl_schema_path.is_file() else None

    def test_trap_g1_zero_repo_imports_zero_eval_and_zero_hardcoded_class_id_dispatch(self):
        """RCO2 #1 guard: generator source contains zero repo imports, zero eval/exec, and ZERO 2b class_id names!"""
        src = GEN_MODULE_PATH.read_text(encoding="utf-8")
        for forbidden in (
            "import waggledance",
            "from waggledance",
            "from tools.",
            "import tools.",
            "eval(",
            "exec(",
            "compile(",
            "operator_map",
            '"boundary"',
            '"aggregation"',
            '"missing_value"',
            '"unit_conversion"',
            '"stale_state"',
            '"duplicate_handling"',
            '"wrong_predicate"',
            '"ordering"',
        ):
            self.assertNotIn(forbidden, src, f"Forbidden token {forbidden!r} found in wd_study_gen_i1.py")

    def test_trap_g2_balanced_polarity_no_fault_markers_and_regime_l_terminal_witness(self):
        """RCO2 #2 & #7: no constant fault markers in source, both polarities balanced, L witness on terminal module!"""
        seed_hex = "a3f19c04e8b72d5160c94a8f12e3d7b590c1a2f3e4d5c6b7a890123456789abc"
        templates_doc = _build_8class_2b_templates_doc()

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
                n_w=16,
                n_l=16,
                leak_n=16,
            )
            self.assertEqual(manifest["templates_sha256"], expected_tpl_sha)

            forbidden_public_markers = (
                seed_hex,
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
            for pub_file in tasks_out.rglob("*"):
                if pub_file.is_file():
                    text = pub_file.read_text(encoding="utf-8")
                    for marker in forbidden_public_markers:
                        self.assertNotIn(marker, text, f"Marker {marker!r} leaked in {pub_file.name}")

            task_files = sorted((tasks_out / "tasks").glob("*.json"))
            oracle_files = sorted((key_out / "oracles").glob("*.json"))
            self.assertEqual(len(task_files), 32)

            clean_by_regime = {"W": 0, "L": 0}
            clean_ge_count = 0
            clean_gt_count = 0
            fault_ge_count = 0
            fault_gt_count = 0

            for tf, of in zip(task_files, oracle_files):
                pub_bytes = tf.read_bytes()
                pub = json.loads(pub_bytes.decode("utf-8"))
                ora = json.loads(of.read_text(encoding="utf-8"))

                _validate_subset_json_schema(pub, self.public_schema)
                _validate_subset_json_schema(ora, self.oracle_schema)
                self.assertEqual(ora["public_sha256"], hashlib.sha256(pub_bytes).hexdigest())

                m_count = len(pub["modules"])
                self.assertTrue(5 <= m_count <= 11 and m_count != 4)
                reg = pub["regime"]
                if len(ora["faults"]) == 0:
                    clean_by_regime[reg] += 1
                    self.assertEqual(pub["modules"], ora["reference_modules"])

                faulty_mids = {f["target_module_id"] for f in ora["faults"]}
                for mod in pub["modules"]:
                    s = mod["source"]
                    if mod["module_id"] in faulty_mids:
                        if '"op":"ge"' in s:
                            fault_ge_count += 1
                        if '"op":"gt"' in s:
                            fault_gt_count += 1
                    else:
                        if '"op":"ge"' in s:
                            clean_ge_count += 1
                        if '"op":"gt"' in s:
                            clean_gt_count += 1

                # Public examples agree on public & reference
                for ex in pub.get("public_examples", []):
                    self.assertEqual(self.gen.replay_public_trace(pub, ex), ex["expected"])
                    self.assertEqual(
                        self.gen.evaluate_module_trace(ora["reference_modules"], ex["module_id"], ex["inputs"]),
                        ex["expected"],
                    )

                last_mod_id = pub["modules"][-1]["module_id"]
                for fault in ora["faults"]:
                    w = fault["witness"]
                    if reg == "L":
                        # RCO2 #7: Regime L witnesses sit on the terminal chain module!
                        self.assertEqual(w["module_id"], last_mod_id)
                    else:
                        self.assertEqual(w["module_id"], fault["target_module_id"])

                    ref_val = self.gen.evaluate_module_trace(ora["reference_modules"], w["module_id"], w["inputs"])
                    self.assertEqual(ref_val, w["expected"])
                    self.assertNotEqual(self.gen.replay_public_trace(pub, w), w["expected"])

                    iso_modules = [
                        {"module_id": m["module_id"], "source": fault["isolated_fault_source"]}
                        if m["module_id"] == fault["target_module_id"]
                        else m
                        for m in ora["reference_modules"]
                    ]
                    self.assertNotEqual(
                        self.gen.evaluate_module_trace(iso_modules, w["module_id"], w["inputs"]),
                        w["expected"],
                    )

            self.assertEqual(clean_by_regime, {"W": 4, "L": 4})
            # Both polarities appear in clean modules AND in faulty modules (no constant marker!)
            self.assertGreater(clean_ge_count, 0)
            self.assertGreater(clean_gt_count, 0)
            self.assertGreater(fault_ge_count, 0)
            self.assertGreater(fault_gt_count, 0)

    def test_trap_g3_swappable_2a_novel_declarative_expressions_and_vacuous_template_rejection(self):
        """RCO2 #1: brand-new external 2a AST semantics execute directly with ZERO sidecar and ZERO code edits!"""
        nn = {"op": "non_null", "items": {"stream": "inputs"}}
        novel_2a = {
            "schema": "wd.study.template.v1",
            "templates": [
                {
                    "class_id": "external_index_weighted_flux",
                    "author_family": "external",
                    "description": "0-based index weight vs 1-based index weight on present readings.",
                    "params": {"scale": [2, 5]},
                    "correct": "Sum (idx * x * {scale}) over non-null readings x at 0-based non-null position idx.",
                    "mutant": "Sum ((idx + 1) * x * {scale}) over non-null readings x at 0-based non-null position idx.",
                    "correct_expr": {
                        "op": "sum",
                        "items": {
                            "op": "map",
                            "items": nn,
                            "expr": {"op": "mul", "a": {"op": "mul", "a": {"var": "idx"}, "b": {"var": "x"}}, "b": {"param": "scale"}},
                        },
                    },
                    "mutant_expr": {
                        "op": "sum",
                        "items": {
                            "op": "map",
                            "items": nn,
                            "expr": {
                                "op": "mul",
                                "a": {"op": "mul", "a": {"op": "add", "a": {"var": "idx"}, "b": 1}, "b": {"var": "x"}},
                                "b": {"param": "scale"},
                            },
                        },
                    },
                },
                {
                    "class_id": "external_abs_deviation_step",
                    "author_family": "external",
                    "description": "Sum of |x - pivot| vs |x + pivot| across present readings.",
                    "params": {"pivot": [4, 12]},
                    "correct": "Sum |x - {pivot}| across non-null readings x.",
                    "mutant": "Sum |x + {pivot}| across non-null readings x.",
                    "correct_expr": {
                        "op": "sum",
                        "items": {"op": "map", "items": nn, "expr": {"op": "abs", "x": {"op": "sub", "a": {"var": "x"}, "b": {"param": "pivot"}}}},
                    },
                    "mutant_expr": {
                        "op": "sum",
                        "items": {"op": "map", "items": nn, "expr": {"op": "abs", "x": {"op": "add", "a": {"var": "x"}, "b": {"param": "pivot"}}}},
                    },
                },
            ],
        }
        seed_hex = "11223344556677889900aabbccddeeff00112233445566778899aabbccddeeff"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_path = root / "novel_2a.json"
            raw = json.dumps(novel_2a, indent=2).encode("utf-8")
            tpl_path.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            seed_file = root / "seed.txt"
            seed_file.write_text(seed_hex + "\n", encoding="utf-8")

            # CLI refuses --seed-hex on argv
            bad_cli = subprocess.run(
                [sys.executable, str(GEN_MODULE_PATH), "--seed-hex", seed_hex, "--templates-file", str(tpl_path), "--templates-sha256", sha, "--tasks-out", str(root / "bt"), "--key-out", str(root / "bk")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_cli.returncode, 0)

            # CLI generates novel 2a dataset with --seed-file and zero sidecars!
            ok_cli = subprocess.run(
                [
                    sys.executable,
                    str(GEN_MODULE_PATH),
                    "--seed-file",
                    str(seed_file),
                    "--templates-file",
                    str(tpl_path),
                    "--templates-sha256",
                    sha,
                    "--tasks-out",
                    str(root / "tasks_2a"),
                    "--key-out",
                    str(root / "key_2a"),
                    "--n-w",
                    "4",
                    "--n-l",
                    "4",
                    "--leak-n",
                    "16",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_cli.returncode, 0, msg=ok_cli.stderr)

            # Vacuous template (correct_expr == mutant_expr) MUST fail closed before writing!
            vacuous = copy_doc = json.loads(raw.decode("utf-8"))
            copy_doc["templates"][0]["mutant_expr"] = copy_doc["templates"][0]["correct_expr"]
            vac_path = root / "vacuous.json"
            vac_bytes = json.dumps(vacuous).encode("utf-8")
            vac_path.write_bytes(vac_bytes)
            with self.assertRaises(ValueError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=vac_path,
                    templates_sha256=hashlib.sha256(vac_bytes).hexdigest(),
                    tasks_out=root / "vac_t",
                    key_out=root / "vac_k",
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )
            self.assertFalse((root / "vac_t").exists())

    def test_trap_nested_and_overwrite_directories_and_bad_sha_rejected(self):
        seed_hex = "ab" * 32
        tpl_doc = _build_8class_2b_templates_doc()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_path = root / "tpl.json"
            raw = json.dumps(tpl_doc).encode("utf-8")
            tpl_path.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()

            for t_dir, k_dir, exc_type in (
                (root / "c1", root / "c1" / "nested", ValueError),
                (root / "c2" / "nested", root / "c2", ValueError),
                (root / "c3", root / "c3", ValueError),
            ):
                with self.assertRaises(exc_type):
                    self.gen.generate_study_dataset(
                        seed_hex=seed_hex,
                        templates_path=tpl_path,
                        templates_sha256=sha,
                        tasks_out=t_dir,
                        key_out=k_dir,
                        n_w=4,
                        n_l=4,
                        leak_n=8,
                    )

            with self.assertRaises(ValueError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_path,
                    templates_sha256="0" * 64,
                    tasks_out=root / "badsha_t",
                    key_out=root / "badsha_k",
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )
            self.assertFalse((root / "badsha_t").exists())

            pre = root / "pre_existing"
            pre.mkdir()
            with self.assertRaises(FileExistsError):
                self.gen.generate_study_dataset(
                    seed_hex=seed_hex,
                    templates_path=tpl_path,
                    templates_sha256=sha,
                    tasks_out=pre,
                    key_out=root / "fresh_k",
                    n_w=4,
                    n_l=4,
                    leak_n=8,
                )

    def test_trap_g7_template_derived_leak_screen_conditional_uniformity_and_full_control(self):
        """RCO2 #9 & Wave-4 RCO2 B1: true hidden rule, 128/128 full control, and 1/8 conditional uniformity!"""
        import itertools
        import random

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
            self.assertIn("half_hidden_rules", leak_key)

            for item in leak_pub["half_prompt_items"]:
                iid = item["item_id"]
                self.assertEqual(len(item["choices"]), 8)
                self.assertEqual(len(set(item["choices"])), 8)
                # Half-two rule & source strictly withheld from public item!
                self.assertNotIn("module_source", item)
                self.assertNotIn("module_spec", item)
                ans = leak_key["half_answers"][iid]
                self.assertTrue(0 <= ans < 8)
                # True hidden rule in private oracle evaluates on public inputs to exact target choice!
                hidden = leak_key["half_hidden_rules"][iid]
                self.assertTrue(hidden["module_spec"].strip())
                hidden_val = self.gen.evaluate_module_trace(
                    [{"module_id": "m00", "source": hidden["module_source"]}],
                    "m00",
                    item["inputs"],
                )
                self.assertEqual(hidden_val, hidden["expected"])
                self.assertEqual(item["choices"][ans], hidden_val)

            # Full-prompt positive controls include declarative module_source & inputs -> exact evaluation solves 128/128!
            for fitem in leak_pub["full_prompt_items"]:
                ans = leak_key["full_answers"][fitem["item_id"]]
                val = self.gen.evaluate_module_trace(
                    [{"module_id": "m00", "source": fitem["module_source"]}],
                    "m00",
                    fitem["inputs"],
                )
                self.assertEqual(fitem["choices"][ans], val)

            # Conditional uniformity & cross-item independence trap (RCO2 B1):
            # Across 40 screens x 128 = 5,120 half-prompt items, NO public-only strategy
            # (sum-guesser, modal-template-multiplicity guesser, zero/min guesser, max guesser,
            # or sequential deficit-tracker knowing all prior answers in the same screen)
            # may exceed the 1/8 = 0.125 binomial band [0.10, 0.15]!
            loaded_templates, _ = self.gen.load_templates_bundle(tpl_path, expected_sha256=sha)
            enumerated_exprs = []
            for t in loaded_templates:
                p = t["params"]
                if not p:
                    enumerated_exprs.extend([t["correct_expr"], t["mutant_expr"]])
                else:
                    names = sorted(p)
                    # Sample endpoints & midpoint per parameter to capture modal multiplicity shortcuts cleanly
                    pts = [sorted({p[n][0], (p[n][0] + p[n][1]) // 2, p[n][1]}) for n in names]
                    for combo in itertools.product(*pts):
                        b = dict(zip(names, combo))
                        enumerated_exprs.append(self.gen.substitute_params(t["correct_expr"], b))
                        enumerated_exprs.append(self.gen.substitute_params(t["mutant_expr"], b))

            total_items = 40 * 128
            hits = {
                "sum_shortcut": 0,
                "modal_template_multiplicity": 0,
                "zero_or_min": 0,
                "max_choice": 0,
                "sequential_deficit_tracker": 0,
            }
            screens_exceeding_23 = {"sum_shortcut": 0, "modal_template_multiplicity": 0}

            for s_idx in range(40):
                rng = random.Random(9000 + s_idx)
                spub, sora = self.gen._generate_leak_screen(rng, loaded_templates, 128)
                seen_pos_counts = [0] * 8
                s_sum_hits = 0
                s_mod_hits = 0

                for item in spub["half_prompt_items"]:
                    ans = sora["half_answers"][item["item_id"]]
                    inp = item["inputs"]
                    choices = item["choices"]

                    plain_sum = sum(x for x in inp if x is not None)
                    pick_sum = choices.index(plain_sum) if plain_sum in choices else 0
                    if pick_sum == ans:
                        hits["sum_shortcut"] += 1
                        s_sum_hits += 1

                    freq = {c: 0 for c in choices}
                    for ex in enumerated_exprs:
                        v = self.gen._eval_scalar_expr(ex, inp, {"upstream": None})
                        if v in freq:
                            freq[v] += 1
                    best_modal = max(choices, key=lambda c: (freq[c], -choices.index(c)))
                    if choices.index(best_modal) == ans:
                        hits["modal_template_multiplicity"] += 1
                        s_mod_hits += 1

                    pick_zmin = choices.index(0) if 0 in choices else choices.index(min(choices))
                    if pick_zmin == ans:
                        hits["zero_or_min"] += 1

                    if choices.index(max(choices)) == ans:
                        hits["max_choice"] += 1

                    pick_deficit = min(range(8), key=lambda k: seen_pos_counts[k])
                    if pick_deficit == ans:
                        hits["sequential_deficit_tracker"] += 1
                    seen_pos_counts[ans] += 1

                if s_sum_hits > 23:
                    screens_exceeding_23["sum_shortcut"] += 1
                if s_mod_hits > 23:
                    screens_exceeding_23["modal_template_multiplicity"] += 1

            for strat_name, h_cnt in hits.items():
                rate = h_cnt / total_items
                self.assertGreaterEqual(rate, 0.10, f"{strat_name} rate {rate:.4f} abnormally low")
                self.assertLessEqual(rate, 0.15, f"{strat_name} leaked shortcut: rate {rate:.4f} > 0.15")

            # At true p=1/8, P(X > 23 in n=128) = 0.0272 (~1.1 of 40 screens; pre-fix was 30+/40)
            for strat_name, bad_screens in screens_exceeding_23.items():
                self.assertLessEqual(bad_screens, 5, f"{strat_name} exceeded 23/128 on {bad_screens}/40 screens")


if __name__ == "__main__":
    unittest.main()
