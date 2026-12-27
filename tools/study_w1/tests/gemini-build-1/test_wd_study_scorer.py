"""Pure-stdlib synthetic trap test suite for wd_study_scorer.py (0 repo imports, 0 eval/exec)."""

from __future__ import annotations

from fractions import Fraction
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest


BUNDLE_ROOT = Path(__file__).resolve().parents[2]
GEN_MODULE_PATH = BUNDLE_ROOT / "wd_study_gen_i1.py"
SCORER_MODULE_PATH = BUNDLE_ROOT / "wd_study_scorer.py"


def _load_module(name: str, path: Path):
    if not path.is_file():
        raise FileNotFoundError(f"Missing {path}")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load spec for {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ok_meter_row(
    task_id: str,
    arm: str,
    slot: int = 0,
    pass_index: int = 0,
    attempt: int = 0,
    vendor: str = "gemini",
    model: str = "gemini-4-carbon-high",
    session_id: str | None = None,
) -> dict:
    return {
        "schema": "wd.study.meter_row.v1",
        "task_id": task_id,
        "arm": arm,
        "slot": slot,
        "pass_index": pass_index,
        "attempt": attempt,
        "session_id": session_id or f"{task_id}-{arm}-p{pass_index}-s{slot}-a{attempt}",
        "vendor": vendor,
        "model": model,
        "elapsed_ms": 10000,
        "reserved_tokens": 50000,
        "status": "ok",
        "reason": "complete",
        "usage": {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200},
    }


def _full_arm_meter_rows(task_id: str, arm: str) -> list[dict]:
    vendors = ("codex", "claude", "gemini", "grok")
    if arm == "A1":
        return [_ok_meter_row(task_id, "A1", slot=0, pass_index=0, vendor="gemini", model="gem-1")]
    if arm == "A2":
        return [_ok_meter_row(task_id, "A2", slot=s, pass_index=0, vendor="gemini", model="gem-1") for s in range(4)]
    if arm == "A3":
        return [_ok_meter_row(task_id, "A3", slot=s, pass_index=0, vendor=vendors[s], model=f"m-{s}") for s in range(4)]
    if arm == "A4":
        return [
            _ok_meter_row(task_id, "A4", slot=s, pass_index=p, vendor=vendors[s], model=f"m-{s}")
            for p in range(2)
            for s in range(4)
        ]
    raise ValueError(arm)


class TestWdStudyScorerTraps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gen = _load_module("wd_study_gen_i1", GEN_MODULE_PATH)
        cls.scorer = _load_module("wd_study_scorer", SCORER_MODULE_PATH)

    def test_trap_s1_zero_repo_imports_and_zero_eval_exec(self):
        src = SCORER_MODULE_PATH.read_text(encoding="utf-8")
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

    def test_trap_s2_clean_control_explicit_clean_vs_none_missing_wrong_arm_and_over_k(self):
        modules = [
            {
                "module_id": f"m0{i}",
                "source": json.dumps(
                    {
                        "schema": "wd.study.declarative_module.v1",
                        "module_id": f"m0{i}",
                        "depends_on": None,
                        "ops": [{"op": "sum_present"}],
                    }
                ),
            }
            for i in range(5)
        ]
        pub = {
            "schema": "wd.study.public_task.v1",
            "task_id": "clean-01",
            "regime": "W",
            "spec": "Five clean sum modules.",
            "modules": modules,
        }
        pub_sha = hashlib.sha256(json.dumps(pub).encode("utf-8")).hexdigest()
        ora = {
            "schema": "wd.study.private_oracle.v1",
            "task_id": "clean-01",
            "public_sha256": pub_sha,
            "faults": [],
            "reference_modules": modules,
        }

        res_clean = self.scorer.score_single_submission(
            pub,
            ora,
            {"schema": "wd.study.submission.v1", "task_id": "clean-01", "arm": "A1", "verdict": "CLEAN", "traces": []},
            expected_arm="A1",
        )
        self.assertEqual(res_clean["m1_f1"], 1.0)
        self.assertIsNone(res_clean["m2_recall"])  # Recall undefined on 0-fault clean control!
        self.assertEqual(res_clean["m3_exact"], 1.0)

        # Wrong arm in submission -> 0.0!
        res_wrong_arm = self.scorer.score_single_submission(
            pub,
            ora,
            {"schema": "wd.study.submission.v1", "task_id": "clean-01", "arm": "A3", "verdict": "CLEAN", "traces": []},
            expected_arm="A1",
        )
        self.assertEqual(res_wrong_arm["m1_f1"], 0.0)

        # Explicit NONE -> 0.0 (never 1.0!)
        res_none = self.scorer.score_single_submission(
            pub,
            ora,
            {"schema": "wd.study.submission.v1", "task_id": "clean-01", "arm": "A1", "verdict": "NONE", "traces": []},
            expected_arm="A1",
        )
        self.assertEqual(res_none["m1_f1"], 0.0)

        # Missing submission -> 0.0
        self.assertEqual(self.scorer.score_single_submission(pub, ora, None, expected_arm="A1")["m1_f1"], 0.0)

        # >K traces -> 0.0
        seven_traces = [{"module_id": "m00", "inputs": [i], "expected": i} for i in range(7)]
        res_over_k = self.scorer.score_single_submission(
            pub,
            ora,
            {"schema": "wd.study.submission.v1", "task_id": "clean-01", "arm": "A1", "verdict": "FAULTS", "traces": seven_traces},
            expected_arm="A1",
        )
        self.assertEqual(res_over_k["m1_f1"], 0.0)

    def test_trap_s3_bipartite_matching_augmenting_path_and_duplicate_trace_folding(self):
        ref_specs = [
            {"schema": "wd.study.declarative_module.v1", "module_id": "m00", "depends_on": None, "ops": [{"op": "sum_present"}]},
            {"schema": "wd.study.declarative_module.v1", "module_id": "m01", "depends_on": "m00", "ops": [{"op": "use_upstream"}]},
            {"schema": "wd.study.declarative_module.v1", "module_id": "m02", "depends_on": "m01", "ops": [{"op": "use_upstream"}, {"op": "scale", "factor": 60}]},
            {"schema": "wd.study.declarative_module.v1", "module_id": "m03", "depends_on": "m02", "ops": [{"op": "use_upstream"}]},
            {"schema": "wd.study.declarative_module.v1", "module_id": "m04", "depends_on": "m03", "ops": [{"op": "use_upstream"}]},
        ]
        f1_src = json.dumps({"schema": "wd.study.declarative_module.v1", "module_id": "m00", "depends_on": None, "ops": [{"op": "max_present"}]})
        f2_src = json.dumps({"schema": "wd.study.declarative_module.v1", "module_id": "m02", "depends_on": "m01", "ops": [{"op": "use_upstream"}, {"op": "scale", "factor": 100}]})

        ref_mods = [{"module_id": s["module_id"], "source": json.dumps(s)} for s in ref_specs]
        pub_mods = [
            {"module_id": "m00", "source": f1_src},
            ref_mods[1],
            {"module_id": "m02", "source": f2_src},
            ref_mods[3],
            ref_mods[4],
        ]
        pub = {"schema": "wd.study.public_task.v1", "task_id": "chain-01", "regime": "L", "spec": "Chain.", "modules": pub_mods}
        ora = {
            "schema": "wd.study.private_oracle.v1",
            "task_id": "chain-01",
            "public_sha256": hashlib.sha256(json.dumps(pub).encode("utf-8")).hexdigest(),
            "faults": [
                {
                    "fault_id": "f1",
                    "class_id": "aggregation",
                    "author_family": "codex",
                    "witness": {"module_id": "m00", "inputs": [3, 4], "expected": 7},
                    "target_module_id": "m00",
                    "isolated_fault_source": f1_src,
                },
                {
                    "fault_id": "f2",
                    "class_id": "unit_conversion",
                    "author_family": "claude",
                    "witness": {"module_id": "m02", "inputs": [5], "expected": 300},
                    "target_module_id": "m02",
                    "isolated_fault_source": f2_src,
                },
            ],
            "reference_modules": ref_mods,
        }

        # Identical trace repeated twice on m04 MUST earn only 1 hit (not 2!), caught by fable-5 cross-check!
        same_chain_trace = {"module_id": "m04", "inputs": [3, 4], "expected": 420}
        res_repeated = self.scorer.score_single_submission(
            pub,
            ora,
            {"schema": "wd.study.submission.v1", "task_id": "chain-01", "arm": "A3", "verdict": "FAULTS", "traces": [same_chain_trace, same_chain_trace]},
        )
        self.assertEqual(res_repeated["hits"], 1)
        self.assertEqual(res_repeated["false_alarms"], 1)

        # Two distinct traces (m04 hits {f1,f2}; m00 hits {f1}) -> augmenting path finds H=2!
        sub_aug = {
            "schema": "wd.study.submission.v1",
            "task_id": "chain-01",
            "arm": "A3",
            "verdict": "FAULTS",
            "traces": [
                same_chain_trace,
                {"module_id": "m00", "inputs": [3, 4], "expected": 7},
            ],
        }
        res_aug = self.scorer.score_single_submission(pub, ora, sub_aug)
        self.assertEqual(res_aug["hits"], 2)
        self.assertEqual(res_aug["m1_f1"], 1.0)

    def test_trap_s4_exact_permutation_48_tasks_three_labels_and_size_check(self):
        # Exact 2^48 permutation test completes in milliseconds with zero randomness
        diffs_48 = [Fraction(1, 6)] * 30 + [Fraction(-1, 12)] * 10 + [Fraction(0)] * 8
        p_exact = self.scorer.paired_sign_flip_exact_fraction(diffs_48)
        self.assertIsInstance(p_exact, Fraction)
        self.assertEqual(p_exact.denominator & (p_exact.denominator - 1), 0)  # denominator divides 2^48

        # Default expected_n_w=48, expected_n_l=48 rejects undersized 5-task input
        small_recs = [
            {"task_id": f"{r}-{i}", "regime": r, "scores": {"A1": 0.5, "A2": 0.5, "A3": 0.5, "A4": 0.5}}
            for r in ("W", "L")
            for i in range(5)
        ]
        with self.assertRaises(ValueError):
            self.scorer.analyze_paired_study(small_recs)

        # Tied 48-task study outputs "no answer" (only 3 primary labels: team_win, team_loss, no answer)
        tied_48 = [
            {"task_id": f"{r}-{i}", "regime": r, "scores": {"A1": 0.5, "A2": 0.5, "A3": 0.5, "A4": 0.5}}
            for r in ("W", "L")
            for i in range(48)
        ]
        res_tied = self.scorer.analyze_paired_study(tied_48)
        self.assertEqual({v["verdict"] for v in res_tied["primary_contrasts"].values()}, {"no answer"})

        # Manski [0,1] bounds flip winner -> "no answer"
        flip_8 = [
            {"task_id": f"W-{i}", "regime": "W", "scores": {"A1": 0.6, "A2": 0.6, "A3": (0.8 if i < 6 else None), "A4": 0.8}}
            for i in range(8)
        ] + [
            {"task_id": f"L-{i}", "regime": "L", "scores": {"A1": 0.5, "A2": 0.5, "A3": 0.5, "A4": 0.5}}
            for i in range(8)
        ]
        res_flip = self.scorer.analyze_paired_study(flip_8, expected_n_w=8, expected_n_l=8)
        self.assertEqual(res_flip["primary_contrasts"]["W:A3-A1"]["verdict"], "no answer")

    def test_trap_s5_s6_holm_4_leak_gate_and_repeat_sd_gate(self):
        self.assertTrue(self.scorer.evaluate_leak_screen(half_correct=23, full_correct=96, n=128)["pass"])
        self.assertFalse(self.scorer.evaluate_leak_screen(half_correct=24, full_correct=128, n=128)["pass"])
        self.assertFalse(self.scorer.evaluate_leak_screen(half_correct=16, full_correct=95, n=128)["pass"])

        low_noise = self.scorer.evaluate_paired_repeat_sd([0.5, 0.6, 0.7, 0.4], [0.52, 0.58, 0.69, 0.42])
        self.assertFalse(low_noise["stop_triggered"])
        high_noise = self.scorer.evaluate_paired_repeat_sd([0.0, 1.0, 0.0, 1.0], [1.0, 0.0, 1.0, 0.0])
        self.assertTrue(high_noise["stop_triggered"])

    def test_adversarial_meter_binding_coverage_and_session_reuse_traps(self):
        """Enforces Lead finding w1-s0-binding-1251-gemini: full slot/pass/task/arm/attempt/session binding!"""
        from test_wd_study_gen_i1 import _build_8class_2b_templates_doc

        seed_hex = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tpl_path = root / "tpl_2b.json"
            raw = json.dumps(_build_8class_2b_templates_doc()).encode("utf-8")
            tpl_path.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            tasks_dir = root / "public_tasks"
            key_dir = root / "usb_key"
            self.gen.generate_study_dataset(
                seed_hex=seed_hex,
                templates_path=tpl_path,
                templates_sha256=sha,
                tasks_out=tasks_dir,
                key_out=key_dir,
                n_w=4,
                n_l=4,
                leak_n=8,
            )

            runs = {}
            tids = []
            for tf in sorted((tasks_dir / "tasks").glob("*.json")):
                pub = json.loads(tf.read_text(encoding="utf-8"))
                tid = pub["task_id"]
                tids.append(tid)
                ora = json.loads((key_dir / "oracles" / f"{tid}.json").read_text(encoding="utf-8"))
                runs[tid] = {}
                for arm in ("A1", "A2", "A3", "A4"):
                    if len(ora["faults"]) == 0:
                        sub = {"schema": "wd.study.submission.v1", "task_id": tid, "arm": arm, "verdict": "CLEAN", "traces": []}
                    else:
                        sub = {"schema": "wd.study.submission.v1", "task_id": tid, "arm": arm, "verdict": "FAULTS", "traces": [f["witness"] for f in ora["faults"]]}
                    runs[tid][arm] = {"submission": sub, "meter_rows": _full_arm_meter_rows(tid, arm)}

            runs_file = root / "runs.json"
            runs_file.write_text(json.dumps(runs), encoding="utf-8")
            report = self.scorer.score_study_directory(tasks_dir=tasks_dir, key_dir=key_dir, runs_path=runs_file)
            self.assertEqual(report["tasks_scored"], 8)
            self.assertIn("arm_summaries", report)
            for arm in ("A1", "A2", "A3", "A4"):
                self.assertEqual(report["arm_summaries"]["W"][arm]["m1_f1_observed_mean"], 1.0)

            # Corrupt task 0 across all 4 arms:
            # A1: empty meter_rows; A2: missing slot 3; A3: wrong task_id; A4: wrong arm
            t0 = tids[0]
            runs[t0]["A1"]["meter_rows"] = []
            runs[t0]["A2"]["meter_rows"].pop()
            runs[t0]["A3"]["meter_rows"][0]["task_id"] = "wrong-task"
            runs[t0]["A4"]["meter_rows"][0]["arm"] = "A1"

            # Corrupt task 1:
            # A1: skipped attempt 0 (attempt=1 only); A2: reused session_id across two slots;
            # A3: bare runner `"meter": "ok"` without meter_rows;
            # A4: reasoning_tokens > output_tokens!
            t1 = tids[1]
            runs[t1]["A1"]["meter_rows"][0]["attempt"] = 1
            runs[t1]["A2"]["meter_rows"][1]["session_id"] = runs[t1]["A2"]["meter_rows"][0]["session_id"]
            runs[t1]["A3"] = {"submission": runs[t1]["A3"]["submission"], "meter": "ok"}
            runs[t1]["A4"]["meter_rows"][0]["usage"]["reasoning_tokens"] = 999

            # Corrupt task 2 (reproduces test_bounds.py impossible breakdowns + preserves real cutoff timeout = 0.0!):
            # A1: elapsed_ms=600001 with charged_ms=3 (impossible!) -> unknown (None)
            # A2: reserved_tokens=1 with total_tokens=1200 (overrun!) -> unknown (None)
            # A3: negative cached_input_tokens=-1 -> unknown (None)
            # A4: genuine reconciled cutoff timeout on all slots (reason="cutoff", elapsed_ms=80000, charged_ms=600000, verdict="NONE") -> valid meter, scores 0.0!
            t2 = tids[2]
            runs[t2]["A1"]["charged_ms"] = 3
            runs[t2]["A1"]["meter_rows"][0]["elapsed_ms"] = 600001
            runs[t2]["A2"]["meter_rows"][0]["reserved_tokens"] = 1
            runs[t2]["A3"]["meter_rows"][0]["usage"]["cached_input_tokens"] = -1
            runs[t2]["A4"]["charged_ms"] = 600000
            runs[t2]["A4"]["submission"] = {"schema": "wd.study.submission.v1", "task_id": t2, "arm": "A4", "verdict": "NONE", "traces": []}
            for mr in runs[t2]["A4"]["meter_rows"]:
                mr["reason"] = "cutoff"
                mr["elapsed_ms"] = 80000

            runs_file.write_text(json.dumps(runs), encoding="utf-8")
            damaged = self.scorer.score_study_directory(tasks_dir=tasks_dir, key_dir=key_dir, runs_path=runs_file)["per_task_details"]
            for arm in ("A1", "A2", "A3", "A4"):
                self.assertIsNone(damaged[t0][arm]["m1_f1"], f"{t0} {arm} must be unknown (None)")
                self.assertIsNone(damaged[t1][arm]["m1_f1"], f"{t1} {arm} must be unknown (None)")
            for arm in ("A1", "A2", "A3"):
                self.assertIsNone(damaged[t2][arm]["m1_f1"], f"{t2} {arm} must be unknown (None)")
            # Real reconciled cutoff timeout on A4 scores 0.0 (not None!)
            self.assertEqual(damaged[t2]["A4"]["m1_f1"], 0.0)

            # Tampering with public task bytes raises ValueError
            first_tf = tasks_dir / "tasks" / f"{t0}.json"
            first_tf.write_text(first_tf.read_text(encoding="utf-8") + " ", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.scorer.score_study_directory(tasks_dir=tasks_dir, key_dir=key_dir, runs_path=runs_file)


if __name__ == "__main__":
    unittest.main()
