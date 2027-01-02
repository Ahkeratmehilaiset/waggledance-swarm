"""Synthetic only. Recomputes every fixed number and rule of STUDY-PROTOCOL-v1.md.

The protocol carries one machine-readable block (between the lines
"<!-- fixed-numbers:begin -->" and "<!-- fixed-numbers:end -->"). Each value in
that block is recomputed here from first principles, so the text cannot drift
from the arithmetic. The rules of rounds 15 to 19 (scoring, the paired test,
the multiple-test correction, the unknown-meter bounds, the Stage 2 screens and
their limits) are exercised on invented cases.

Run:  python -I -B tests/fable-5/test_protocol_numbers.py
"""
import json
import os
import random
import sys
import unittest
from fractions import Fraction as F

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
import w1_reference as ref  # noqa: E402


def fixed_numbers():
    with open(os.path.join(ROOT, "STUDY-PROTOCOL-v1.md"), encoding="utf-8") as f:
        text = f.read()
    a = text.index("<!-- fixed-numbers:begin -->")
    b = text.index("<!-- fixed-numbers:end -->")
    block = text[a:b]
    start = block.index("```json") + len("```json")
    return json.loads(block[start:block.rindex("```")])


N = fixed_numbers()


class LeakScreen(unittest.TestCase):
    def test_pass_count_is_the_largest_that_keeps_the_error_under_five_percent(self):
        s = N["leak_screen"]
        self.assertEqual(s["items_per_vendor"], 128)
        self.assertEqual(F(s["chance_if_knowledge_is_half"]), F(1, 4))
        self.assertEqual(ref.largest_pass_count(128, F(1, 4), F(5, 100)), s["pass_max_correct"])
        self.assertEqual(s["pass_max_correct"], 23)
        self.assertEqual(round(float(ref.binom_cdf(23, 128, F(1, 4))), 6), s["p_pass_at_one_quarter"])
        self.assertGreater(ref.binom_cdf(24, 128, F(1, 4)), F(5, 100))

    def test_upper_bound_at_the_pass_count_is_below_one_quarter(self):
        self.assertLess(ref.clopper_pearson_upper(23, 128), 0.25)
        self.assertGreater(ref.clopper_pearson_upper(24, 128), 0.25)

    def test_honest_vendors_usually_pass(self):
        s = N["leak_screen"]
        one = ref.binom_cdf(23, 128, F(1, 8))
        self.assertEqual(round(float(one), 4), s["p_pass_one_honest_vendor"])
        self.assertEqual(round(float(one) ** 4, 4), s["p_pass_four_honest_vendors"])

    def test_gate_limits(self):
        s = N["leak_screen"]
        self.assertEqual(s["control_min_correct"], 96)
        self.assertTrue(ref.leak_gate(23, 96))
        self.assertFalse(ref.leak_gate(24, 128))
        self.assertFalse(ref.leak_gate(0, 95))
        self.assertTrue(ref.leak_gate(0, 128))
        for bad in ((-1, 96), (23, 129), (True, 96), (2.0, 96)):
            with self.assertRaises(ValueError):
                ref.leak_gate(*bad)


