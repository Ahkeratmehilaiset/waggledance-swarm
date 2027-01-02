"""Synthetic only. What one or two unknown-meter runs cost in power, and what blind
pooling can score when several slots witness the same fault. Invented numbers,
fixed seed, no provider, no account, no real log.

Run:  python -I -B tests/fable-5/unknown_run_cost.py
"""
import itertools
import math
import os
import random
import sys
from fractions import Fraction as F

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import w1_reference as ref  # noqa: E402

N, ALPHA_STEP, SIMS, GRID = 48, F(5, 100) / 4, 4000, 60


def draw(rng, gain, spread):
    out = []
    for _ in range(N):
        x = max(-1.0, min(1.0, rng.gauss(gain, spread)))
        out.append(F(round(x * GRID), GRID))
    return out


def power(gain, spread, unknown, fill, seed=20261227):
    """Share of simulated studies in which the team win is printed.

    unknown runs: that many of the 48 pairs have an unknown meter. The win is
    printed only if the test rejects at 0.05 / 4 with a positive mean both when
    those pairs are set to `fill` (against the team) and when set to +1.
    """
    rng = random.Random(seed)
    wins = 0
    for _ in range(SIMS):
        d = draw(rng, gain, spread)
        ok = True
        for value in ((F(fill), F(1)) if unknown else (None,)):
            dd = list(d)
            for i in range(unknown):
                dd[i] = value
            if not (sum(dd) > 0 and ref.signflip_p_exact(dd) <= ALPHA_STEP):
                ok = False
                break
        wins += ok
    return wins / SIMS


def pool_scores_same_fault():
    """k of 4 slots witness the single planted fault, each with its own input."""
    return {k: F(2, k + 1) for k in range(1, 5)}


def pool_mean_one_fault(p):
    s = pool_scores_same_fault()
    return sum(math.comb(4, k) * p ** k * (1 - p) ** (4 - k) * float(s[k]) for k in range(1, 5))


def _kept_hits_mean(witnesses, keep=6):
    """Mean number of faults still witnessed when `keep` of the pooled traces are kept at random."""
    total = sum(witnesses)
    if total <= keep:
        return float(sum(1 for k in witnesses if k)), total
    ways = math.comb(total, keep)
    mean = 0.0
    for picks in itertools.product(*[range(0, k + 1) for k in witnesses]):
        if sum(picks) != keep:
            continue
        weight = 1
        for k, c in zip(witnesses, picks):
            weight *= math.comb(k, c)
        mean += weight / ways * sum(1 for c in picks if c)
    return mean, keep


def pool_mean_task_mix(p, slots=4):
    """Expected M1 of a blind pool on the study's task mix, under kind assumptions.

    One task in four is clean; a faulty task has 1, 2 or 3 faults with equal
    chance. Each slot finds each fault independently with probability p, hands
    in its own witness for it, and never raises a false alarm. More than 6
    pooled traces: 6 are kept, taken as a random 6 (the order among traces
    with equal support is by their bytes, which has nothing to do with the
    fault). No trace at all: the pool says CLEAN.
    """
    faulty = 0.0
    for planted in (1, 2, 3):
        part = 0.0
        for witnesses in itertools.product(range(slots + 1), repeat=planted):
            chance = 1.0
            for k in witnesses:
                chance *= math.comb(slots, k) * p ** k * (1 - p) ** (slots - k)
            if sum(witnesses) == 0:
                continue
            hits, kept = _kept_hits_mean(witnesses)
            part += chance * 2 * hits / (kept + planted)
        faulty += part / 3
    return 0.25 * 1.0 + 0.75 * faulty


def solo_mean_task_mix(p):
    """Expected M1 of one such agent alone on the same mix: one witness per fault found."""
    faulty = 0.0
    for planted in (1, 2, 3):
        part = 0.0
        for found in range(1, planted + 1):
            part += math.comb(planted, found) * p ** found * (1 - p) ** (planted - found) * 2 * found / (found + planted)
        faulty += part / 3
    return 0.25 * 1.0 + 0.75 * faulty


def pool_ceiling_task_mix():
    return max((pool_mean_task_mix(i / 200), i / 200) for i in range(0, 201))


