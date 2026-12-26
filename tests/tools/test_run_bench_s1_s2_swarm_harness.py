# SPDX-License-Identifier: BUSL-1.1
"""Synthetic paired comparisons and rejection cases."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.run_bench_s1_s2_swarm_harness import (
    ArmResult,
    BenchCase,
    SliceSpec,
    compare_arms,
    make_seeded_arm,
    make_synthetic_demo_cases,
    run_bench,
)


def _two_cases() -> list[BenchCase]:
    return [
        BenchCase("c1", "a" * 40, (
            SliceSpec("s0", 60.0, True, True, True, False),
            SliceSpec("s1", 30.0, True, True, False, True),
        ), 101),
        BenchCase("c2", "b" * 40, (
            SliceSpec("s0", 60.0, False, True, False, False),
            SliceSpec("s1", 30.0, True, True, False, True),
        ), 102),
    ]


def _perfect(name, case, wall=10, active=10):
    seeded = sum(sl.is_seeded for sl in case.slices)
    other = sum(sl.has_defect and not sl.is_seeded for sl in case.slices)
    return ArmResult(name, case.case_id, wall, active, 0, 0, 0, "", seeded, other)


def test_invalid_arm_penalized() -> None:
    cases = _two_cases()
    arms = {
        "S2": lambda c: _perfect("S2", c, 100.0, 100.0),
        "Flaky": lambda c: ArmResult("Flaky", c.case_id, 0.0, 0.0, 0, 0, 0, "timeout")
        if c.case_id == "c1" else _perfect("Flaky", c, 10.0, 10.0),
    }
    rep = run_bench(cases, arms, wall_cap_s=500.0, active_cap_s=500.0)
    assert rep["summary"]["Flaky"]["valid_cases"] == 1
    assert rep["summary"]["Flaky"]["invalid_cases"] == 1
    assert rep["summary"]["Flaky"]["wall_mean_s"] == 255.0
    assert rep["summary"]["Flaky"]["total_escapes"] == 2
    cmp = compare_arms(rep, "S2")
    assert "wins_all_3_penalized" not in cmp["deltas"]["Flaky"]
    assert cmp["deltas"]["Flaky"]["penalized_d_wall_s"] == 155.0
    assert cmp["deltas"]["Flaky"]["both_valid_cases"] == 1


def test_zero_valid_observations_handled_honestly() -> None:
    cases = _two_cases()
    arms = {
        "S2": lambda c: _perfect("S2", c, 80.0, 80.0),
        "AllFailed": lambda c: ArmResult("AllFailed", c.case_id, 0.0, 0.0, 0, 0, 0, "quota_exhausted"),
    }
    rep = run_bench(cases, arms, wall_cap_s=600.0, active_cap_s=600.0)
    assert rep["summary"]["AllFailed"]["valid_cases"] == 0
    assert rep["summary"]["AllFailed"]["invalid_cases"] == 2
    cmp = compare_arms(rep, "S2")
    assert cmp["deltas"]["AllFailed"]["both_valid_cases"] == 0
    assert cmp["deltas"]["AllFailed"]["comparable_both_valid"] is False
    assert cmp["deltas"]["AllFailed"]["both_valid_d_wall_s"] is None
    assert cmp["deltas"]["AllFailed"]["both_valid_d_active_s"] is None
    assert cmp["deltas"]["AllFailed"]["penalized_d_wall_s"] == 520.0


def test_empty_cases_or_arms_or_duplicate_ids_fail_closed() -> None:
    cases = _two_cases()
    ok_arm = {"S2": lambda c: _perfect("S2", c, 10.0, 10.0)}
    with pytest.raises(ValueError):
        run_bench([], ok_arm)
    with pytest.raises(ValueError):
        run_bench(cases, {})
    with pytest.raises(ValueError):
        run_bench([cases[0], cases[0]], ok_arm)
    with pytest.raises(ValueError):
        run_bench(cases, {"S2": lambda c: ArmResult("S2", c.case_id, -1.0, 0.0, 0, 0, 0)})


def test_seeded_data_tracking_and_zero_seeded_cases() -> None:
    cases = _two_cases()
    arms = {
        "S2": make_seeded_arm("S2", catch_real=0.5, catch_seeded=0.0, fa_rate=0.0, extra_s_per_slice=10.0),
        "Swarm": make_seeded_arm("Swarm", catch_real=1.0, catch_seeded=1.0, fa_rate=0.0, extra_s_per_slice=5.0),
    }
    rep = run_bench(cases, arms)
    assert rep["summary"]["Swarm"]["seeded_total"] == 2
    assert rep["summary"]["Swarm"]["seeded_caught"] == 2
    assert rep["summary"]["Swarm"]["seeded_catch_pct"] == 100.0
    assert rep["summary"]["S2"]["seeded_catch_pct"] == 0.0

    # Zero seeded slices -> seeded_catch_pct is None
    no_seed = [BenchCase("u1", "c" * 40, (SliceSpec("s0", 20.0, False, True, False, False),), 1)]
    rep0 = run_bench(no_seed, {"S2": arms["S2"]})
    assert rep0["summary"]["S2"]["seeded_total"] == 0
    assert rep0["summary"]["S2"]["seeded_catch_pct"] is None


def test_cli_deterministic_json_output() -> None:
    script = Path(__file__).resolve().parents[2] / "tools/run_bench_s1_s2_swarm_harness.py"
    p1 = subprocess.run([sys.executable, str(script), "--demo", "--cases", "6", "--seed", "77", "--json"],
                        capture_output=True, text=True, check=True)
    p2 = subprocess.run([sys.executable, str(script), "--demo", "--cases", "6", "--seed", "77", "--json"],
                        capture_output=True, text=True, check=True)
    assert p1.stdout == p2.stdout
    data = json.loads(p1.stdout)
    assert data["report"]["advisory_only"] is True
    assert data["report"]["case_count"] == 6
    assert len(data["report"]["report_sha256"]) == 64
    report = data["report"]
    assert report["synthetic_only"] is True
    demo = report["assumptions"]
    brief = subprocess.check_output([sys.executable, str(script), "--demo"], text=True)
    assert demo["warning"] in brief and demo["schedule"] in brief
    assert json.dumps(demo["all_arms"], sort_keys=True) in brief
    for s1, s2, swarm in zip(*[report["rows_by_arm"][n] for n in ("S1", "S2", "Swarm")]):
        assert s1["wall_s"] == s1["active_s"] > s2["wall_s"]
        assert {**s1, "arm": "S2", "wall_s": s2["wall_s"]} == s2 == {**swarm, "arm": "S2"}


@pytest.mark.parametrize("fields", [
    {"wall_s": float("nan")}, {"active_s": float("inf")}, {"active_s": True},
    {"escapes": 1.3}, {"proof_verified": True}, {"seeded_caught": 3},
    {"invalid_reason": False}, {"arm": "wrong"}, {"case_id": "wrong"},
])
def test_bad_row_rejected(fields):
    def runner(case):
        return _perfect("A", case, 1, 1)._replace(**fields)
    with pytest.raises(ValueError):
        run_bench(_two_cases(), {"A": runner})


def test_invalid_case_or_cap():
    case = _two_cases()[0]
    arms = {"A": lambda c: _perfect("A", c, 1, 1)}
    for bad in (case._replace(case_id=""), case._replace(slices=()),
                case._replace(slices=case.slices * 2),
                case._replace(slices=(case.slices[0]._replace(work_s=-1),)),
                case._replace(slices=(case.slices[0]._replace(has_defect=1),))):
        with pytest.raises(ValueError):
            run_bench([bad], arms)
    with pytest.raises(ValueError):
        run_bench([case], arms, wall_cap_s=float("nan"))


def test_nearest_rank_p95_and_no_win_against_empty_baseline():
    cases = make_synthetic_demo_cases(20, seed=1)
    report = run_bench(cases, {
        "A": lambda c: _perfect("A", c, c.seed, 1),
        "S2": lambda c: ArmResult("S2", c.case_id, 0, 0, 0, 0, 0, "timeout"),
    })
    assert report["summary"]["A"]["wall_p95_s"] == 19
    assert "wins_all_3_penalized" not in compare_arms(report)["deltas"]["A"]


def test_demo_nonpositive_count_is_a_usage_error():
    script = Path(__file__).resolve().parents[2] / "tools/run_bench_s1_s2_swarm_harness.py"
    bad = subprocess.run([sys.executable, str(script), "--demo", "--cases", "0"],
                         capture_output=True, text=True)
    assert bad.returncode == 2 and not bad.stdout and "Traceback" not in bad.stderr


@pytest.mark.parametrize("wall,active", [(11, 10), (10, 11)])
def test_over_budget_is_invalid_even_without_runner_reason(wall, active):
    report = run_bench(_two_cases(), {
        "A": lambda c: _perfect("A", c, wall, active),
        "S2": lambda c: _perfect("S2", c),
    }, wall_cap_s=10, active_cap_s=10)
    assert report["input_source"] == "caller_provided" and not report["synthetic_only"]
    assert report["summary"]["A"]["invalid_cases"] == report["summary"]["S2"]["valid_cases"] == 2
    assert report["summary"]["A"]["total_escapes"] == 3
    assert compare_arms(report)["deltas"]["A"]["both_valid_cases"] == 0


@pytest.mark.parametrize("escapes,seeded,other", [(0, 0, 0), (0, 1, 0), (3, 0, 0), (1, 1, 1), (0, 0, 2)])
def test_refuse_silent_or_impossible_counts(escapes, seeded, other):
    with pytest.raises(ValueError):
        run_bench(_two_cases(), {
            "A": lambda c: ArmResult("A", c.case_id, 10, 10, escapes, 0, 0, "", seeded, other)
        })


def test_penalty_and_paired_deltas_can_disagree():
    report = run_bench(_two_cases(), {
        "A": lambda c: _perfect("A", c, 100, 100),
        "S2": lambda c: _perfect("S2", c, 50, 50) if c.case_id == "c1" else
        ArmResult("S2", c.case_id, 0, 0, 0, 0, 0, "timeout"),
    })
    delta = compare_arms(report)["deltas"]["A"]
    assert delta["penalized_d_wall_s"] < 0 < delta["both_valid_d_wall_s"]
    assert not any("win" in key for key in delta)


@pytest.mark.parametrize("seeded", [True, False])
def test_proof_cannot_borrow_testability_from_an_escaped_group(seeded):
    case = BenchCase("split", "a" * 40, (
        SliceSpec("caught", 1, True, False, False, seeded),
        SliceSpec("missed", 1, True, True, False, not seeded),
        SliceSpec("clean", 1, False, True, False),
    ), 42)
    row = ArmResult("A", case.case_id, 1, 1, 1, 0, 1, "", int(seeded), int(not seeded))
    with pytest.raises(ValueError, match="impossible defect counts"):
        run_bench([case], {"A": lambda c: row})
    valid = row._replace(seeded_caught=int(not seeded), unseeded_caught=int(seeded))
    report = run_bench([case], {"A": lambda c: valid})
    assert report["summary"]["A"]["total_proof_verified"] == 1


def test_false_alarms_bounded_by_clean_slices() -> None:
    no_clean = [BenchCase("c0", "a" * 40, (SliceSpec("s0", 10.0, True, True, True, False),), 1)]
    with pytest.raises(ValueError, match="impossible defect counts"):
        run_bench(no_clean, {"A": lambda c: ArmResult("A", c.case_id, 10.0, 10.0, 0, 50, 1, "", 0, 1)})
    one_clean = [BenchCase("c1", "a" * 40, (SliceSpec("s0", 10.0, False, True, False, False),), 2)]
    with pytest.raises(ValueError, match="impossible defect counts"):
        run_bench(one_clean, {"A": lambda c: ArmResult("A", c.case_id, 10.0, 10.0, 0, 2, 0, "", 0, 0)})
    rep = run_bench(one_clean, {"A": lambda c: ArmResult("A", c.case_id, 10.0, 10.0, 0, 1, 0, "", 0, 0)})
    assert rep["summary"]["A"]["total_false_alarms"] == 1


def test_invalid_or_timeout_row_clears_false_alarms() -> None:
    clean_9 = tuple(SliceSpec(f"s{i}", 1.0, False, True, False, False) for i in range(9))
    cases = [BenchCase("c1", "a" * 40, clean_9, 1)]
    rep_timeout = run_bench(
        cases,
        {"A": lambda c: ArmResult("A", c.case_id, 0.0, 0.0, 0, 9, 0, "timeout")},
        wall_cap_s=100.0,
        active_cap_s=100.0,
    )
    assert rep_timeout["summary"]["A"]["total_false_alarms"] == 0
    assert rep_timeout["rows_by_arm"]["A"][0]["false_alarms"] == 0

    rep_cap = run_bench(
        cases,
        {"A": lambda c: ArmResult("A", c.case_id, 200.0, 10.0, 0, 9, 0, "")},
        wall_cap_s=100.0,
        active_cap_s=100.0,
    )
    assert rep_cap["summary"]["A"]["total_false_alarms"] == 0
    assert rep_cap["rows_by_arm"]["A"][0]["invalid_reason"] == "budget_exceeded"


@pytest.mark.parametrize("kwargs", [
    {"catch_real": -0.1, "catch_seeded": 0.5, "fa_rate": 0.1, "extra_s_per_slice": 1.0},
    {"catch_real": 1.1, "catch_seeded": 0.5, "fa_rate": 0.1, "extra_s_per_slice": 1.0},
    {"catch_real": 0.5, "catch_seeded": float("nan"), "fa_rate": 0.1, "extra_s_per_slice": 1.0},
    {"catch_real": 0.5, "catch_seeded": 0.5, "fa_rate": float("inf"), "extra_s_per_slice": 1.0},
    {"catch_real": True, "catch_seeded": 0.5, "fa_rate": 0.1, "extra_s_per_slice": 1.0},
    {"catch_real": 0.5, "catch_seeded": 0.5, "fa_rate": 0.1, "extra_s_per_slice": -1.0},
    {"catch_real": 0.5, "catch_seeded": 0.5, "fa_rate": 0.1, "extra_s_per_slice": 1.0, "false_alarm_s": -1.0},
])
def test_make_seeded_arm_rejects_invalid_probabilities_and_timings(kwargs) -> None:
    with pytest.raises(ValueError):
        make_seeded_arm("A", **kwargs)


def test_is_critical_changes_report_digest() -> None:
    c_true = [BenchCase("c1", "a" * 40, (SliceSpec("s0", 10.0, True, True, True, False),), 1)]
    c_false = [BenchCase("c1", "a" * 40, (SliceSpec("s0", 10.0, True, True, False, False),), 1)]
    runner = {"A": lambda c: ArmResult("A", c.case_id, 10.0, 10.0, 0, 0, 1, "", 0, 1)}
    r_true = run_bench(c_true, runner)
    r_false = run_bench(c_false, runner)
    assert r_true["cases_sha256"] != r_false["cases_sha256"]
    assert r_true["report_sha256"] != r_false["report_sha256"]
