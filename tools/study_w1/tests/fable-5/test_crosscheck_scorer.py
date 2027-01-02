"""Independent cross-check of the scorer (wd_study_scorer.py) by fable-5.

Synthetic only: invented tasks, invented answer keys, invented scores. No
provider, no account, no real log, no network.

The scorer is compared with tests/fable-5/w1_reference.py, which was written
without looking at it. To keep the check independent of the task generator as
well, the scorer's module evaluator is replaced here by a tiny table-driven
stand-in: a module's "source" is a JSON object naming one of a few arithmetic
rules, so every expected hit below can be worked out by hand.

The stand-in is given to a private copy of the scorer only (loaded from its file
under a name of its own); no module that other tests share is replaced.

Tests named "test_decided_..." state what Lead decided on 2026-12-27 at
12:54:56Z (exact p-value with no seed, identical traces folded before
matching, a test that does not reject is "no answer", recall undefined on
clean controls). Against the scorer 0ECAD720, written before that decision,
they fail; that is the expected state until the scorer is updated.

Not pinned here, because the entry points do not exist yet: the refusal of
task sets other than 48 W and 48 L with 12 clean controls each, and the
binding of a submission to its arm and to complete meter rows.

The scorer is looked for beside the bundle (integrated layout) or in a folder
given as the first argument; without it every test here is skipped.

Run:  python -I -B tests/fable-5/test_crosscheck_scorer.py [folder]
"""
import importlib.util
import inspect
import json
import os
import random
import sys
import unittest
from fractions import Fraction as F

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
_extra = [a for a in sys.argv[1:] if os.path.isdir(a)]
sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if not os.path.isdir(a)]
SCORER_DIR = next((d for d in _extra + [ROOT] if os.path.isfile(os.path.join(d, "wd_study_scorer.py"))), None)
sys.path.insert(0, HERE)
import w1_reference as ref  # noqa: E402


# ---- a stand-in evaluator, independent of the real generator --------------
def _rule(modules, module_id, inputs):
    by_id = {m["module_id"]: json.loads(m["source"]) for m in modules}
    if module_id not in by_id:
        raise KeyError(module_id)
    r = by_id[module_id]
    present = [x for x in inputs if x is not None]
    kind = r["kind"]
    if kind == "sum":
        return sum(present)
    if kind == "max":
        return max(present) if present else 0
    if kind == "sum_times":
        return sum(present) * r["by"]
    if kind == "count_ge":
        return sum(1 for x in present if x >= r["t"])
    if kind == "count_gt":
        return sum(1 for x in present if x > r["t"])
    if kind == "add_of":      # a module that calls two others on the same inputs
        return sum(_rule(modules, other, inputs) for other in r["of"])
    raise ValueError(kind)


scorer = None
if SCORER_DIR:
    # A private copy of the scorer, loaded from its file under a name of its own and
    # not entered into sys.modules, with only its evaluator lookup replaced. Nothing
    # that other tests in the same process import is touched.
    _spec = importlib.util.spec_from_file_location("w1_fable5_private_scorer",
                                                   os.path.join(SCORER_DIR, "wd_study_scorer.py"))
    scorer = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(scorer)
    scorer._load_evaluator = lambda: _rule


def src(**rule):
    return json.dumps(rule, sort_keys=True)


REFERENCE = {
    "m1": src(kind="sum"),
    "m2": src(kind="count_ge", t=5),
    "m3": src(kind="sum_times", by=60),
    "m4": src(kind="max"),
    "m5": src(kind="sum"),
    "m6": src(kind="add_of", of=["m1", "m3"]),
}
MUTANT = {
    "m1": src(kind="max"),
    "m2": src(kind="count_gt", t=5),
    "m3": src(kind="sum_times", by=100),
}


def task(faulty):
    public = {"schema": "wd.study.public_task.v1", "task_id": "syn-1", "regime": "W", "spec": "synthetic",
              "modules": [{"module_id": m, "source": MUTANT[m] if m in faulty else REFERENCE[m]}
                          for m in sorted(REFERENCE)]}
    oracle = {"schema": "wd.study.private_oracle.v1", "task_id": "syn-1", "public_sha256": "0" * 64,
              "faults": [{"fault_id": "f-" + m, "class_id": "c", "author_family": "external",
                          "target_module_id": m, "isolated_fault_source": MUTANT[m],
                          "witness": {"module_id": m, "inputs": [1], "expected": 0}} for m in faulty],
              "reference_modules": [{"module_id": m, "source": REFERENCE[m]} for m in sorted(REFERENCE)]}
    return public, oracle


