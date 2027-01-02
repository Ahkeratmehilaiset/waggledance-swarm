"""Independent reference computations for Study-W1 (fable-5, Stage 0).

Small, slow-but-obvious versions of every number and rule the protocol fixes,
written without looking at the scorer or the supervisor, so that those can be
cross-checked against something that shares no code with them.

Python standard library only. No repository imports. No randomness: the
permutation test here is exact.
"""
import itertools
import math
from fractions import Fraction

K_MAX = 6


# ---------- binomial screen (Stage 2 leak gate) ---------------------------
def binom_cdf(k, n, p):
    """P[X <= k] for X ~ Binomial(n, p), exact with fractions when p is one."""
    p = Fraction(p)
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(0, k + 1))


def largest_pass_count(n, p0, alpha):
    """Largest k with P[X <= k | p0] <= alpha, or None."""
    best = None
    for k in range(0, n + 1):
        if binom_cdf(k, n, p0) <= Fraction(alpha):
            best = k
        else:
            break
    return best


def clopper_pearson_upper(x, n, conf=0.95):
    """One-sided upper bound: the p at which P[X <= x | p] = 1 - conf."""
    lo, hi = 0.0, 1.0
    target = 1.0 - conf
    for _ in range(200):
        mid = (lo + hi) / 2
        if float(binom_cdf(x, n, Fraction(mid))) > target:
            lo = mid
        else:
            hi = mid
    return hi


def leak_gate(half_correct, full_correct, n=128, pass_max=23, control_min=96):
    """True when one vendor passes: few half-prompt hits and enough full-prompt hits."""
    for v in (half_correct, full_correct):
        if type(v) is not int or not 0 <= v <= n:
            raise ValueError("count")
    return half_correct <= pass_max and full_correct >= control_min