SESSIONS = {"A1": 1, "A2": 4, "A3": 4, "A4": 8}


def pair_known_probability(pair, q):
    """Chance that both arms of a pair have a known meter in one block.

    One session in q has an unknown meter, independently. An unknown session
    ends dispatch in its block: that arm and every arm after it are unknown.
    The arm order is random. A1 is counted as one session (no restart).
    """
    total = 0.0
    orders = list(itertools.permutations(SESSIONS))
    for order in orders:
        last = max(order.index(pair[0]), order.index(pair[1]))
        sessions = sum(SESSIONS[arm] for arm in order[:last + 1])
        total += (1 - q) ** sessions
    return total / len(orders)


def mixed_power(by_unknown, q, pair):
    """Power when the number of unknown pairs of 48 is binomial; beyond the table it counts as 0."""
    u = 1 - pair_known_probability(pair, q)
    return sum(math.comb(N, k) * u ** k * (1 - u) ** (N - k) * by_unknown[k] for k in range(len(by_unknown))), N * u


if __name__ == "__main__":
    print("setup: N=%d pairs, differences normal(gain, spread) on a 1/%d grid, exact two-sided sign-flip test at 0.05/4, %d simulated studies, seed 20261227"
          % (N, GRID, SIMS))
    tables = {}
    for gain, spread in ((0.10, 0.20), (0.15, 0.30)):
        for fill in (F(-6, 10), F(-1)):
            row = [power(gain, spread, u, fill) for u in range(0, 6)]
            tables[(gain, float(fill))] = row
            print("gain %.2f spread %.2f worst_fill %5.2f : power with 0..5 unknown runs = %s"
                  % (gain, spread, float(fill), " ".join("%.2f" % x for x in row)))
    print("sessions per arm: %s; an unknown session ends its block, later arms of the block are unknown" % SESSIONS)
    for q in (0.0005, 0.001, 0.002, 0.005, 0.01, 0.02):
        parts = []
        for pair in (("A3", "A1"), ("A3", "A2")):
            for fill in (-0.6, -1.0):
                pw, expected = mixed_power(tables[(0.10, fill)], q, pair)
                parts.append("%s-%s fill %.1f: %.2f" % (pair[0], pair[1], fill, pw))
            parts.append("expected unknown pairs %.2f" % expected)
        print("one session in %d unknown -> power at gain 0.10 spread 0.20: %s" % (round(1 / q), "; ".join(parts)))
    print("one planted fault, k of 4 slots witness it with own inputs: " +
          " ".join("k=%d:%.2f" % (k, float(v)) for k, v in pool_scores_same_fault().items()))
    best = max(((pool_mean_one_fault(i / 1000), i / 1000) for i in range(0, 1001)))
    print("pool mean over slot success p is at most %.3f, reached at p=%.3f; at p=1 it is %.2f" % (best[0], best[1], pool_mean_one_fault(1.0)))
    cross = next(i / 1000 for i in range(1, 1001) if pool_mean_one_fault(i / 1000) < i / 1000)
    print("pool mean falls below a solo run of the same p from p=%.3f upward" % cross)
    top, at = pool_ceiling_task_mix()
    print("task mix (1 in 4 clean; 1, 2 or 3 faults): pool of four equal slots, own witnesses, no false alarm: mean M1 at most %.2f, reached at p=%.3f; one such agent alone at that p: %.2f; at p=1: pool %.2f, alone %.2f"
          % (top, at, solo_mean_task_mix(at), pool_mean_task_mix(1.0), solo_mean_task_mix(1.0)))
    print("a pool gain of 0.10 over the solo is out of reach under these assumptions once the solo mean is above %.2f" % (top - 0.10))
    for planted in (1, 2, 3):
        kept = min(6, 4 * planted)
        lo, hi = math.ceil(kept / 4), min(planted, kept)
        print("four perfect slots, %d fault(s), own inputs: %d traces, %d kept, hits %d..%d, M1 %.2f..%.2f, solo 1.00"
              % (planted, 4 * planted, kept, lo, hi, float(F(2 * lo, kept + planted)), float(F(2 * hi, kept + planted))))