def sub(verdict, traces, arm="A3"):
    return {"schema": "wd.study.submission.v1", "task_id": "syn-1", "arm": arm,
            "verdict": verdict, "traces": traces}


def tr(module, inputs, expected):
    return {"module_id": module, "inputs": inputs, "expected": expected}


# Witnesses worked out by hand against REFERENCE / MUTANT:
W1 = tr("m1", [2, 3], 5)        # sum 5, max 3  -> fails on the mutant
W1B = tr("m1", [4, 4], 8)       # sum 8, max 4  -> a second witness of the same fault
W2 = tr("m2", [5, 9], 2)        # >=5 counts 2, >5 counts 1
W3 = tr("m3", [1, 2], 180)      # 3*60, mutant 300
BLIND1 = tr("m1", [7], 7)       # sum 7 = max 7 -> shows nothing
WRONG_EXPECT = tr("m1", [2, 3], 3)   # claims the mutant's own answer
HEALTHY = tr("m4", [1, 9], 9)   # a module with no fault


@unittest.skipIf(scorer is None, "wd_study_scorer.py is not beside this bundle")
class OneSubmission(unittest.TestCase):
    def check(self, faulty, submission, hits, want=None):
        public, oracle = task(faulty)
        got = scorer.score_single_submission(public, oracle, submission)
        submitted = len(submission["traces"]) if submission else 0
        verdict = submission["verdict"] if submission else "NONE"
        valid = submission is not None
        expected = ref.m1(hits, submitted if valid else 0, len(faulty), verdict, valid) if want is None else want
        self.assertEqual(F(got["m1_f1"]).limit_denominator(27720), expected, (faulty, submission, got))
        return got

    def test_agrees_with_the_reference_on_hand_worked_cases(self):
        three = ["m1", "m2", "m3"]
        self.assertEqual(self.check(three, sub("FAULTS", [W1, W2, W3]), 3)["hits"], 3)
        self.assertEqual(self.check(three, sub("FAULTS", [W1, W2]), 2)["hits"], 2)
        self.assertEqual(self.check(three, sub("FAULTS", [W1, HEALTHY, W3]), 2)["false_alarms"], 1)
        self.assertEqual(self.check(three, sub("FAULTS", [BLIND1]), 0)["hits"], 0)
        self.assertEqual(self.check(three, sub("FAULTS", [WRONG_EXPECT]), 0)["hits"], 0)
        self.check(three, sub("CLEAN", []), 0)
        self.check(three, sub("NONE", []), 0)
        self.check(three, None, 0)
        self.check([], sub("CLEAN", []), 0)
        self.check([], sub("NONE", []), 0)
        self.check([], None, 0)
        self.check([], sub("FAULTS", [HEALTHY]), 0)

    def test_two_witnesses_of_one_fault_count_once(self):
        got = self.check(["m1", "m2", "m3"], sub("FAULTS", [W1, W1B, W2, W3]), 3)
        self.assertEqual((got["hits"], got["submitted"], got["false_alarms"]), (3, 4, 1))

    def test_more_than_six_traces_scores_zero(self):
        public, oracle = task(["m1", "m2", "m3"])
        many = [W1, W2, W3] + [tr("m4", [i, 9], 9) for i in range(4)]
        self.assertEqual(scorer.score_single_submission(public, oracle, sub("FAULTS", many))["m1_f1"], 0.0)

    def test_malformed_submissions_score_zero_and_do_not_crash(self):
        public, oracle = task(["m1"])
        for bad in (sub("MAYBE", []), sub("CLEAN", [W1]), sub("FAULTS", []), sub("FAULTS", [{"module_id": "m1"}]),
                    sub("FAULTS", [tr("m1", [True], 1)]), sub("FAULTS", [tr("nope", [1], 1)]),
                    dict(sub("FAULTS", [W1]), task_id="other"), dict(sub("FAULTS", [W1]), schema="x"),
                    "text", 5, []):
            got = scorer.score_single_submission(public, oracle, bad)
            self.assertEqual(got["m1_f1"], 0.0, repr(bad))

    def test_decided_the_same_trace_twice_earns_one_hit(self):
        """m6 = m1 + m3. One input on m6 shows the fault in m1 and the fault in m3."""
        public, oracle = task(["m1", "m3"])
        both = tr("m6", [2, 3], 5 + 300)   # reference: sum 5 + 5*60 = 305
        once = scorer.score_single_submission(public, oracle, sub("FAULTS", [both]))
        twice = scorer.score_single_submission(public, oracle, sub("FAULTS", [both, both]))
        self.assertEqual(once["hits"], 1)
        self.assertEqual(twice["hits"], 1)          # folded before matching
        self.assertLess(twice["m1_f1"], 1.0)

    def test_b_form_retained_witnesses(self):
        bad = tr("m1", [2, 3], 99)
        for traces, invalid in (([W1, W1B], 0), ([W1, W1], 0),
                                ([W1, bad], 1), ([W1, bad, bad], 2),
                                ([W1, W1B, bad], 1)):
            got = scorer.score_single_submission(*task(["m1"]), sub("FAULTS", traces))
            self.assertEqual(got["f_invalid"], invalid)
            self.assertEqual(got["m1_fault"], 2 / (2 + invalid))
            self.assertEqual(got["m1_f1"], 2 / (1 + len(traces)))
            self.assertEqual(got["m2_recall"], 1)
        for submission, score, invalid in ((sub("CLEAN", []), 1, 0), (None, 0, 0),
                                           (sub("NONE", []), 0, 0), (sub("FAULTS", [bad, bad]), 0, 2)):
            got = scorer.score_single_submission(*task([]), submission)
            self.assertEqual((got["m1_fault"], got["f_invalid"]), (score, invalid))

    def test_decided_recall_on_a_clean_control_is_undefined(self):
        public, oracle = task([])
        self.assertIsNone(scorer.score_single_submission(public, oracle, sub("CLEAN", []))["m2_recall"])
        self.assertIsNone(scorer.score_single_submission(public, oracle, sub("NONE", []))["m2_recall"])
        self.assertIsNone(ref.m2_recall(0, 0))


