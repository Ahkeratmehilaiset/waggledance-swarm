"""Synthetic tests for wd_study_stage2.py. Invented items, answers and timings only.

No model call, no account, no network, no real log, no study seed. Every fixture is built
by arithmetic inside this file.

Run:  python -I -B tests/tools/test_w1_s2.py
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = HERE.parents[1] / "tools" / "study_w1_s2" / "wd_study_stage2.py"
_spec = importlib.util.spec_from_file_location("wd_study_stage2", TOOL)
mod = importlib.util.module_from_spec(_spec)

_spec.loader.exec_module(mod)

VENDORS = ("codex", "claude", "gemini", "grok")


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = mod.main(argv)
    return code, out.getvalue(), err.getvalue()


def put(path: Path, obj) -> Path:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ leak screen fixtures

def leak_docs():
    half, full, half_answers, full_answers = [], [], {}, {}
    for i in range(128):
        hid, fid = f"leak-half-{i:03d}", f"leak-full-{i:03d}"
        choices = [i * 8 + j for j in range(8)]
        if i == 5:
            choices[2] = None
        half.append({"item_id": hid, "inputs": [i, i + 1],
                     "prompt": f"Inputs: [{i}, {i + 1}]. Half-two is withheld. Select option index 0..7.",
                     "choices": choices})
        half_answers[hid] = (i * 5 + 3) % 8
        full.append({"item_id": fid, "inputs": [i], "module_spec": f"add {i}", "module_source": f"x + {i}",
                     "prompt": f"Inputs: [{i}]. Specification: add {i}. Select option index 0..7.",
                     "choices": [5000 + i * 8 + j for j in range(8)]})
        full_answers[fid] = (i * 3 + 1) % 8
    public = {"schema": "wd.study.leak_screen_public.v1", "half_prompt_items": half, "full_prompt_items": full}
    oracle = {"schema": "wd.study.leak_screen_oracle.v1", "half_answers": half_answers,
              "half_hidden_rules": {}, "full_answers": full_answers}
    return public, oracle


class LeakCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.public_doc, self.oracle_doc = leak_docs()
        self.public = put(self.root / "leak_screen_public.json", self.public_doc)
        self.oracle = put(self.root / "leak_screen_oracle.json", self.oracle_doc)
        self.public_manifest = put(self.root / "public_manifest.json", {"leak_screen_public_sha256": sha(self.public)})
        self.key_manifest = put(self.root / "key_manifest.json", {"leak_screen_oracle_sha256": sha(self.oracle)})
        self.answers = self.root / "answers"
        self.answers.mkdir()
        self.out = self.root / "out"
        self.out.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def write_answers(self, half=16, full=128, mutate=None):
        for vendor in VENDORS:
            for kind, wanted, field, key in (("half", half, "half_prompt_items", "half_answers"),
                                             ("full", full, "full_prompt_items", "full_answers")):
                n_right = wanted[vendor] if isinstance(wanted, dict) else wanted
                rows = []
                for k, item in enumerate(self.public_doc[field]):
                    right = self.oracle_doc[key][item["item_id"]]
                    choice = right if k < n_right else (right + 1) % 8
                    rows.append({"schema": "wd.study.leak_answer.v1", "vendor": vendor, "model": f"{vendor}-model-x",
                                 "kind": kind, "item_id": item["item_id"], "session_id": f"s-{vendor}-{kind}-{k}",
                                 "packet_sha256": mod.packet_digest(item), "status": "ok", "reply_text": str(choice)})
                if mutate:
                    mutate(vendor, kind, rows)
                text = "".join(json.dumps(r) + "\n" for r in rows)
                (self.answers / f"{vendor}-{kind}.jsonl").write_text(text, encoding="utf-8", newline="\n")

    def grade(self):
        return run(["leak-grade", "--public", str(self.public), "--public-manifest", str(self.public_manifest),
                    "--oracle", str(self.oracle), "--key-manifest", str(self.key_manifest),
                    "--answers-dir", str(self.answers), "--out-screen", str(self.out / "screen.json"),
                    "--out-report", str(self.out / "leak-report.json")])

    def assert_refused(self, needle):
        code, _out, err = self.grade()
        self.assertEqual(code, 2, err)
        self.assertIn(needle, err)
        self.assertEqual(list(self.out.iterdir()), [], "a refused run must write nothing")

    # --- plan
    def test_plan_is_fixed_and_never_needs_the_key(self):
        outs = []
        for name in ("p1", "p2"):
            folder = self.root / name
            folder.mkdir()
            code, _out, err = run(["leak-plan", "--public", str(self.public), "--public-manifest",
                                   str(self.public_manifest), "--out-dir", str(folder)])
            self.assertEqual(code, 0, err)
            outs.append({p.name: p.read_bytes() for p in folder.iterdir()})
        self.assertEqual(outs[0], outs[1])
        self.assertEqual(set(outs[0]), {f"{v}-packets.jsonl" for v in VENDORS})
        orders = {}
        for vendor in VENDORS:
            rows = [json.loads(line) for line in outs[0][f"{vendor}-packets.jsonl"].decode().splitlines()]
            self.assertEqual(len(rows), 256)
            self.assertEqual([r["order"] for r in rows], list(range(256)))
            self.assertEqual({r["kind"] for r in rows}, {"half", "full"})
            for r in rows:
                self.assertEqual(r["packet_sha256"], hashlib.sha256(r["text"].encode()).hexdigest())
                self.assertTrue(r["text"].endswith(mod.REPLY_RULE))
                self.assertEqual(r["text"].count("\n"), 10)
            orders[vendor] = [r["item_id"] for r in rows]
        self.assertEqual(len({tuple(o) for o in orders.values()}), 4, "each vendor gets its own order")
        plan_options = {a.dest for a in mod.build_parser()._subparsers._group_actions[0].choices["leak-plan"]._actions}
        self.assertNotIn("oracle", plan_options)
        self.assertNotIn("key_manifest", plan_options)

    def test_plan_refuses_a_folder_that_is_not_empty(self):
        folder = self.root / "used"
        folder.mkdir()
        (folder / "x.txt").write_text("x")
        code, _out, err = run(["leak-plan", "--public", str(self.public), "--public-manifest",
                               str(self.public_manifest), "--out-dir", str(folder)])
        self.assertEqual(code, 2)
        self.assertIn("empty", err)

    def test_null_output_is_a_legal_option(self):
        item = self.public_doc["half_prompt_items"][5]
        self.assertIn("2: null", mod.packet_text(item))

    # --- grade, gates
    def test_honest_vendors_pass_and_screen_file_fits_the_scorer(self):
        self.write_answers(half=16, full=128)
        code, out, err = self.grade()
        self.assertEqual(code, 0, err)
        screen = json.loads((self.out / "screen.json").read_text())
        self.assertEqual(screen, {v: {"half_correct": 16, "full_correct": 128} for v in VENDORS})
        report = json.loads(out)
        self.assertTrue(report["pass"])
        self.assertEqual(report["isolated_sessions"], 4 * 256)
        self.assertEqual(report["screen_sha256"], sha(self.out / "screen.json"))

    def test_half_gate_boundary_23_passes_24_fails(self):
        self.write_answers(half={"codex": 23, "claude": 23, "gemini": 23, "grok": 23}, full=96)
        self.assertEqual(self.grade()[0], 0)
        for p in self.out.iterdir():
            p.unlink()
        self.write_answers(half={"codex": 23, "claude": 24, "gemini": 0, "grok": 0}, full=128)
        code, out, _err = self.grade()
        self.assertEqual(code, 1)
        report = json.loads(out)
        self.assertFalse(report["vendors"]["claude"]["half_pass"])
        self.assertTrue(report["vendors"]["codex"]["pass"])
        self.assertEqual(json.loads((self.out / "screen.json").read_text())["claude"]["half_correct"], 24)

    def test_full_gate_boundary_96_passes_95_fails(self):
        self.write_answers(half=10, full={"codex": 96, "claude": 96, "gemini": 96, "grok": 95})
        code, out, _err = self.grade()
        self.assertEqual(code, 1)
        report = json.loads(out)
        self.assertTrue(report["vendors"]["gemini"]["full_pass"])
        self.assertFalse(report["vendors"]["grok"]["full_pass"])

    def test_an_item_without_an_answer_counts_against_the_vendor(self):
        def mutate(vendor, kind, rows):
            if vendor == "gemini" and kind == "half":
                for row in rows[100:102]:
                    row["status"], row["reply_text"] = "timeout", None
            if vendor == "gemini" and kind == "full":
                for row in rows[0:40]:
                    row["status"], row["reply_text"] = "error", None
        self.write_answers(half=22, full=128, mutate=mutate)
        code, out, _err = self.grade()
        self.assertEqual(code, 1)
        gemini = json.loads(out)["vendors"]["gemini"]
        self.assertEqual((gemini["half"]["correct"], gemini["half"]["unanswered"], gemini["half_counted"]), (22, 2, 24))
        self.assertEqual((gemini["full"]["correct"], gemini["full"]["unanswered"], gemini["full_counted"]), (88, 40, 88))
        self.assertFalse(gemini["half_pass"])
        self.assertFalse(gemini["full_pass"])

    def test_reply_must_be_one_digit(self):
        for text, want in ((" 3\n", 3), ("7", 7), ("0", 0), ("3.", None), ("three", None), ("03", None),
                           ("", None), ("8", None), ("-1", None), ("3 4", None), (3, None), (None, None)):
            self.assertEqual(mod.parse_reply(text), want, repr(text))

    def test_reply_that_is_not_a_digit_is_counted_as_no_answer(self):
        def mutate(vendor, kind, rows):
            if vendor == "codex" and kind == "half":
                rows[0]["reply_text"] = "Option " + rows[0]["reply_text"]
        self.write_answers(half=16, full=128, mutate=mutate)
        code, out, _err = self.grade()
        self.assertEqual(code, 0)
        codex = json.loads(out)["vendors"]["codex"]
        self.assertEqual((codex["half"]["correct"], codex["half"]["unanswered"], codex["half_counted"]), (15, 1, 16))

    # --- grade, refusals
    def test_refuses_item_answered_twice(self):
        def mutate(vendor, kind, rows):
            if vendor == "codex" and kind == "half":
                rows[1]["item_id"] = rows[0]["item_id"]
                rows[1]["packet_sha256"] = rows[0]["packet_sha256"]
        self.write_answers(mutate=mutate)
        self.assert_refused("answered twice")

    def test_refuses_missing_item(self):
        self.write_answers(mutate=lambda v, k, rows: rows.pop() if (v, k) == ("grok", "full") else None)
        self.assert_refused("have no row")

    def test_refuses_session_used_for_two_items(self):
        def mutate(vendor, kind, rows):
            if vendor == "claude" and kind == "full":
                rows[3]["session_id"] = "s-codex-half-3"
        self.write_answers(mutate=mutate)
        self.assert_refused("session")

    def test_refuses_model_change_inside_a_vendor(self):
        def mutate(vendor, kind, rows):
            if vendor == "gemini" and kind == "full":
                rows[9]["model"] = "gemini-model-y"
        self.write_answers(mutate=mutate)
        self.assert_refused("more than one model")

    def test_refuses_answer_to_another_prompt(self):
        def mutate(vendor, kind, rows):
            if vendor == "codex" and kind == "full":
                rows[0]["packet_sha256"] = "0" * 64
        self.write_answers(mutate=mutate)
        self.assert_refused("another prompt")

    def test_refuses_vendor_that_differs_from_the_file(self):
        def mutate(vendor, kind, rows):
            if vendor == "codex" and kind == "half":
                rows[0]["vendor"] = "claude"
        self.write_answers(mutate=mutate)
        self.assert_refused("differs from the file name")

    def test_refuses_extra_key_and_unknown_status(self):
        def extra(vendor, kind, rows):
            rows[0]["note"] = "x"
        self.write_answers(mutate=extra)
        self.assert_refused("fixed form")

        def status(vendor, kind, rows):
            rows[0]["status"] = "skipped"
        self.write_answers(mutate=status)
        self.assert_refused("unknown status")

    def test_refuses_extra_or_missing_answer_file(self):
        self.write_answers()
        (self.answers / "notes.txt").write_text("x")
        self.assert_refused("exactly one half and one full file")
        (self.answers / "notes.txt").unlink()
        (self.answers / "grok-full.jsonl").unlink()
        self.assert_refused("exactly one half and one full file")

    def test_refuses_changed_public_file_or_key(self):
        self.write_answers()
        self.public.write_bytes(self.public.read_bytes() + b"\n")
        self.assert_refused("public leak file does not match")
        put(self.public_manifest, {"leak_screen_public_sha256": sha(self.public)})
        self.oracle.write_bytes(self.oracle.read_bytes() + b" ")
        self.assert_refused("answer key does not match")

    def test_refuses_bad_key_and_bad_items(self):
        self.write_answers()
        bad = dict(self.oracle_doc, half_answers=dict(self.oracle_doc["half_answers"], **{"leak-half-000": 8}))
        put(self.oracle, bad)
        put(self.key_manifest, {"leak_screen_oracle_sha256": sha(self.oracle)})
        self.assert_refused("not an option index")
        bad = dict(self.oracle_doc, half_answers=dict(self.oracle_doc["half_answers"], **{"leak-half-000": True}))
        put(self.oracle, bad)
        put(self.key_manifest, {"leak_screen_oracle_sha256": sha(self.oracle)})
        self.assert_refused("not an option index")
        put(self.oracle, self.oracle_doc)
        put(self.key_manifest, {"leak_screen_oracle_sha256": sha(self.oracle)})
        self.public_doc["half_prompt_items"][0]["choices"][1] = self.public_doc["half_prompt_items"][0]["choices"][0]
        put(self.public, self.public_doc)
        put(self.public_manifest, {"leak_screen_public_sha256": sha(self.public)})
        self.assert_refused("eight different outputs")

    def test_refuses_to_overwrite_and_refuses_doubled_keys(self):
        self.write_answers()
        (self.out / "screen.json").write_text("{}")
        code, _out, err = self.grade()
        self.assertEqual(code, 2)
        self.assertIn("never overwritten", err)
        (self.out / "screen.json").unlink()
        path = self.answers / "codex-half.jsonl"
        lines = path.read_text().splitlines()
        lines[0] = lines[0][:-1] + ', "status": "ok"}'
        path.write_text("\n".join(lines) + "\n", newline="\n")
        self.assert_refused("appears twice")

    def test_fixed_numbers_of_the_gate(self):
        numbers = mod.gate_numbers()
        self.assertEqual(numbers["half_pass_probability_true_rate_one_in_four"], 0.037891)
        self.assertEqual(round(numbers["half_pass_probability_true_rate_one_in_eight"], 4), 0.9728)
        self.assertEqual(round(numbers["all_four_honest_vendors_pass"], 4), 0.8954)
        self.assertLess(mod.binom_cdf(128, 23, Fraction(1, 4)), Fraction(5, 100))
        self.assertGreater(mod.binom_cdf(128, 24, Fraction(1, 4)), Fraction(5, 100))


# ------------------------------------------------------------------ practice gate fixtures

def practice_docs(means=None, m3=None, ms=None, sd=None, clean=None, half=None, full=None,
                  stop=False, room=True, best="claude", legacy=None):
    means = means or {"codex": 0.55, "claude": 0.60, "gemini": 0.50, "grok": 0.45}
    m3 = m3 or {v: 0.25 for v in VENDORS}
    ms = ms or {v: 200000.0 for v in VENDORS}
    sd = sd or {v: 0.2 for v in VENDORS}
    clean = clean or {v: 0.0 for v in VENDORS}
    half = half or {v: 16 for v in VENDORS}
    full = full or {v: 120 for v in VENDORS}
    legacy = legacy or {v: means[v] * 0.9 for v in VENDORS}
    screen = {v: {"half_correct": half[v], "full_correct": full[v]} for v in VENDORS}
    vendors = {}
    for v in VENDORS:
        half_pass, full_pass = half[v] <= 23, full[v] >= 96
        vendors[v] = {
            "model": f"{v}-model-x", "mean_m1_fault": means[v], "mean_m3": m3[v], "mean_m1": legacy[v],
            "mean_m2": 0.5, "clean_false_positive_rate": clean[v], "mean_ms": ms[v], "strata": {},
            "screen": {"n": 128, "half_correct": half[v], "full_correct": full[v], "half_binom_p_at_025": 0.01,
                       "half_pass": half_pass, "full_pass": full_pass, "pass": half_pass and full_pass},
            "spread": {"n_pairs": 24, "paired_diff_sd": sd[v], "max_sd": 0.25, "stop_triggered": sd[v] > 0.25},
        }
    report = {"vendors": vendors, "stop": stop, "room_eligible": room, "best_solo": None if stop else best}
    return report, screen


def timing_doc(startup=5000, fast=8000, slow=15000, handoff=1000, reducer=1000, n_slow=8):
    row = {"startup_ms": [startup] * 48, "call_ms": [fast] * (48 - n_slow) + [slow] * n_slow}
    return {"schema": "wd.study.practice_timing.v1", "t_handoff_ms": handoff, "t_reducer_ms": reducer,
            "vendors": {v: {"startup_ms": list(row["startup_ms"]), "call_ms": list(row["call_ms"])} for v in VENDORS}}


POLICY = {"schema": "wd.study.time_policy.v1", "grid_ms": [300000, 400000, 500000, 600000], "practice_limit_ms": 600000}
POLICY_PATH = Path(__file__).resolve().parents[2] / "tools/study_w1/time-policy.json"


class PracticeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.count = 0

    def tearDown(self):
        self._tmp.cleanup()

    def gate(self, report=None, screen=None, timing=None, commitments=None, budget=600000, raw_report=None,
             drift=False, policy=None, manifest_digest=None, manifest_templates="b" * 64):
        if report is None:
            report, default_screen = practice_docs()
            screen = screen or default_screen
        self.count += 1
        folder = self.root / f"case{self.count}"
        folder.mkdir()
        report_path = folder / "practice.json"
        put(folder / "screen.json", screen)
        digest = sha(folder / "screen.json")
        put(folder / "time-policy.json", POLICY if policy is None else policy)
        policy_digest = sha(folder / "time-policy.json")
        full = {
            "templates_sha256": "b" * 64,
            "seed_commitment_sha256": "a" * 64,
            "time_policy_sha256": policy_digest,
            "practice_limit_ms": 600000,
        }
        if commitments is not None:
            full = commitments
        put(folder / "manifest-s0.json", {"templates_sha256": manifest_templates, "sha256": {"time-policy.json": policy_digest if manifest_digest is None else manifest_digest}})
        report = dict(report)
        report.setdefault("practice_budget_ms", budget)
        report.setdefault("time_policy_sha256", policy_digest)
        report.setdefault("synthetic_only", True)
        report.setdefault("screen_sha256", digest)
        report.setdefault("commitments", full)
        models = {k: {"model": v.get("model")} for k, v in report.get("vendors", {}).items()}
        if drift:
            models["codex"]["model"] = "other"
        put(folder / "leak.json", dict(synthetic_only=True, schema="wd.study.leak_report.v1",
                                       screen_sha256=digest, vendors=models))
        if raw_report is not None:
            report_path.write_text(raw_report, encoding="utf-8")
        else:
            put(report_path, report)
        put(folder / "screen.json", screen)
        put(folder / "timing.json", timing or timing_doc())
        put(folder / "commitments.json", full)
        code, out, err = run(["practice-gate", "--leak-report", str(folder / "leak.json"), "--practice-report", str(report_path), "--screen", str(folder / "screen.json"),
                              "--timing", str(folder / "timing.json"), "--commitments", str(folder / "commitments.json"),
                              "--manifest-s0", str(folder / "manifest-s0.json"), "--time-policy", str(folder / "time-policy.json"),
                              "--out-report", str(folder / "gate.json"), "--out-draft", str(folder / "draft.json")])
        return code, (json.loads(out) if out else None), err, folder

    def assert_refused(self, needle, **kw):
        code, _gate, err, folder = self.gate(**kw)
        self.assertEqual(code, 2, err)
        self.assertIn(needle, err)
        self.assertFalse((folder / "gate.json").exists())
        self.assertFalse((folder / "draft.json").exists())

    def test_all_gates_pass_and_draft_is_written(self):
        code, gate, err, folder = self.gate()
        self.assertEqual(code, 0, err)
        self.assertEqual(gate["best_solo"], "claude")
        self.assertEqual(gate["practice_budget_ms"], 600000)
        self.assertEqual(gate["time_policy_sha256"], sha(folder / "time-policy.json"))
        self.assertEqual(gate["budget"]["budget_ms"], 300000)
        self.assertEqual(gate["budget"]["drain_margin_ms"], 15000)
        self.assertEqual(gate["budget"]["need_per_slot_pass_ms"], 5000 + 2 * 8000 + 15000)
        self.assertEqual(gate["budget"]["grid"][0], {"budget_ms": 300000, "a4_slot_pass_ms": 37250, "fits": True})
        self.assertEqual(gate["vendors"]["claude"]["mean_m1_fault"], 0.60)
        self.assertAlmostEqual(gate["vendors"]["claude"]["mean_m1_legacy"], 0.54)
        draft = json.loads((folder / "draft.json").read_text())
        self.assertEqual(draft["best_solo"], "claude")
        self.assertEqual(draft["budget_ms"], 600000)
        self.assertEqual(draft["time_policy_sha256"], gate["time_policy_sha256"])
        self.assertEqual(draft["models"], {v: f"{v}-model-x" for v in VENDORS})
        self.assertEqual(draft["templates_sha256"], "b" * 64)
        self.assertIsNone(draft["seed_commitment_sha256"], "the study seed does not exist in Stage 2")
        self.assertEqual(draft["practice_seed_commitment_sha256"], "a" * 64)
        self.assertTrue(draft["status"].startswith("DRAFT"))
        self.assertEqual(draft["evidence"]["screen_sha256"], sha(folder / "screen.json"))

    def test_room_limits_are_inclusive(self):
        for means, best in (({"codex": 0.9, "claude": 0.5, "gemini": 0.5, "grok": 0.5}, "codex"),
                            ({"codex": 0.05, "claude": 0.05, "gemini": 0.1, "grok": 0.05}, "gemini"),
                            ({"codex": float(Fraction(432, 480)), "claude": 0.2, "gemini": 0.2, "grok": 0.2}, "codex")):
            report, screen = practice_docs(means=means, best=best)
            code, gate, err, _folder = self.gate(report=report, screen=screen)
            self.assertEqual(code, 0, err)
            self.assertTrue(gate["room_ok"])
            self.assertEqual(gate["best_solo"], best)

    def test_room_just_outside_ends_the_stage(self):
        for value in (float(Fraction(433, 480)), 0.95, float(Fraction(47, 480)), 0.0):
            means = {"codex": value, "claude": value / 2, "gemini": value / 2, "grok": value / 2}
            report, screen = practice_docs(means=means, stop=True, room=False)
            code, gate, err, folder = self.gate(report=report, screen=screen)
            self.assertEqual(code, 1, err)
            self.assertFalse(gate["room_ok"])
            self.assertIsNone(gate["best_solo"])
            self.assertEqual(gate["highest_solo_mean_vendor"], "codex")
            self.assertTrue(any("no room" in r for r in gate["stage_ends_because"]))
            self.assertTrue((folder / "gate.json").exists())
            self.assertFalse((folder / "draft.json").exists())

    def test_spread_limit(self):
        report, screen = practice_docs(sd={"codex": 0.25, "claude": 0.25, "gemini": 0.0, "grok": 0.1})
        self.assertEqual(self.gate(report=report, screen=screen)[0], 0)
        report, screen = practice_docs(sd={"codex": 0.2, "claude": 0.2, "gemini": 0.2500001, "grok": 0.2}, stop=True)
        code, gate, _err, _folder = self.gate(report=report, screen=screen)
        self.assertEqual(code, 1)
        self.assertEqual(gate["stage_ends_because"], ["repeat spread above 0.25: gemini"])

    def test_failed_leak_screen_ends_the_stage(self):
        report, screen = practice_docs(half={"codex": 16, "claude": 16, "gemini": 16, "grok": 24},
                                       full={"codex": 95, "claude": 120, "gemini": 120, "grok": 120}, stop=True)
        code, gate, _err, _folder = self.gate(report=report, screen=screen)
        self.assertEqual(code, 1)
        self.assertEqual(gate["stage_ends_because"], ["leak screen failed: codex", "leak screen failed: grok"])

    def test_best_solo_ties(self):
        same = {v: 0.5 for v in VENDORS}
        report, screen = practice_docs(means=same, m3={"codex": 0.1, "claude": 0.1, "gemini": 0.2, "grok": 0.1}, best="gemini")
        self.assertEqual(self.gate(report=report, screen=screen)[1]["best_solo"], "gemini")
        report, screen = practice_docs(means=same, ms={"codex": 200000.0, "claude": 200000.0, "gemini": 200000.0, "grok": 150000.0},
                                       best="grok")
        self.assertEqual(self.gate(report=report, screen=screen)[1]["best_solo"], "grok")
        report, screen = practice_docs(means=same, best="codex")
        self.assertEqual(self.gate(report=report, screen=screen)[1]["best_solo"], "codex")
        report, screen = practice_docs(means={"codex": 0.4, "claude": 0.5, "gemini": 0.5, "grok": 0.4}, best="claude")
        self.assertEqual(self.gate(report=report, screen=screen)[1]["best_solo"], "claude")

    def test_refuses_when_the_scorer_report_says_otherwise(self):
        report, screen = practice_docs(best="gemini")
        self.assert_refused("disagree", report=report, screen=screen)
        report, screen = practice_docs(stop=True)
        self.assert_refused("disagree", report=report, screen=screen)
        report, screen = practice_docs(room=False)
        self.assert_refused("disagree", report=report, screen=screen)
        report, screen = practice_docs(means={"codex": 0.95, "claude": 0.5, "gemini": 0.5, "grok": 0.5}, best="codex")
        self.assert_refused("disagree", report=report, screen=screen)

    def test_refuses_other_leak_counts_than_the_screen_file(self):
        report, screen = practice_docs()
        screen["grok"]["half_correct"] = 15
        self.assert_refused("other leak counts", report=report, screen=screen)
        report, screen = practice_docs()
        screen["grok"]["extra"] = 1
        self.assert_refused("screen counts", report=report, screen=screen)

    def test_refuses_bad_numbers(self):
        report, screen = practice_docs()
        report["vendors"]["codex"]["mean_m1_fault"] = True
        self.assert_refused("mean m1_fault", report=report, screen=screen)
        report, screen = practice_docs()
        report["vendors"]["codex"]["mean_m1_fault"] = 1.2
        self.assert_refused("mean m1_fault", report=report, screen=screen)
        report, screen = practice_docs()
        report["vendors"]["codex"]["mean_m1"] = "0.5"
        self.assert_refused("mean m1", report=report, screen=screen)
        report, screen = practice_docs()
        raw = json.dumps(report).replace('"mean_m2": 0.5', '"mean_m2": NaN', 1)
        self.assert_refused("not allowed", raw_report=raw, report=report, screen=screen)
        report, screen = practice_docs()
        del report["vendors"]["grok"]
        self.assert_refused("exactly the four vendors", report=report, screen=screen)
        report, screen = practice_docs()
        report["vendors"]["grok"]["spread"]["n_pairs"] = 23
        self.assert_refused("spread record", report=report, screen=screen)
        report, screen = practice_docs()
        report["vendors"]["grok"]["spread"]["stop_triggered"] = True
        self.assert_refused("contradicts", report=report, screen=screen)
        report, screen = practice_docs()
        report["vendors"]["grok"]["model"] = " "
        self.assert_refused("model missing", report=report, screen=screen)

    def test_clean_control_alarms_are_shown_with_their_upper_limit(self):
        report, screen = practice_docs(clean={"codex": 0.0, "claude": 1 / 12, "gemini": 0.25, "grok": 1.0})
        code, gate, err, _folder = self.gate(report=report, screen=screen)
        self.assertEqual(code, 0, err)
        self.assertEqual([gate["vendors"][v]["clean_controls_with_false_alarm"] for v in VENDORS], [0, 1, 3, 12])
        self.assertEqual(gate["vendors"]["codex"]["false_alarm_rate_upper_95"], round(1 - 0.05 ** (1 / 12), 4))
        self.assertEqual(gate["vendors"]["codex"]["false_alarm_rate_upper_95"], 0.2209)
        self.assertTrue(0.33 < gate["vendors"]["claude"]["false_alarm_rate_upper_95"] < 0.35)
        self.assertEqual(gate["vendors"]["grok"]["false_alarm_rate_upper_95"], 1.0)
        report, screen = practice_docs(clean={"codex": 0.05, "claude": 0.0, "gemini": 0.0, "grok": 0.0})
        self.assert_refused("not a count out of 12", report=report, screen=screen)

    def test_percentiles(self):
        self.assertEqual(mod.nearest_rank(list(range(1, 101)), 95, 100), 95)
        self.assertEqual(mod.nearest_rank(list(range(1, 49)), 95, 100), 46)
        self.assertEqual(mod.nearest_rank([7], 95, 100), 7)
        self.assertEqual(mod.upper_median(list(range(1, 49))), 25)
        self.assertEqual(mod.upper_median([3, 1, 2]), 2)

    def test_b_is_the_smallest_grid_value_that_fits(self):
        code, gate, _err, folder = self.gate(timing=timing_doc(handoff=10000, reducer=10000))
        self.assertEqual(code, 0)
        self.assertEqual([g["fits"] for g in gate["budget"]["grid"]], [False, True, True, True])
        self.assertEqual(gate["budget"]["budget_ms"], 400000)
        self.assertEqual(json.loads((folder / "draft.json").read_text())["budget_ms"], 600000)
        code, gate, _err, _folder = self.gate(timing=timing_doc(startup=20000, fast=14000, slow=26000))
        self.assertEqual(code, 0)
        self.assertEqual(gate["budget"]["need_per_slot_pass_ms"], 74000)
        self.assertEqual(gate["budget"]["budget_ms"], 600000)
        self.assertEqual(gate["budget"]["grid"][3]["a4_slot_pass_ms"], 74750)

    def test_one_slow_vendor_sets_the_need_for_all(self):
        timing = timing_doc()
        timing["vendors"]["grok"]["call_ms"] = [8000] * 40 + [30000] * 8
        timing["vendors"]["gemini"]["startup_ms"] = [5000] * 40 + [9000] * 8
        code, gate, _err, _folder = self.gate(timing=timing)
        self.assertEqual(code, 0)
        self.assertEqual(gate["budget"]["drain_margin_ms"], 30000)
        self.assertEqual(gate["budget"]["need_by_vendor_ms"]["gemini"], 9000 + 16000 + 30000)
        self.assertEqual(gate["budget"]["need_per_slot_pass_ms"], 55000)
        self.assertEqual(gate["budget"]["budget_ms"], 500000)

    def test_no_grid_value_fits_ends_the_stage(self):
        code, gate, _err, folder = self.gate(timing=timing_doc(startup=20000, fast=20000, slow=40000))
        self.assertEqual(code, 1)
        self.assertIsNone(gate["budget"]["budget_ms"])
        self.assertTrue(any("never raised above 600 s" in r for r in gate["stage_ends_because"]))
        self.assertFalse((folder / "draft.json").exists())

    def test_smallest_b_stays_diagnostic_and_the_draft_stays_at_the_limit(self):
        code, gate, err, folder = self.gate()
        self.assertEqual(code, 0, err)
        self.assertEqual(gate["budget"]["budget_ms"], 300000)
        self.assertEqual(gate["practice_budget_ms"], 600000)
        draft = json.loads((folder / "draft.json").read_text())
        self.assertEqual(draft["budget_ms"], 600000)
        self.assertEqual(draft["time_policy_sha256"], sha(folder / "time-policy.json"))
        self.assertFalse(mod.fits_limit(400000, 50001, 0))
        self.assertTrue(mod.fits_limit(500000, 50001, 0))
        with self.assertRaises(SystemExit):
            run(["practice-gate", "--practice-budget-ms", "400000"])

    def test_acceptance_grid_and_policy_rejections(self):
        for overhead in (0, 1, 7, 8, 8001):
            for point in (300000, 400000, 500000, 600000):
                edge = (point - overhead) // 8
                for need in (edge, edge + 1):
                    with self.subTest(overhead=overhead, need=need):
                        self.assertEqual(mod.fits_limit(600000, need, overhead),
                                         8 * need + overhead <= 600000)
        self.assert_refused("wrong grid or order", policy={**POLICY, "grid_ms": [300000.0, 400000, 500000, 600000]})
        self.assert_refused("limit other than 600000", policy={**POLICY, "practice_limit_ms": 400000})
        self.assert_refused("limit other than 600000", policy={**POLICY, "practice_limit_ms": 600000.0})
        self.assert_refused("wrong grid or order", policy={**POLICY, "grid_ms": [600000, 500000, 400000, 300000]})
        self.assert_refused("digest mismatch", manifest_digest="0" * 64)
        self.assert_refused("template commitment differs", manifest_templates="d" * 64)
        real = POLICY_PATH.read_bytes()
        self.assertEqual(hashlib.sha256(real).hexdigest(), "a378a1e155ac65adc4b4c6844b969537967201aa090211be6e6bcd7b4f82585d")
        manifest = POLICY_PATH.with_name("MANIFEST-S0.json").read_bytes()
        self.assertEqual(mod.load_time_policy(real, manifest, json.loads(manifest)["templates_sha256"]), hashlib.sha256(real).hexdigest())

    def test_report_requires_integer_limits(self):
        report, screen = practice_docs()
        report["practice_budget_ms"] = 600000.0
        self.assert_refused("wrong digest or budget", report=report, screen=screen)
        report["practice_budget_ms"] = 600000
        _, _, _, folder = self.gate()
        report["commitments"] = json.loads((folder / "practice.json").read_bytes())["commitments"]
        report["commitments"]["practice_limit_ms"] = 600000.0
        self.assert_refused("wrong digest or budget", report=report, screen=screen)

    def test_rejects_mismatched_budget_and_model(self):
        report, screen = practice_docs()
        report["practice_budget_ms"] = 400000
        self.assert_refused("wrong digest or budget", report=report, screen=screen)
        self.assert_refused("model drift", drift=True)

    def test_refuses_bad_timing(self):
        timing = timing_doc()
        timing["vendors"]["codex"]["call_ms"] = [8000] * 47
        self.assert_refused("at least 48", timing=timing)
        timing = timing_doc()
        timing["vendors"]["codex"]["startup_ms"][0] = 5000.0
        self.assert_refused("whole numbers", timing=timing)
        timing = timing_doc()
        timing["vendors"]["codex"]["startup_ms"][0] = -1
        self.assert_refused("whole numbers", timing=timing)
        timing = timing_doc()
        timing["vendors"]["codex"]["startup_ms"][0] = True
        self.assert_refused("whole numbers", timing=timing)
        timing = timing_doc()
        del timing["vendors"]["grok"]
        self.assert_refused("exactly the four vendors", timing=timing)
        timing = timing_doc()
        timing["t_handoff_ms"] = 1.5
        self.assert_refused("t_handoff_ms", timing=timing)
        timing = timing_doc()
        timing["schema"] = "other"
        self.assert_refused("fixed form", timing=timing)

    def test_refuses_bad_commitments(self):
        self.assert_refused("missing digest or limit", commitments={"seed_commitment_sha256": "a" * 63, "templates_sha256": "b" * 64})
        self.assert_refused("missing digest or limit", commitments={"seed_commitment_sha256": "A" * 64, "templates_sha256": "b" * 64,
                                                                    "time_policy_sha256": "c" * 64, "practice_limit_ms": 600000})

    def test_refuses_to_overwrite(self):
        code, _gate, _err, folder = self.gate()
        self.assertEqual(code, 0)
        code, _out, err = run(["practice-gate", "--leak-report", str(folder / "leak.json"), "--practice-report", str(folder / "practice.json"),
                               "--screen", str(folder / "screen.json"), "--timing", str(folder / "timing.json"),
                               "--commitments", str(folder / "commitments.json"),
                               "--manifest-s0", str(folder / "manifest-s0.json"), "--time-policy", str(folder / "time-policy.json"),
                               "--out-report", str(folder / "gate.json"), "--out-draft", str(folder / "draft2.json")])
        self.assertEqual(code, 2)
        self.assertIn("never overwritten", err)
        self.assertFalse((folder / "draft2.json").exists())


class TimingCase(unittest.TestCase):
    def test_synthetic_session_join(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sessions = {}
            for vendor in VENDORS:
                for repeat in (1, 2):
                    rows = []
                    for i in range(24):
                        sid = f"{vendor}-{repeat}-{i}"
                        sessions[sid] = dict(startup_ms=2, call_ms=[3, 5])
                        rows.append(dict(schema="wd.study.meter_row.v1", vendor=vendor, model="stub",
                                         arm="A1", task_id=str(i), session_id=sid, elapsed_ms=10,
                                         slot=0, pass_index=0, attempt=0, status="ok"))
                    (root / f"{vendor}-{repeat}.jsonl").write_text("\n".join(map(json.dumps, rows)))
            def check(samples, target):
                path = put(root / "samples.json", dict(synthetic=True, sessions=samples,
                                                       t_handoff_ms=5, t_reducer_ms=10))
                return run(["practice-timing", "--samples", str(path), "--meters", td,
                            "--out-timing", str(target)])[0]
            target = root / "timing.json"
            bad = sessions.copy()
            bad.pop(sid)
            for invalid in (bad, dict(sessions, extra={}), {**sessions, sid: dict(startup_ms=5, call_ms=[6])}):
                self.assertEqual(check(invalid, target), 2)
                self.assertFalse(target.exists())
            self.assertEqual(check(sessions, target), 0)
            self.assertEqual(len(json.loads(target.read_bytes())["vendors"]["grok"]["call_ms"]), 96)


class StandaloneCase(unittest.TestCase):
    def test_standard_library_only_and_no_way_out(self):
        tree = ast.parse(TOOL.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertEqual(names, {"__future__", "argparse", "hashlib", "json", "math", "os", "sys", "fractions",
                                 "pathlib", "typing"})
        text = TOOL.read_text(encoding="utf-8")
        for word in ("subprocess", "socket", "urllib", "http.client", "requests", "random", "os.system", "eval(", "exec("):
            self.assertNotIn(word, text, word)

    def test_runs_alone_from_the_command_line(self):
        done = subprocess.run([sys.executable, "-I", "-B", str(TOOL), "self-check"], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), mod.gate_numbers())
        done = subprocess.run([sys.executable, "-I", "-B", str(TOOL), "leak-plan", "--public", "missing.json",
                               "--public-manifest", "missing.json", "--out-dir", "."],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 2)
        self.assertIn("REFUSED", done.stderr)


class FrozenInventory(unittest.TestCase):
    def test_driver_bytes(self):
        import hashlib
        root = Path(__file__).resolve().parents[2]
        folder = root / "tools/study_w1_s2"
        doc = json.loads((folder / "MANIFEST-S2.json").read_bytes())
        expected = [folder / ".gitattributes", folder / "wd_study_stage2.py", Path(__file__).resolve()]
        self.assertIs(doc["synthetic_only"], True)
        self.assertIs(doc["live_authorized"], False)
        self.assertEqual(doc["sha256"], {
            p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in expected
        })


if __name__ == "__main__":
    unittest.main(verbosity=1)