class SampleSize(unittest.TestCase):
    def test_tasks_per_regime(self):
        s = N["sample_size"]
        alpha_each = F(s["alpha_family"]) / s["primary_tests"]
        self.assertEqual(s["primary_tests"], 4)
        self.assertEqual(F(s["alpha_family"]), F(5, 100))
        self.assertEqual(ref.n_for_effect(float(F(s["planning_effect_d"])), float(alpha_each), 0.80),
                         s["tasks_per_regime"])
        self.assertEqual(s["tasks_per_regime"], 48)
        self.assertEqual(s["tasks_total"], 2 * s["tasks_per_regime"])
        self.assertEqual(s["clean_controls_per_regime"] * 4, s["tasks_per_regime"])

    def test_smallest_visible_difference(self):
        s = N["sample_size"]
        d = ref.smallest_effect(48, 0.05 / 4, 0.80)
        self.assertEqual(round(d * 0.20, 2), s["mde_at_sd_0_20"])
        self.assertEqual(round(d * 0.30, 2), s["mde_at_sd_0_30"])
        self.assertEqual(ref.n_for_effect(0.10 / 0.30, 0.05 / 4, 0.80), s["tasks_for_0_10_at_sd_0_30"])

    def test_noise_limit(self):
        s = N["stage2"]
        self.assertEqual(s["repeat_difference_sd_limit"], 0.25)
        calm1 = [0.5, 0.6, 0.4, 0.7, 0.5, 0.6]
        calm2 = [0.6, 0.5, 0.5, 0.6, 0.6, 0.5]
        wild2 = [0.0, 1.0, 0.0, 1.0, 1.0, 0.0]
        self.assertFalse(ref.noise_stop(calm1, calm2, s["repeat_difference_sd_limit"]))
        self.assertTrue(ref.noise_stop(calm1, wild2, s["repeat_difference_sd_limit"]))
        # two pairs with differences 0.3 and 0: spread 0.2121, not above the limit
        self.assertAlmostEqual(ref.repeat_sd([0.3, 0.0], [0.0, 0.0]), 0.3 / 2 ** 0.5, places=12)
        self.assertFalse(ref.noise_stop([0.3, 0.0], [0.0, 0.0], 0.25))
        # differences 0.5 and 0: spread 0.3536, above the limit
        self.assertTrue(ref.noise_stop([0.5, 0.0], [0.0, 0.0], 0.25))
        self.assertEqual(s["practice_tasks"], 24)
        self.assertEqual(s["practice_runs_per_vendor"], 2 * s["practice_tasks"])


class Budget(unittest.TestCase):
    def test_preseed_time_policy(self):
        with open(os.path.join(ROOT, "time-policy.json"), encoding="utf-8") as f:
            policy = json.load(f)
        self.assertEqual(policy, {"schema": "wd.study.time_policy.v1",
                                  "practice_limit_ms": 600000,
                                  "grid_ms": [300000, 400000, 500000, 600000]})
        self.assertEqual(N["scoring"]["practice_limit_s"] * 1000, policy["practice_limit_ms"])
        self.assertEqual([x * 1000 for x in N["scoring"]["grid_s"]], policy["grid_ms"])

    def test_hours_for_both_caps(self):
        for key, b in (("at_600_s", 600), ("at_1200_s", 1200)):
            h = ref.hours(b, N["sample_size"]["tasks_total"])
            want = N["hours"][key]
            self.assertEqual(float(h["worker_hours"]), want["worker_hours"])
            self.assertEqual(float(h["clock_hours_slots_in_parallel"]), want["clock_hours_slots_in_parallel"])
            self.assertEqual(float(h["clock_hours_a2_one_after_another"]), want["clock_hours_a2_one_after_another"])
            self.assertEqual(float(h["best_solo_vendor_hours"]), want["best_solo_vendor_hours"])
        self.assertEqual(float(ref.hours(600)["best_solo_vendor_share"]), N["hours"]["best_solo_vendor_share"])

    def test_slot_times(self):
        b = N["budget"]
        self.assertEqual(b["b_max_s"], 600)
        ms = b["b_max_s"] * 1000
        self.assertEqual(ref.slot_ms("A1", ms), ms)
        self.assertEqual(ref.slot_ms("A2", ms), b["pool_slot_ms_at_b_max_no_overhead"])
        self.assertEqual(ref.slot_ms("A3", ms), b["pool_slot_ms_at_b_max_no_overhead"])
        self.assertEqual(ref.slot_ms("A4", ms), b["a4_slot_pass_ms_at_b_max_no_overhead"])
        for h, r in ((0, 0), (1000, 2000), (59999, 1)):
            self.assertLessEqual(8 * ref.slot_ms("A4", ms, h, r) + h + r, ms)
            self.assertLessEqual(4 * ref.slot_ms("A3", ms, 0, r) + r, ms)
        with self.assertRaises(ValueError):
            ref.slot_ms("A2", ms, 1000, 0)

    def test_submission_limit(self):
        self.assertEqual(N["scoring"]["max_traces_per_arm"], ref.K_MAX)