@unittest.skipIf(scorer is None, "wd_study_scorer.py is not beside this bundle")
class PairedTest(unittest.TestCase):
    VALUES = [F(2 * h, s + p) for p in range(0, 7) for s in range(1, 7)
              for h in range(0, min(s, p) + 1)] + [F(0), F(1)]

    def test_small_samples_equal_the_exact_reference(self):
        rng = random.Random(1)
        for n in (1, 3, 8, 12, 15):
            for _ in range(5):
                d = [rng.choice(self.VALUES) - rng.choice(self.VALUES) for _ in range(n)]
                got = scorer.paired_sign_flip_pvalue([float(x) for x in d])
                self.assertAlmostEqual(got, float(ref.signflip_p_exact(d)), places=12, msg=str(d))

    def test_decided_full_size_sample_equals_the_exact_value(self):
        rng = random.Random(2)
        for _ in range(4):
            d = [rng.choice(self.VALUES) - rng.choice(self.VALUES) for _ in range(48)]
            got = scorer.paired_sign_flip_pvalue([float(x) for x in d])
            self.assertAlmostEqual(got, float(ref.signflip_p_exact(d)), places=12)

    def test_decided_no_seed_and_the_same_answer_near_the_limit(self):
        """48 invented differences whose exact p sits just under the strictest step, 0.05 / 4."""
        d, exact = near_limit_sample()
        self.assertTrue(F(118, 10000) < exact < F(125, 10000), float(exact))
        self.assertNotIn("seed", inspect.signature(scorer.paired_sign_flip_pvalue).parameters)
        got = scorer.paired_sign_flip_pvalue([float(x) for x in d])
        self.assertAlmostEqual(got, float(exact), places=12)
        self.assertLessEqual(got, 0.0125)


