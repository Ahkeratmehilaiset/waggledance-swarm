# SPDX-License-Identifier: BUSL-1.1
"""Compare synthetic S1, S2 and Swarm results on the same fixtures.

Run with --demo --cases 10 --seed 42 --json. Demo catch probabilities and
time costs are assumptions chosen to exercise the report. No agents run.
Invalid rows incur both time penalties and count all defects as missed.
A clean case has no defects to miss. Its invalid status remains visible.
The separate both-valid deltas exclude those rows.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import statistics
from typing import Callable, Mapping, NamedTuple, Sequence


class SliceSpec(NamedTuple):
    slice_id: str
    work_s: float
    has_defect: bool
    testable: bool
    is_critical: bool
    is_seeded: bool = False


class BenchCase(NamedTuple):
    case_id: str
    head_sha: str
    slices: tuple[SliceSpec, ...]
    seed: int


class ArmResult(NamedTuple):
    arm: str
    case_id: str
    wall_s: float
    active_s: float
    escapes: int
    false_alarms: int
    proof_verified: int
    invalid_reason: str = ""
    seeded_caught: int = 0
    unseeded_caught: int = 0


ArmRunner = Callable[[BenchCase], ArmResult]


def _duration(value: float) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _prob(value: float) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and 0.0 <= value <= 1.0


def _validate_cases(cases: Sequence[BenchCase]) -> None:
    seen = set()
    for case in cases:
        if not isinstance(case.case_id, str) or not case.case_id.strip() or case.case_id in seen:
            raise ValueError("empty or duplicate case ID")
        seen.add(case.case_id)
        if not case.slices or len({s.slice_id for s in case.slices}) != len(case.slices):
            raise ValueError("missing or duplicate slices")
        for sl in case.slices:
            flags = (sl.has_defect, sl.testable, sl.is_critical, sl.is_seeded)
            if not _duration(sl.work_s) or any(type(f) is not bool for f in flags):
                raise ValueError("invalid slice")
            if sl.is_seeded and not sl.has_defect:
                raise ValueError("seeded slice must have a defect")


def _validate_result(res: ArmResult, arm: str, case: BenchCase) -> None:
    if res.arm != arm or res.case_id != case.case_id:
        raise ValueError("unexpected arm or case")
    if not _duration(res.wall_s) or not _duration(res.active_s):
        raise ValueError("invalid timing")
    counts = (res.escapes, res.false_alarms, res.proof_verified, res.seeded_caught, res.unseeded_caught)
    if any(type(n) is not int or n < 0 for n in counts):
        raise ValueError("invalid count")
    defects = sum(sl.has_defect for sl in case.slices)
    clean = len(case.slices) - defects
    seeded = sum(sl.is_seeded for sl in case.slices)
    caught = res.seeded_caught + res.unseeded_caught
    # A proof needs a testable catch in its own group. Aggregate counts
    # only establish an upper bound, not which individual slices were caught.
    testable_seeded = sum(sl.is_seeded and sl.testable for sl in case.slices)
    testable_other = sum(sl.has_defect and not sl.is_seeded and sl.testable for sl in case.slices)
    max_proofs = min(res.seeded_caught, testable_seeded) + min(res.unseeded_caught, testable_other)
    if (res.seeded_caught > seeded or res.unseeded_caught > defects - seeded
            or res.escapes + caught > defects or res.proof_verified > max_proofs
            or res.false_alarms > clean):
        raise ValueError("impossible defect counts")
    if not isinstance(res.invalid_reason, str):
        raise ValueError("invalid reason must be text")


def _p95(vals: Sequence[float]) -> float:
    """Nearest-rank 95th percentile."""
    return sorted(vals)[math.ceil(0.95 * len(vals)) - 1]


def _penalize(res: ArmResult, case: BenchCase, wall_cap_s: float, active_cap_s: float) -> ArmResult:
    reason = res.invalid_reason
    if not reason and (res.wall_s > wall_cap_s or res.active_s > active_cap_s):
        reason = "budget_exceeded"
    defects = sum(sl.has_defect for sl in case.slices)
    if not reason:
        if res.escapes + res.seeded_caught + res.unseeded_caught != defects:
            raise ValueError("unaccounted defects")
        return res
    return ArmResult(
        arm=res.arm,
        case_id=res.case_id,
        wall_s=max(res.wall_s, wall_cap_s),
        active_s=max(res.active_s, active_cap_s),
        escapes=defects,
        false_alarms=0,
        proof_verified=0,
        invalid_reason=reason,
        seeded_caught=0,
    )


def run_bench(
    cases: Sequence[BenchCase],
    arms: Mapping[str, ArmRunner],
    *,
    wall_cap_s: float = 3600.0,
    active_cap_s: float = 3600.0,
) -> dict:
    """Compare caller-supplied cases and runners without certifying their source."""
    return _run_bench(cases, arms, wall_cap_s, active_cap_s, demo=None)


def _run_bench(cases, arms, wall_cap_s, active_cap_s, *, demo):
    if not cases:
        raise ValueError("cases must be non-empty")
    if not arms:
        raise ValueError("arms must be non-empty")
    if any(not _duration(t) or t == 0 for t in (wall_cap_s, active_cap_s)):
        raise ValueError("caps must be positive")
    _validate_cases(cases)
    if not all(isinstance(arm, str) and arm.strip() for arm in arms):
        raise ValueError("missing arm name")

    total_seeded = sum(1 for c in cases for sl in c.slices if sl.is_seeded)
    summary: dict[str, dict] = {}
    penalized_rows: dict[str, list[dict]] = {}

    for arm_name in sorted(arms):
        runner = arms[arm_name]
        pen_res: list[ArmResult] = []
        for case in cases:
            r = runner(case)
            _validate_result(r, arm_name, case)
            pen_res.append(_penalize(r, case, wall_cap_s, active_cap_s))

        penalized_rows[arm_name] = [r._asdict() for r in pen_res]
        n = len(pen_res)
        inv = sum(1 for r in pen_res if r.invalid_reason)
        valid_count = n - inv
        seeded_hits = sum(r.seeded_caught for r in pen_res)
        summary[arm_name] = {
            "total_cases": n,
            "valid_cases": valid_count,
            "invalid_cases": inv,
            "wall_mean_s": round(statistics.mean(r.wall_s for r in pen_res), 3),
            "wall_p95_s": round(_p95([r.wall_s for r in pen_res]), 3),
            "active_mean_s": round(statistics.mean(r.active_s for r in pen_res), 3),
            "escape_case_pct": round(100.0 * sum(1 for r in pen_res if r.escapes > 0) / n, 2),
            "total_escapes": sum(r.escapes for r in pen_res),
            "total_false_alarms": sum(r.false_alarms for r in pen_res),
            "total_proof_verified": sum(r.proof_verified for r in pen_res),
            "seeded_total": total_seeded,
            "seeded_caught": seeded_hits,
            "seeded_catch_pct": round(100.0 * seeded_hits / total_seeded, 2) if total_seeded else None,
        }

    cases_raw = json.dumps(
        [
            {
                "case_id": c.case_id,
                "head_sha": c.head_sha,
                "seed": c.seed,
                "slices": [sl._asdict() for sl in c.slices],
            }
            for c in cases
        ],
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    cases_sha256 = hashlib.sha256(cases_raw).hexdigest()

    report = {
        "schema": "wd.bench-s1-s2-swarm.v4",
        "advisory_only": True,
        "synthetic_only": demo is not None,
        "input_source": "synthetic_demo" if demo is not None else "caller_provided",
        "assumptions": demo,
        "case_count": len(cases),
        "cases_sha256": cases_sha256,
        "wall_cap_s": wall_cap_s,
        "active_cap_s": active_cap_s,
        "summary": summary,
        "rows_by_arm": penalized_rows,
    }
    raw = json.dumps(report, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    report["report_sha256"] = hashlib.sha256(raw).hexdigest()
    return report


def compare_arms(report: dict, baseline: str = "S2") -> dict:
    rows_by_arm = report["rows_by_arm"]
    if baseline not in rows_by_arm:
        raise KeyError(f"baseline {baseline!r} not in report")
    base_rows = rows_by_arm[baseline]
    deltas: dict[str, dict] = {}

    for arm, arm_rows in sorted(rows_by_arm.items()):
        if arm == baseline:
            continue
        if len(arm_rows) != len(base_rows):
            raise ValueError("unequal case counts")
        d_walls, d_acts, d_escs = [], [], []
        both_valid_dw, both_valid_da, both_valid_de = [], [], []
        for a, b in zip(arm_rows, base_rows):
            if a["case_id"] != b["case_id"]:
                raise ValueError("case_id pairing mismatch")
            dw = a["wall_s"] - b["wall_s"]
            da = a["active_s"] - b["active_s"]
            de = (1.0 if a["escapes"] > 0 else 0.0) - (1.0 if b["escapes"] > 0 else 0.0)
            d_walls.append(dw)
            d_acts.append(da)
            d_escs.append(de)
            if not a["invalid_reason"] and not b["invalid_reason"]:
                both_valid_dw.append(dw)
                both_valid_da.append(da)
                both_valid_de.append(de)

        mdw = round(statistics.mean(d_walls), 3)
        mda = round(statistics.mean(d_acts), 3)
        mde = round(100.0 * statistics.mean(d_escs), 2)
        bv = len(both_valid_dw)
        deltas[arm] = {
            "paired_cases": len(d_walls),
            "both_valid_cases": bv,
            "comparable_both_valid": bv > 0,
            "penalized_d_wall_s": mdw,
            "penalized_d_active_s": mda,
            "penalized_d_escape_pct": mde,
            "both_valid_d_wall_s": round(statistics.mean(both_valid_dw), 3) if bv else None,
            "both_valid_d_active_s": round(statistics.mean(both_valid_da), 3) if bv else None,
            "both_valid_d_escape_pct": round(100.0 * statistics.mean(both_valid_de), 2) if bv else None,
        }
    return {"baseline": baseline, "deltas": deltas}


def make_seeded_arm(
    arm_name: str,
    *,
    catch_real: float,
    catch_seeded: float,
    fa_rate: float,
    extra_s_per_slice: float,
    false_alarm_s: float = 30.0,
) -> ArmRunner:
    """Synthetic deterministic arm runner for offline dry-run testing (never a live model)."""
    if not isinstance(arm_name, str) or not arm_name.strip():
        raise ValueError("missing arm name")
    if any(not _prob(p) for p in (catch_real, catch_seeded, fa_rate)):
        raise ValueError("probabilities must be in [0, 1]")
    if not _duration(extra_s_per_slice) or not _duration(false_alarm_s):
        raise ValueError("invalid timing")

    def _run(case: BenchCase) -> ArmResult:
        rng = random.Random(case.seed)
        wall = 0.0
        active = 0.0
        escapes = 0
        fas = 0
        verified = 0
        seeded_hits = 0
        unseeded_hits = 0
        for sl in case.slices:
            cost = sl.work_s + extra_s_per_slice
            if sl.has_defect:
                p = catch_seeded if sl.is_seeded else catch_real
                if rng.random() < p:
                    if sl.testable:
                        verified += 1
                    if sl.is_seeded:
                        seeded_hits += 1
                    else:
                        unseeded_hits += 1
                else:
                    escapes += 1
            elif rng.random() < fa_rate:
                fas += 1
                cost += false_alarm_s
            active += cost
            wall = active if arm_name == 'S1' else max(wall, cost)
        return ArmResult(arm_name, case.case_id, wall, active, escapes, fas, verified, "", seeded_hits, unseeded_hits)
    return _run


def make_synthetic_demo_cases(count: int = 10, seed: int = 20261223) -> list[BenchCase]:
    rng = random.Random(seed)
    cases: list[BenchCase] = []
    for i in range(count):
        slices = (
            SliceSpec("s0", round(rng.uniform(40.0, 90.0), 1), rng.random() < 0.35, True, True, False),
            SliceSpec("s1", round(rng.uniform(20.0, 50.0), 1), True, True, False, True),
        )
        cases.append(BenchCase(f"demo_{i:03d}", f"{i:040x}", slices, seed + i))
    return cases


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Advisory stdlib S1/S2/Swarm dry-run bench (offline, synthetic only).")
    parser.add_argument("--demo", action="store_true", help="Run deterministic synthetic S1/S2/Swarm dry-run.")
    parser.add_argument("--cases", type=int, default=10, help="Number of synthetic demo cases (default: 10).")
    parser.add_argument("--seed", type=int, default=20261223, help="Deterministic RNG seed.")
    parser.add_argument("--json", action="store_true", help="Emit deterministic JSON report.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.demo:
        parser.print_help()
        return 0

    if args.cases < 1:
        parser.error("--cases must be positive")
    cases = make_synthetic_demo_cases(count=args.cases, seed=args.seed)
    shared = dict(catch_real=0.60, catch_seeded=0.65, fa_rate=0.05, extra_s_per_slice=10.0, false_alarm_s=30.0)
    arms = {name: make_seeded_arm(name, **shared) for name in ("S1", "S2", "Swarm")}
    demo = {
        "warning": "Assumed inputs only. No measured evidence.",
        "seed": args.seed,
        "all_arms": shared,
        "schedule": "S1 sequential, S2 and Swarm parallel, paired random draws",
    }
    rep = _run_bench(cases, arms, 3600.0, 3600.0, demo=demo)
    cmp_s2 = compare_arms(rep, baseline="S2")
    payload = {"report": rep, "vs_S2": cmp_s2}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(demo["warning"], demo["schedule"])
        print("All arms", json.dumps(shared, sort_keys=True))
        print(f"DRY-RUN ({args.cases} synthetic cases, seed={args.seed}) sha256={rep['report_sha256'][:16]}")
        for arm, m in rep["summary"].items():
            print(f"  {arm:6s} wall={m['wall_mean_s']}s act={m['active_mean_s']}s "
                  f"esc={m['escape_case_pct']}% seeded={m['seeded_catch_pct']}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