class Scoring(unittest.TestCase):
    def test_primary_score_table(self):
        cases = [
            # hits, submitted, planted, verdict, valid -> score
            (0, 0, 0, "CLEAN", True, F(1)),     # clean control, said clean
            (0, 0, 0, "NONE", True, F(0)),      # clean control, said nothing
            (0, 0, 0, "CLEAN", False, F(0)),    # crash or timeout
            (0, 2, 0, "FAULTS", True, F(0)),    # clean control, two false alarms
            (0, 0, 3, "CLEAN", True, F(0)),     # faults present, said clean
            (3, 3, 3, "FAULTS", True, F(1)),
            (2, 3, 3, "FAULTS", True, F(2, 3)),
            (1, 1, 3, "FAULTS", True, F(1, 2)),
            (3, 6, 3, "FAULTS", True, F(2, 3)),
            (0, 4, 2, "FAULTS", True, F(0)),
            (6, 6, 6, "FAULTS", True, F(1)),
            (3, 7, 3, "FAULTS", True, F(0)),    # more than K traces
            (2, 2, 3, "NONE", True, F(0)),
        ]
        for hits, sub, planted, verdict, valid, want in cases:
            self.assertEqual(ref.m1(hits, sub, planted, verdict, valid), want,
                             (hits, sub, planted, verdict, valid))

    def test_impossible_inputs_are_refused(self):
        for bad in ((4, 3, 5, "FAULTS"), (3, 3, 2, "FAULTS"), (0, 1, 0, "CLEAN"),
                    (0, 0, 2, "FAULTS"), (0, 0, 0, "MAYBE"), (-1, 0, 0, "CLEAN"),
                    (True, 1, 1, "FAULTS"), (1, 1, 7, "FAULTS")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ref.m1(*bad)

    def test_score_stays_between_zero_and_one(self):
        for planted in range(0, 7):
            for sub in range(1, 7):
                for hits in range(0, min(sub, planted) + 1):
                    s = ref.m1(hits, sub, planted, "FAULTS")
                    self.assertTrue(0 <= s <= 1)
                    self.assertEqual(s.denominator and 27720 % s.denominator, 0)

    def test_recall_and_exact(self):
        self.assertIsNone(ref.m2_recall(0, 0))
        self.assertEqual(ref.m2_recall(2, 3), F(2, 3))
        self.assertEqual(ref.m3_exact(3, 3, 3, "FAULTS"), 1)
        self.assertEqual(ref.m3_exact(3, 4, 3, "FAULTS"), 0)
        self.assertEqual(ref.m3_exact(0, 0, 0, "CLEAN"), 1)
        self.assertEqual(ref.m3_exact(0, 0, 0, "NONE"), 0)


class PairedTest(unittest.TestCase):
    def test_exact_method_equals_listing_every_sign_pattern(self):
        rng = random.Random(20261227)
        values = [F(2 * h, s + p) for p in range(0, 7) for s in range(1, 7)
                  for h in range(0, min(s, p) + 1)] + [F(0), F(1)]
        for n in (1, 2, 5, 9, 12):
            for _ in range(6):
                d = [rng.choice(values) - rng.choice(values) for _ in range(n)]
                self.assertEqual(ref.signflip_p_exact(d), ref.signflip_p_bruteforce(d), d)

    def test_known_values(self):
        self.assertEqual(ref.signflip_p_exact([F(1, 2)] * 5), F(2, 32))
        self.assertEqual(ref.signflip_p_exact([F(0)] * 7), F(1))
        self.assertEqual(ref.signflip_p_exact([F(1), F(-1)]), F(1))
        self.assertEqual(ref.signflip_p_exact([F(1, 3)] * 48), F(2, 2 ** 48))

    def test_two_sided_and_order_free(self):
        d = [F(1, 2), F(-1, 3), F(1, 6), F(2, 3), F(0), F(-1, 12), F(1, 4)]
        p = ref.signflip_p_exact(d)
        self.assertEqual(p, ref.signflip_p_exact([-x for x in d]))
        self.assertEqual(p, ref.signflip_p_exact(d[::-1]))

    def test_full_size_run_finishes(self):
        rng = random.Random(7)
        values = [F(2 * h, s + p) for p in range(1, 7) for s in range(1, 7)
                  for h in range(0, min(s, p) + 1)]
        d = [rng.choice(values) - rng.choice(values) for _ in range(48)]
        p = ref.signflip_p_exact(d)
        self.assertTrue(0 < p <= 1)
        self.assertEqual(p.denominator and (2 ** 48) % p.denominator, 0)

    def test_smallest_possible_p_can_pass_the_strictest_step(self):
        # With 48 tasks the test can reach far below 0.05 / 4.
        self.assertLess(F(2, 2 ** 48), F(5, 100) / 4)
        # With 5 tasks it cannot: 2 / 32 is above 0.0125. Sizes this small can never win.
        self.assertGreater(F(2, 32), F(5, 100) / 4)


class Holm(unittest.TestCase):
    def test_step_down(self):
        a = F(5, 100)
        self.assertEqual(ref.holm([F(1, 100), F(1, 1000), F(3, 100), F(4, 100)], a),
                         [True, True, False, False])
        self.assertEqual(ref.holm([F(125, 10000), F(1), F(1), F(1)], a), [True, False, False, False])
        self.assertEqual(ref.holm([F(126, 10000), F(1, 10 ** 6), F(1), F(1)], a),
                         [True, True, False, False])
        self.assertEqual(ref.holm([F(126, 10000)] * 4, a), [False] * 4)
        self.assertEqual(ref.holm([F(1, 1000)] * 4, a), [True] * 4)

    def test_a_failed_step_ends_the_procedure(self):
        # 0.02 fails at the second step (0.05 / 3), so 0.024 is not tested at 0.05 / 2.
        self.assertEqual(ref.holm([F(1, 1000), F(20, 1000), F(24, 1000), F(1)], F(5, 100)),
                         [True, False, False, False])

    def test_outcome_words(self):
        self.assertEqual(ref.outcome(F(1, 10), True), "team win")
        self.assertEqual(ref.outcome(F(-1, 10), True), "team loss")
        self.assertEqual(ref.outcome(F(1, 10), False), "no answer")
        self.assertEqual(N["outcomes"], ["team win", "team loss", "no answer"])


class UnknownMeterBounds(unittest.TestCase):
    def setUp(self):
        self.n = 48
        self.team = [F(1)] * self.n
        self.other = [F(0)] * self.n
        self.none = [False] * self.n

    def test_no_unknown_run_gives_one_outcome(self):
        self.assertEqual(ref.final_outcomes([(self.team, self.other, self.none, self.none)] * 4),
                         ["team win"] * 4)
        self.assertEqual(ref.final_outcomes([(self.other, self.team, self.none, self.none)] * 4),
                         ["team loss"] * 4)

    def test_a_few_unknown_runs_do_not_overturn_a_clear_result(self):
        unknown = [i < 3 for i in range(self.n)]
        self.assertEqual(ref.final_outcomes([(self.team, self.other, unknown, self.none)] * 4),
                         ["team win"] * 4)

    def test_many_unknown_runs_give_no_answer(self):
        unknown = [i < 30 for i in range(self.n)]
        self.assertEqual(ref.final_outcomes([(self.team, self.other, unknown, unknown)] * 4),
                         ["no answer"] * 4)

    def test_unknown_is_never_scored_as_zero(self):
        # A weak real difference that only looks like a win if unknown runs count as 0 for the comparator.
        team = [F(1, 2)] * self.n
        other = [F(1, 2)] * self.n
        unknown = [i < 24 for i in range(self.n)]
        (p_worst, mean_worst), (p_best, mean_best) = ref.bounded_outcomes(team, other, self.none, unknown)
        self.assertLess(mean_worst, 0)
        self.assertGreater(mean_best, 0)
        self.assertEqual(ref.final_outcomes([(team, other, self.none, unknown)]), ["no answer"])


    def test_one_unknown_run_already_decides_a_modest_true_gain(self):
        # 47 tasks with the gain 1/6 and one unknown team run: the bound sets that task to 0 - 1.
        team = [F(2, 3)] * self.n
        other = [F(1, 2)] * 40 + [F(1)] * 8
        clear = ref.final_outcomes([(team, [F(1, 2)] * self.n, self.none, self.none)])
        self.assertEqual(clear, ["team win"])
        unknown = [i == 47 for i in range(self.n)]
        (p_low, mean_low), _ = ref.bounded_outcomes(team, other, unknown, self.none)
        self.assertLess(mean_low, F(1, 6))


def _split(diffs):
    return [max(x, F(0)) for x in diffs], [max(-x, F(0)) for x in diffs]


def _diff(team, other):
    return [a - b for a, b in zip(team, other)]


class BoundRule(unittest.TestCase):
    """Section 9.3: Holm once, on one upper-bound p-value per comparison."""

    def test_raising_one_difference_never_raises_p_while_the_sum_keeps_its_sign(self):
        rng = random.Random(20261227)
        checked = 0
        for _ in range(400):
            n = rng.randint(3, 9)
            d = [F(rng.randint(-12, 12), 12) for _ in range(n)]
            i = rng.randrange(n)
            step = F(rng.randint(1, 24), 12)
            e = list(d)
            e[i] = d[i] + step
            if sum(d) > 0:
                self.assertLessEqual(ref.signflip_p_bruteforce(e), ref.signflip_p_bruteforce(d))
                checked += 1
            elif sum(e) < 0:
                self.assertGreaterEqual(ref.signflip_p_bruteforce(e), ref.signflip_p_bruteforce(d))
                checked += 1
        self.assertGreater(checked, 150)

    def test_holm_never_rejects_more_when_a_p_value_grows(self):
        grid = [F(k, 400) for k in (1, 3, 5, 6, 7, 9, 10, 15, 20, 30, 200)]
        rng = random.Random(1)
        for _ in range(3000):
            small = [rng.choice(grid) for _ in range(4)]
            large = [max(a, rng.choice(grid)) if rng.random() < 0.5 else a for a in small]
            for was, now in zip(ref.holm(small), ref.holm(large)):
                self.assertTrue(was or not now)

    def test_a_printed_outcome_holds_under_every_joint_filling(self):
        rng = random.Random(5)
        n, fills = 10, (F(0), F(1, 2), F(1))
        printed = 0
        for _ in range(120):
            comps = []
            for _c in range(2):
                sign = rng.choice((1, -1))
                d = [sign * F(rng.randint(0, 9), 12) for _ in range(n)]
                team, other = _split(d)
                unknown_team = [rng.random() < 0.15 for _ in range(n)]
                unknown_other = [rng.random() < 0.1 for _ in range(n)]
                comps.append((team, other, unknown_team, unknown_other))
            words = ref.final_outcomes(comps)
            slots = [(c, side, i) for c, comp in enumerate(comps) for side in (2, 3)
                     for i in range(n) if comp[side][i]]
            if len(slots) > 7:
                continue
            for c, word in enumerate(words):
                if word == "no answer":
                    continue
                printed += 1
                want = 1 if word == "team win" else -1
                for choice in _product(fills, len(slots)):
                    filled = [[list(comp[0]), list(comp[1])] for comp in comps]
                    for (cc, side, i), value in zip(slots, choice):
                        filled[cc][side - 2][i] = value
                    diffs = [_diff(t, o) for t, o in filled]
                    rejected = ref.holm([ref.signflip_p_exact(x) for x in diffs])
                    self.assertTrue(rejected[c])
                    self.assertGreater(want * sum(diffs[c]), 0)
        self.assertGreater(printed, 20)

    def test_two_run_rule_prints_a_win_that_one_filling_does_not_support(self):
        # Invented numbers, found by a seeded search. Comparison 0 has no unknown run.
        # Comparison 1 is a win and comparison 2 a loss, each with one unknown run.
        none = [False] * 48
        first = [i == 0 for i in range(48)]
        di = [F(x) for x in DI]
        dj = [F(x) for x in DJ]
        ti, oi = _split(di)
        tj, oj = _split(dj)
        tk, ok = _split([-x for x in dj])
        zero = [F(0)] * 48
        comps = [(ti, oi, none, none), (tj, oj, first, none), (tk, ok, none, first), (zero, zero, none, none)]
        self.assertEqual(ref.final_outcomes_two_runs(comps)[0], "team win")
        # One consistent filling: the unknown run of comparison 1 against the team,
        # the unknown run of comparison 2 for the team.
        tj_low = list(tj)
        tj_low[0] = F(0)
        ok_high = list(ok)
        ok_high[0] = F(0)
        ps = [ref.signflip_p_exact(di), ref.signflip_p_exact(_diff(tj_low, oj)),
              ref.signflip_p_exact(_diff(tk, ok_high)), F(1)]
        self.assertGreater(ps[0], F(5, 100) / 4)
        self.assertLess(ps[0], min(ps[1:]))
        self.assertFalse(ref.holm(ps)[0])
        self.assertEqual(ref.final_outcomes(comps)[0], "no answer")

    def test_the_bound_is_one_when_the_sign_changes_between_the_extremes(self):
        team = [F(1, 2)] * 48
        other = [F(1, 2)] * 48
        unknown = [i < 2 for i in range(48)]
        self.assertEqual(ref.bound_p(team, other, unknown, [False] * 48), (F(1), 0))

    def test_without_unknown_runs_the_rule_is_plain_holm(self):
        rng = random.Random(9)
        none = [False] * 12
        for _ in range(50):
            comps = []
            for _c in range(4):
                d = [F(rng.randint(-2, 9), 12) for _ in range(12)]
                team, other = _split(d)
                comps.append((team, other, none, none))
            ps = [ref.signflip_p_exact(_diff(t, o)) for t, o, _, _ in comps]
            want = [ref.outcome(sum(_diff(t, o)), r) for (t, o, _, _), r in zip(comps, ref.holm(ps))]
            self.assertEqual(ref.final_outcomes(comps), want)


class PoolingAndUnknownRuns(unittest.TestCase):
    """Sections 4 and 9.3: the numbers quoted there, recomputed or read from the kept output."""

    def setUp(self):
        import unknown_run_cost as cost
        self.cost = cost

    def test_four_perfect_slots(self):
        for planted in (1, 2, 3):
            traces = 4 * planted
            kept = min(N["scoring"]["max_traces_per_arm"], traces)
            dropped = traces - kept
            most_lost = dropped // 4                      # a fault is lost only when all 4 of its witnesses go
            scores = sorted({round(float(ref.m1(planted - lost, kept, planted, "FAULTS")), 2)
                             for lost in range(0, most_lost + 1)})
            want = sorted(set(N["pooling"]["four_perfect_slots_m1"][str(planted)]))
            self.assertEqual(scores, want)
            self.assertEqual(ref.m1(planted, planted, planted, "FAULTS"), 1)

    def test_one_fault_pool_mean(self):
        grid = [i / 1000 for i in range(0, 1001)]
        best = max((self.cost.pool_mean_one_fault(p), p) for p in grid)
        self.assertEqual(round(best[0], 3), N["pooling"]["one_fault_pool_mean_max"])
        self.assertEqual(best[1], N["pooling"]["one_fault_pool_mean_max_at_p"])
        first = next(p for p in grid[1:] if self.cost.pool_mean_one_fault(p) < p)
        self.assertEqual(first, N["pooling"]["one_fault_pool_below_solo_from_p"])
        for k, score in self.cost.pool_scores_same_fault().items():
            self.assertEqual(score, ref.m1(1, k, 1, "FAULTS"))

    def test_pool_ceiling_on_the_task_mix(self):
        top, at = self.cost.pool_ceiling_task_mix()
        self.assertEqual(round(top, 2), N["pooling"]["task_mix_pool_ceiling"])
        self.assertEqual(round(at, 2), N["pooling"]["task_mix_pool_ceiling_at_p"])
        self.assertEqual(round(self.cost.pool_mean_task_mix(1.0), 2), N["pooling"]["task_mix_pool_at_p_1"])
        self.assertEqual(round(top - N["sample_size"]["mde_at_sd_0_20"], 2),
                         N["pooling"]["solo_mean_above_which_a_gain_of_0_10_is_out_of_reach"])
        self.assertEqual(self.cost.solo_mean_task_mix(1.0), 1.0)

    def test_pool_ceiling_formula_against_a_plain_simulation(self):
        # The same model drawn task by task with the reference M1, seeded; no formula shared with the code under test.
        import random
        rng = random.Random(20261227)
        p = N["pooling"]["task_mix_pool_ceiling_at_p"]
        keep = N["scoring"]["max_traces_per_arm"]
        draws = 40000
        total = 0.0
        for _ in range(draws):
            if rng.random() < 0.25:
                total += 1.0
                continue
            planted = rng.choice((1, 2, 3))
            traces = [fault for fault in range(planted) for _slot in range(4) if rng.random() < p]
            if not traces:
                continue
            kept = rng.sample(traces, keep) if len(traces) > keep else traces
            total += float(ref.m1(len(set(kept)), len(kept), planted, "FAULTS"))
        self.assertAlmostEqual(total / draws, self.cost.pool_mean_task_mix(p), delta=0.01)

    def test_sessions_per_block_and_chance_of_a_known_pair(self):
        self.assertEqual(sum(self.cost.SESSIONS.values()), N["unknown_runs"]["sessions_per_block"])
        self.assertEqual(self.cost.pair_known_probability(("A3", "A1"), 0.0), 1.0)
        # Both arms last in the block: every one of the 17 sessions must be known.
        self.assertGreater(self.cost.pair_known_probability(("A3", "A1"), 0.01), 0.99 ** 17)
        self.assertLess(self.cost.pair_known_probability(("A3", "A1"), 0.01), 0.99 ** 5)

    def test_quoted_power_numbers_are_those_of_the_kept_output(self):
        with open(os.path.join(HERE, "unknown-run-cost.txt"), encoding="utf-8") as f:
            rows = f.read().splitlines()

        def numbers_after(prefix, marker):
            hit = [r for r in rows if r.startswith(prefix)]
            self.assertEqual(len(hit), 1, prefix)
            return hit[0].split(marker, 1)[1]

        mix = numbers_after("task mix", "mean M1 at most ")
        self.assertEqual(float(mix.split(",", 1)[0]), N["pooling"]["task_mix_pool_ceiling"])
        low = numbers_after("gain 0.10 spread 0.20 worst_fill -0.60", "= ").split()
        hard = numbers_after("gain 0.10 spread 0.20 worst_fill -1.00", "= ").split()
        self.assertEqual([float(x) for x in low[:3]], N["unknown_runs"]["power_gain_0_10_sd_0_20_fill_0_60"])
        self.assertEqual([float(x) for x in hard[:3]], N["unknown_runs"]["power_gain_0_10_sd_0_20_fill_1_00"])
        for one_in in (1000, 500, 200):
            tail = numbers_after("one session in %d unknown" % one_in, ": ")
            values = [float(part.rsplit(": ", 1)[1]) for part in tail.split("; ") if "fill" in part]
            self.assertEqual(len(values), 4)
            self.assertEqual([min(values), max(values)], N["unknown_runs"]["power_range_one_session_in_%d" % one_in])

    def test_isolation_counts_match_the_canary_when_it_is_beside(self):
        path = os.path.join(ROOT, "wd_study_isolation_canary.py")
        if not os.path.isfile(path):
            self.skipTest("wd_study_isolation_canary.py is not beside this bundle")
        import importlib.util
        spec = importlib.util.spec_from_file_location("w1_canary_for_counts", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(len(module.DENIALS), N["isolation"]["denials"])
        self.assertEqual(len(module.SCOPED), N["isolation"]["scoped_tools"])

    def test_room_limits_follow_from_the_smallest_visible_difference(self):
        low, high = N["stage2"]["room_limits_inclusive"]
        self.assertEqual(low, N["sample_size"]["mde_at_sd_0_20"])
        self.assertEqual(round(1 - high, 2), N["sample_size"]["mde_at_sd_0_20"])
        self.assertEqual(N["stage2"]["vendor_tie_order"], ["codex", "claude", "gemini", "grok"])


def _product(values, repeat):
    if repeat == 0:
        yield ()
        return
    for head in values:
        for tail in _product(values, repeat - 1):
            yield (head,) + tail


DI = (
    "1/12 0 1/6 -1/12 -1/4 -1/3 -1/6 -1/12 1/12 1/12 1/6 1/12 "
    "-1/12 -1/12 -1/3 1/12 1/6 1/6 1/12 1/12 1/4 1/12 1/4 1/6 "
    "1/6 1/3 0 0 -1/12 -1/12 5/12 5/12 1/12 1/6 1/3 1/4 "
    "1/3 -1/6 -1/12 1/6 1/3 1/12 -1/12 0 -1/12 -1/12 5/12 0 "
).split()
DJ = (
    "1/2 -1/6 1/6 1/6 1/6 1/12 1/3 -1/4 -1/6 -1/6 0 0 "
    "1/6 1/6 1/12 -1/12 0 1/4 1/4 1/12 0 5/12 0 1/4 "
    "1/3 0 1/4 -1/6 1/3 1/6 -1/4 1/4 -1/12 1/3 -1/12 1/12 "
    "1/6 0 1/6 0 1/4 1/12 1/6 -1/2 1/3 1/12 -1/4 1/12 "
).split()


if __name__ == "__main__":
    unittest.main(verbosity=1)