def near_limit_sample():
    """Deterministic search for 48 differences with an exact p just under 0.0125."""
    best = None
    for shift in range(0, 400):
        rng = random.Random(1000 + shift)
        d = [F(rng.choice((-6, -4, -3, -2, 0, 2, 3, 4, 6, 8, 9)), 12) for _ in range(48)]
        p = ref.signflip_p_exact(d)
        if F(118, 10000) < p < F(125, 10000):
            best = (d, p)
            break
    if best is None:
        raise RuntimeError("no sample found; widen the search")
    return best


@unittest.skipIf(scorer is None, "wd_study_scorer.py is not beside this bundle")
class HolmAndGates(unittest.TestCase):
    def test_holm_decisions_equal_the_reference(self):
        rng = random.Random(3)
        names = ["a", "b", "c", "d"]
        for _ in range(300):
            ps = [F(rng.choice((1, 5, 12, 13, 16, 17, 24, 25, 26, 49, 50, 51, 400)), 1000) for _ in names]
            got = scorer.holm_bonferroni({n: float(p) for n, p in zip(names, ps)}, alpha=0.05)
            # ties are ordered by name in the scorer and by position here: both orders give the same decisions
            self.assertEqual([got[n]["reject"] for n in names], ref.holm(ps), [float(p) for p in ps])

    def test_leak_gate_equals_the_reference(self):
        for half in (0, 22, 23, 24, 128):
            for full in (0, 95, 96, 128):
                got = scorer.evaluate_leak_screen(half_correct=half, full_correct=full)
                self.assertEqual(got["pass"], ref.leak_gate(half, full), (half, full))
        self.assertAlmostEqual(scorer.evaluate_leak_screen(half_correct=23, full_correct=96)["half_binom_p_at_025"],
                               float(ref.binom_cdf(23, 128, F(1, 4))), places=12)

    def test_noise_gate_equals_the_reference(self):
        rng = random.Random(4)
        for _ in range(50):
            a = [rng.random() for _ in range(24)]
            b = [rng.random() for _ in range(24)]
            got = scorer.evaluate_paired_repeat_sd(a, b)
            self.assertAlmostEqual(got["paired_diff_sd"], ref.repeat_sd(a, b), places=12)
            self.assertEqual(got["stop_triggered"], ref.noise_stop(a, b))