# ---------- sample size ----------------------------------------------------
def norm_cdf(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def norm_ppf(q):
    lo, hi = -10.0, 10.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if norm_cdf(mid) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def n_for_effect(d, alpha_two_sided, power, small_sample=True):
    """Tasks needed for a paired two-sided test at standardised effect d."""
    za = norm_ppf(1 - alpha_two_sided / 2)
    zb = norm_ppf(power)
    n = ((za + zb) / d) ** 2 + (za * za / 2 if small_sample else 0.0)
    return math.ceil(n - 1e-9)


def smallest_effect(n, alpha_two_sided, power):
    """Standardised effect d detectable with n tasks (inverse of n_for_effect)."""
    za = norm_ppf(1 - alpha_two_sided / 2)
    zb = norm_ppf(power)
    return (za + zb) / math.sqrt(n - za * za / 2)


# ---------- budget arithmetic ---------------------------------------------
def slot_ms(arm, budget_ms, handoff_ms=0, reducer_ms=0):
    div = {"A1": 1, "A2": 4, "A3": 4, "A4": 8}[arm]
    if arm != "A4" and handoff_ms:
        raise ValueError("handoff belongs to A4 only")
    return (budget_ms - handoff_ms - reducer_ms) // div


def hours(budget_s, tasks=96):
    """Worker and clock hours of Stage 3 for one cap B (seconds)."""
    f = Fraction(budget_s * tasks, 3600)
    return {
        "worker_hours": f * 4,                       # four arms, B each
        "clock_hours_slots_in_parallel": f * Fraction(7, 4),   # B + B/4 + B/4 + B/4
        "clock_hours_a2_one_after_another": f * Fraction(5, 2),  # B + B + B/4 + B/4
        "best_solo_vendor_hours": f * Fraction(5, 2),  # A1 B + A2 B + A3 B/4 + A4 B/4
        "best_solo_vendor_share": Fraction(5, 8),
    }


# ---------- scoring ---------------------------------------------------------
def m1(hits, submitted, planted, verdict, valid_submission=True):
    """Primary score of one arm on one task, as a Fraction in [0, 1].

    hits       matched planted faults (one trace matches at most one fault)
    submitted  number of traces handed in
    planted    number of faults in the task (0 on a clean control)
    verdict    "CLEAN", "FAULTS" or "NONE"
    valid_submission False for crash, timeout, missing or malformed submission
    """
    for v in (hits, submitted, planted):
        if type(v) is not int or v < 0:
            raise ValueError("count")
    if hits > submitted or hits > planted or planted > K_MAX:
        raise ValueError("impossible counts")
    if verdict not in ("CLEAN", "FAULTS", "NONE"):
        raise ValueError("verdict")
    if not valid_submission or submitted > K_MAX or verdict == "NONE":
        return Fraction(0)
    if verdict == "CLEAN":
        if submitted:
            raise ValueError("CLEAN carries no trace")
        return Fraction(1) if planted == 0 else Fraction(0)
    if submitted == 0:
        raise ValueError("FAULTS carries at least one trace")
    return Fraction(2 * hits, submitted + planted)


def m2_recall(hits, planted):
    """Recall; None on a clean control, where it is not defined."""
    return None if planted == 0 else Fraction(hits, planted)


def m3_exact(hits, submitted, planted, verdict, valid_submission=True):
    return 1 if m1(hits, submitted, planted, verdict, valid_submission) == 1 else 0


# ---------- the paired test --------------------------------------------------
def signflip_p_bruteforce(diffs):
    """Two-sided exact p by listing all 2^n sign patterns (small n only)."""
    diffs = [Fraction(d) for d in diffs]
    n = len(diffs)
    if not 0 < n <= 20:
        raise ValueError("n")
    observed = abs(sum(diffs))
    count = 0
    for signs in itertools.product((1, -1), repeat=n):
        if abs(sum(s * d for s, d in zip(signs, diffs))) >= observed:
            count += 1
    return Fraction(count, 2 ** n)


def signflip_p_exact(diffs):
    """Two-sided exact p for any n, by counting subset sums with whole numbers.

    Under the null each paired difference keeps its size and takes a random
    sign. Scores are fractions with small denominators, so every difference is
    a whole multiple of 1/den; the number of sign patterns reaching each total
    is the coefficient of a product of (1 + x^a) terms, held in one big integer.
    """
    diffs = [Fraction(d) for d in diffs]
    n = len(diffs)
    if n == 0:
        raise ValueError("n")
    den = 1
    for d in diffs:
        den = den * d.denominator // math.gcd(den, d.denominator)
    whole = [int(d * den) for d in diffs]
    sizes = [abs(w) for w in whole]
    total = sum(sizes)
    observed = abs(sum(whole))
    width_bytes = (n + 1) // 8 + 1
    shift = 8 * width_bytes
    poly = 1
    for a in sizes:
        poly = poly + (poly << (a * shift))
    raw = poly.to_bytes((total + 1) * width_bytes, "little")
    count = 0
    for u in range(0, total + 1):
        if abs(2 * u - total) >= observed:
            count += int.from_bytes(raw[u * width_bytes:(u + 1) * width_bytes], "little")
    return Fraction(count, 2 ** n)


def holm(pvalues, alpha=Fraction(5, 100)):
    """Holm step-down. Returns a list of True (rejected) in the input order."""
    m = len(pvalues)
    order = sorted(range(m), key=lambda i: (pvalues[i], i))
    rejected = [False] * m
    for rank, i in enumerate(order):
        if Fraction(pvalues[i]) <= Fraction(alpha) / (m - rank):
            rejected[i] = True
        else:
            break
    return rejected


def outcome(mean_diff, rejected):
    """The three printable outcomes of one comparison (team minus comparator)."""
    if not rejected or mean_diff == 0:
        return "no answer"
    return "team win" if mean_diff > 0 else "team loss"


def bounded_outcomes(team, other, team_unknown, other_unknown):
    """Outcome of one comparison under both extremes of the unknown-meter runs.

    team, other            per-task scores (Fractions); the value at an unknown
                           position is ignored
    team_unknown, other_unknown  per-task booleans: meter of that run unknown
    Returns (p and mean with unknowns set against the team,
             p and mean with unknowns set for the team).
    """
    def run(team_fill, other_fill):
        d = [(team_fill if tu else t) - (other_fill if ou else o)
             for t, o, tu, ou in zip(team, other, team_unknown, other_unknown)]
        return signflip_p_exact(d), sum(d) / len(d)
    return run(Fraction(0), Fraction(1)), run(Fraction(1), Fraction(0))


def bound_p(team, other, team_unknown, other_unknown):
    """One upper bound of a comparison's p-value over every way of filling its unknown runs.

    Returns (bound, sign). sign is +1 or -1 when the mean difference has that
    sign under both extremes, and then the bound is the larger of the two
    extreme p-values. Otherwise the sign is 0 and the bound is 1.

    Why the extremes are enough when the sign is the same at both: raising one
    task's difference while the sum stays on the same side of zero never raises
    the sign-flip p-value (tests/fable-5/test_protocol_numbers.py checks this by
    listing every sign pattern), so no filling in between has a larger p-value
    than the extreme that works against the printed direction.
    """
    (p_low, mean_low), (p_high, mean_high) = bounded_outcomes(team, other, team_unknown, other_unknown)
    if mean_low > 0 and mean_high > 0:
        return max(p_low, p_high), 1
    if mean_low < 0 and mean_high < 0:
        return max(p_low, p_high), -1
    return Fraction(1), 0


def final_outcomes(comparisons, alpha=Fraction(5, 100)):
    """Holm once, on one upper-bound p-value per comparison.

    comparisons: list of (team, other, team_unknown, other_unknown).

    A comparison rejected here is rejected, with the same sign, under every way
    of filling the unknown runs of all comparisons together, because Holm never
    rejects more when any p-value is made larger.
    """
    bounds = [bound_p(*c) for c in comparisons]
    rejected = holm([b for b, _ in bounds], alpha)
    return [outcome(sign, rej) for (_, sign), rej in zip(bounds, rejected)]


def final_outcomes_two_runs(comparisons, alpha=Fraction(5, 100)):
    """The rule of the first protocol text, kept only to show where it fails.

    Holm with every unknown run set against the team, Holm again with every
    unknown run set for the team; an outcome is printed when both agree. This
    does not cover a filling that is against the team in one comparison and for
    the team in another.
    """
    worst, best = zip(*(bounded_outcomes(*c) for c in comparisons))
    out = []
    rej_worst = holm([p for p, _ in worst], alpha)
    rej_best = holm([p for p, _ in best], alpha)
    for i in range(len(comparisons)):
        a = outcome(worst[i][1], rej_worst[i])
        b = outcome(best[i][1], rej_best[i])
        out.append(a if a == b else "no answer")
    return out


# ---------- Stage 2 noise rule ---------------------------------------------
def repeat_sd(run1, run2):
    """Sample SD (n - 1) of the paired differences run1 - run2."""
    d = [float(a) - float(b) for a, b in zip(run1, run2)]
    n = len(d)
    if n < 2:
        raise ValueError("n")
    mean = sum(d) / n
    return math.sqrt(sum((x - mean) ** 2 for x in d) / (n - 1))


def noise_stop(run1, run2, limit=0.25):
    return repeat_sd(run1, run2) > limit