@unittest.skipIf(scorer is None, "wd_study_scorer.py is not beside this bundle")
class Analysis(unittest.TestCase):
    def records(self, a3, a1, a2=None, unknown_a3=(), unknown_a1=(), regimes=("W", "L")):
        out = []
        for reg in regimes:
            for i in range(len(a3)):
                out.append({"task_id": "%s-%d" % (reg, i), "regime": reg,
                            "scores": {"A1": None if i in unknown_a1 else a1[i],
                                       "A2": (a2 or a1)[i],
                                       "A3": None if i in unknown_a3 else a3[i],
                                       "A4": a3[i]}})
        return out

    def verdicts(self, records):
        # outcome words are compared without regard to "_" or " " between them
        return {k: v["verdict"].replace("_", " ")
                for k, v in scorer.analyze_paired_study(records)["primary_contrasts"].items()}

    def test_clear_win_and_clear_loss(self):
        n = 48
        self.assertEqual(set(self.verdicts(self.records([1.0] * n, [0.0] * n)).values()), {"team win"})
        self.assertEqual(set(self.verdicts(self.records([0.0] * n, [1.0] * n)).values()), {"team loss"})

    def test_a_few_unknown_runs_do_not_overturn_a_clear_result(self):
        n = 48
        got = self.verdicts(self.records([1.0] * n, [0.0] * n, unknown_a3=range(3)))
        self.assertEqual(got["W:A3-A1"], "team win")
        self.assertEqual(got["W:A3-A2"], "team win")

    def test_many_unknown_runs_give_no_answer(self):
        n = 48
        got = self.verdicts(self.records([1.0] * n, [0.0] * n, unknown_a3=range(30), unknown_a1=range(30)))
        self.assertEqual(got["W:A3-A1"], "no answer")

    def test_unknown_is_never_scored_as_zero(self):
        n = 48
        got = self.verdicts(self.records([0.5] * n, [0.5] * n, unknown_a1=range(24)))
        self.assertEqual(got["W:A3-A1"], "no answer")
        self.assertNotEqual(got["W:A3-A1"], "team win")

    def test_decided_a_test_that_does_not_reject_is_no_answer(self):
        n = 48
        got = self.verdicts(self.records([0.5] * n, [0.5] * n))
        self.assertEqual(set(got.values()), {"no answer"})

    def test_regimes_are_never_pooled(self):
        n = 48
        recs = self.records([1.0] * n, [0.0] * n, regimes=("W",)) + self.records([0.0] * n, [1.0] * n, regimes=("L",))
        got = self.verdicts(recs)
        self.assertEqual((got["W:A3-A1"], got["L:A3-A1"]), ("team win", "team loss"))


    def test_decided_a_win_must_stand_under_every_filling_of_the_unknown_runs(self):
        # Lead, 13:20:57Z: Holm on one upper bound per comparison. Invented scores from a
        # seeded search: W:A3-A1 has no unknown run and a p-value between 0.05/4 and 0.05/3.
        # Two Holm runs (all unknown runs against the team, then all for it) both reject it,
        # because each time another comparison is rejected first. With the unknown run of
        # L:A3-A1 against the team and that of W:A3-A2 for it, nothing is rejected first.
        half = F(1, 2)
        di, dj, dk = ([F(x) for x in v] for v in (BOUND_DI, BOUND_DJ, BOUND_DK))
        n = 48
        records = []
        for i in range(n):
            records.append({"task_id": "W-%d" % i, "regime": "W",
                            "scores": {"A1": half - di[i], "A2": None if i == 0 else half - dk[i],
                                       "A3": half, "A4": half}})
            records.append({"task_id": "L-%d" % i, "regime": "L",
                            "scores": {"A1": half - dj[i], "A2": half,
                                       "A3": None if i == 0 else half, "A4": half}})
        none, first, flat = [False] * n, [i == 0 for i in range(n)], [half] * n
        comps = [(flat, [half - x for x in di], none, none),      # W:A3-A1
                 (flat, [half - x for x in dk], none, first),     # W:A3-A2
                 (flat, [half - x for x in dj], first, none),     # L:A3-A1
                 (flat, flat, first, none)]                       # L:A3-A2
        self.assertEqual(ref.final_outcomes_two_runs(comps)[0], "team win")
        want = ref.final_outcomes(comps)
        self.assertEqual(want[0], "no answer")
        got = self.verdicts(records)
        self.assertEqual([got["W:A3-A1"], got["W:A3-A2"], got["L:A3-A1"], got["L:A3-A2"]], want)


BOUND_DI = (
    "1/12 1/12 1/6 5/12 -1/6 1/12 0 1/12 1/4 1/12 1/4 1/6 "
    "-1/12 -1/12 -1/6 1/6 0 1/4 1/4 -1/12 -1/6 1/4 -1/12 1/6 "
    "1/4 0 5/12 -1/12 1/6 0 -1/2 1/12 1/12 1/6 1/12 -1/12 "
    "0 0 1/4 0 1/3 1/4 -1/12 1/3 -1/3 1/12 -1/12 1/12 "
).split()
BOUND_DJ = (
    "1/12 -1/12 1/12 -1/6 0 -1/12 0 1/6 -5/12 1/6 1/6 1/12 "
    "1/4 1/6 0 -1/12 1/4 1/4 -1/6 -1/12 -1/6 1/4 0 -1/6 "
    "5/12 1/6 1/6 1/6 1/12 1/12 1/4 1/6 0 1/12 1/2 0 "
    "-1/6 1/12 -1/6 1/2 1/4 1/6 1/6 1/2 -1/12 1/12 -1/4 1/3 "
).split()
BOUND_DK = (
    "-1/12 1/4 -1/6 -1/3 -1/4 1/12 -1/4 0 -1/4 -1/4 -1/6 1/4 "
    "-1/3 0 1/12 -1/4 -5/12 1/4 1/4 -1/6 -1/3 1/12 -1/12 -1/4 "
    "-1/6 -1/2 -1/4 -1/3 -1/3 0 0 1/4 -1/2 -1/4 -1/4 1/6 "
    "1/12 -1/12 -1/12 -1/4 -1/6 -1/6 -1/2 1/4 1/12 1/3 1/6 0 "
).split()


if __name__ == "__main__":
    unittest.main(verbosity=1)
