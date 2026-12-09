# SPDX-License-Identifier: BUSL-1.1
"""Tests for tools/ci_shard_plan.py (WP-2.1 deterministic offline LPT shard planner)."""
from __future__ import annotations

import json
from pathlib import Path
import random
import subprocess
import sys
from typing import Any

import pytest

from tools import ci_shard_plan as planner

REPO_ROOT = Path(__file__).resolve().parents[2]

SAMPLE_PR_HEAD = "dbed3fb65f2d709a518dc72e72a1f6cde373d446"
SAMPLE_MERGE_SHA = "724c7f05773fc63d65e0c52f4815cc849a047b98"
SAMPLE_MAIN_SHA = "a7c907838fb34b8833c742808a850bd5d152b596"


def _pr_provenance() -> dict[str, Any]:
    return {
        "measurement_scope": "pr_test_merge",
        "source_commit": SAMPLE_PR_HEAD,
        "checked_out_sha": SAMPLE_MERGE_SHA,
        "run_ids": {"ci": 48342972528, "tests": 48342972438},
        "pr_number": 2292,
        "label": "PR_2292_TEST_MERGE_MEASUREMENT_NOT_MAIN",
    }


def _main_provenance() -> dict[str, Any]:
    return {
        "measurement_scope": "main_commit",
        "source_commit": SAMPLE_MAIN_SHA,
        "checked_out_sha": SAMPLE_MAIN_SHA,
        "ci_run_id": 50000000001,
        "tests_run_id": 50000000002,
    }


def _make_durations_input(
    files_by_py: dict[str, dict[str, float]],
    *,
    scope: str = "tests",
) -> dict[str, Any]:
    by_py: dict[str, Any] = {}
    for py, fmap in files_by_py.items():
        by_py[py] = {
            "python_minor": py,
            "scope": scope,
            "weights_complete": True,
            "coverage_status": "usable_weights",
            "incomplete_reasons": [],
            "incomplete_execution_files_count": 0,
            "partial_missing_duration_files_count": 0,
            "missing_duration_files_count": 0,
            "unexecuted_files_count": 0,
            "missing_duration_reports": 0,
            "invalid_duration_reports": 0,
            "truncated_or_malformed_report_lines": 0,
            "total_measured_duration_s": round(sum(fmap.values()), 6),
            "files": {
                path: {
                    "duration_status": "measured",
                    "duration_s": dur,
                    "missing_duration_rows": 0,
                    "invalid_duration_rows": 0,
                    "incomplete_phase_executions": 0,
                    "missing_executions": 0,
                }
                for path, dur in fmap.items()
            },
        }
    return {
        "schema": planner.DURATIONS_SCHEMA,
        "python_versions": sorted(by_py.keys()),
        "all_versions_usable_weights": True,
        "by_python_version": by_py,
    }


def _make_compact_weights_input(
    files_by_py: dict[str, dict[str, float]],
    mind_by_py: dict[str, float],
    *,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    by_py = {
        py: {
            "python_minor": py,
            "scope": "tests",
            "weights_complete": True,
            "coverage_status": "usable_weights",
            "incomplete_reasons": [],
            "mind_fixed_load_s": mind_by_py[py],
            "files": dict(fmap),
        }
        for py, fmap in files_by_py.items()
    }
    doc: dict[str, Any] = {
        "schema": planner.WEIGHTS_SCHEMA,
        "by_python_version": by_py,
    }
    if provenance is not None:
        doc["provenance"] = provenance
    return doc


def test_lpt_balances_shards_with_fixed_mind_on_shard_0_and_preserves_every_file() -> None:
    files_map = {
        "tests/a/test_heavy.py": 100.0,
        "tests/a/test_med_1.py": 60.0,
        "tests/a/test_med_2.py": 55.0,
        "tests/a/test_med_3.py": 50.0,
        "tests/b/test_small_1.py": 30.0,
        "tests/b/test_small_2.py": 25.0,
        "tests/b/test_small_3.py": 20.0,
        "tests/b/test_small_4.py": 15.0,
        "tests/b/test_tiny_1.py": 10.0,
        "tests/b/test_tiny_2.py": 10.0,
    }
    weights = _make_durations_input({"3.12": files_map})
    mind = _make_durations_input({"3.12": {"tests/mind/test_mind.py": 25.0}}, scope="mind")

    plan = planner.plan_shards(
        current_files=list(files_map.keys()),
        weights_data=weights,
        mind_weights_data=mind,
        python_version="3.12",
        shard_count=4,
        provenance=_pr_provenance(),
    )

    assert plan["schema"] == planner.PLAN_SCHEMA
    assert plan["python_version"] == "3.12"
    assert plan["provenance"]["is_pr_only_validation"] is True
    assert plan["summary"]["current_files_count"] == len(files_map)
    assert plan["summary"]["direct_measured_files_count"] == len(files_map)
    assert plan["summary"]["estimated_files_count"] == 0
    assert plan["estimated_weights"] == []

    # Mind fixed load lives strictly on shard 0 and shifts tests work off shard 0:
    # Deterministic LPT on [100,60,55,50,30,25,20,15,10,10] + [25,0,0,0] produces
    # shard totals [105.0, 100.0, 100.0, 95.0] (vs 125.0 if Mind on shard 0 were ignored).
    shards = plan["shards"]
    assert shards[0]["mind_fixed_load_s"] == 25.0
    assert all(shards[i]["mind_fixed_load_s"] == 0.0 for i in (1, 2, 3))
    assert [s["total_work_s"] for s in shards] == [105.0, 100.0, 100.0, 95.0]
    assert shards[0]["tests_work_s"] == 80.0
    assert shards[0]["tests_work_s"] < max(shards[i]["tests_work_s"] for i in (1, 2, 3))
    assert plan["summary"]["imbalance_spread_s"] == 10.0

    # Complete exact file preservation
    ok, probs = planner.validate_shard_assignment(
        current_files=list(files_map.keys()),
        shards=[s["files"] for s in shards],
        shard_count=4,
    )
    assert ok is True
    assert probs == []


def test_deterministic_ties_and_input_order_invariance() -> None:
    tie_files = [f"tests/tie/test_{c}.py" for c in ("d", "b", "a", "c", "f", "e")]
    tie_weights = {f: 10.0 for f in tie_files}
    compact = _make_compact_weights_input({"3.11": tie_weights}, {"3.11": 0.0}, provenance=_main_provenance())

    plan_a = planner.plan_shards(
        current_files=tie_files,
        weights_data=compact,
        python_version="3.11",
        shard_count=4,
    )
    plan_b = planner.plan_shards(
        current_files=list(reversed(tie_files)),
        weights_data=_make_compact_weights_input(
            {"3.11": {k: tie_weights[k] for k in reversed(tie_files)}},
            {"3.11": 0.0},
            provenance=_main_provenance(),
        ),
        python_version="3.11",
        shard_count=4,
    )

    assert [s["files"] for s in plan_a["shards"]] == [
        ["tests/tie/test_a.py", "tests/tie/test_e.py"],
        ["tests/tie/test_b.py", "tests/tie/test_f.py"],
        ["tests/tie/test_c.py"],
        ["tests/tie/test_d.py"],
    ]
    assert plan_a["summary"]["assignment_sha256"] == plan_b["summary"]["assignment_sha256"]

    # Randomized input permutations on varied weights stay byte-identical
    rng = random.Random(20261209)
    varied = {f"tests/mod/test_{i:03d}.py": round((i % 7) * 3.14159 + 0.25, 6) for i in range(40)}
    w_base = _make_compact_weights_input({"3.13": varied}, {"3.13": 12.5}, provenance=_main_provenance())
    ref = planner.plan_shards(current_files=list(varied.keys()), weights_data=w_base, python_version="3.13")
    for _ in range(5):
        perm = list(varied.keys())
        rng.shuffle(perm)
        w_perm = _make_compact_weights_input(
            {"3.13": {k: varied[k] for k in perm}},
            {"3.13": 12.5},
            provenance=_main_provenance(),
        )
        got = planner.plan_shards(current_files=perm, weights_data=w_perm, python_version="3.13")
        assert got["summary"]["assignment_sha256"] == ref["summary"]["assignment_sha256"]


def test_churn_handles_additions_deletions_and_renames_deterministically_never_zero() -> None:
    measured = {
        "tests/t/test_keep_1.py": 40.0,
        "tests/t/test_keep_2.py": 20.0,
        "tests/t/test_keep_3.py": 10.0,
        "tests/t/test_old_name.py": 35.0,
        "tests/t/test_deleted_1.py": 18.0,
        "tests/t/test_deleted_2.py": 12.0,
    }
    current = [
        "tests/t/test_keep_1.py",
        "tests/t/test_keep_2.py",
        "tests/t/test_keep_3.py",
        "tests/t/test_new_name.py",  # explicit rename from test_old_name.py
        "tests/t/test_brand_new.py",  # added unknown file
    ]
    weights = _make_compact_weights_input({"3.11": measured}, {"3.11": 5.0}, provenance=_pr_provenance())

    plan = planner.plan_shards(
        current_files=current,
        weights_data=weights,
        python_version="3.11",
        shard_count=4,
        rename_map={"tests/t/test_new_name.py": "tests/t/test_old_name.py"},
    )

    # Deleted paths ignored for placement and explicitly reported
    all_placed = {f for s in plan["shards"] for f in s["files"]}
    assert all_placed == set(current)
    assert "tests/t/test_deleted_1.py" not in all_placed
    assert "tests/t/test_deleted_2.py" not in all_placed
    assert "tests/t/test_old_name.py" not in all_placed
    assert plan["churn"]["ignored_removed_paths"] == [
        "tests/t/test_deleted_1.py",
        "tests/t/test_deleted_2.py",
    ]
    assert plan["summary"]["ignored_removed_duration_s"] == 30.0

    # Rename inherits measured weight (35.0) and is reported in BOTH churn and estimated_weights
    assert plan["churn"]["renamed_paths"] == [
        {
            "old_path": "tests/t/test_old_name.py",
            "new_path": "tests/t/test_new_name.py",
            "inherited_weight_s": 35.0,
        }
    ]

    # Added unknown file gets deterministic positive median fallback (median of [10,12,18,20,35,40] = 19.0), NEVER 0.0
    assert plan["churn"]["added_unknown_paths"] == ["tests/t/test_brand_new.py"]
    est_by_file = {rec["file"]: rec for rec in plan["estimated_weights"]}
    assert set(est_by_file.keys()) == {"tests/t/test_new_name.py", "tests/t/test_brand_new.py"}
    assert est_by_file["tests/t/test_new_name.py"]["estimated_weight_s"] == 35.0
    assert est_by_file["tests/t/test_new_name.py"]["estimation_basis"] == "renamed_from_measured"
    assert est_by_file["tests/t/test_brand_new.py"]["estimated_weight_s"] == 19.0
    assert est_by_file["tests/t/test_brand_new.py"]["estimated_weight_s"] > 0.0
    assert est_by_file["tests/t/test_brand_new.py"]["estimation_basis"] == "measured_median"

    # Unmapped rename treats old as removed and new as added positive fallback
    plan_unmapped = planner.plan_shards(
        current_files=current,
        weights_data=weights,
        python_version="3.11",
        shard_count=4,
    )
    assert "tests/t/test_old_name.py" in plan_unmapped["churn"]["ignored_removed_paths"]
    assert plan_unmapped["churn"]["added_unknown_paths"] == [
        "tests/t/test_brand_new.py",
        "tests/t/test_new_name.py",
    ]

    # unknown_policy="fail" rejects unmeasured additions
    with pytest.raises(planner.ShardPlanError, match="unknown_policy='fail'"):
        planner.plan_shards(
            current_files=current,
            weights_data=weights,
            python_version="3.11",
            rename_map={"tests/t/test_new_name.py": "tests/t/test_old_name.py"},
            unknown_policy="fail",
        )


def test_unknown_fallback_never_silently_uses_zero_even_on_zero_duration_weights() -> None:
    measured = {"tests/z/test_a.py": 0.0, "tests/z/test_b.py": 0.0}
    weights = _make_compact_weights_input({"3.12": measured}, {"3.12": 0.0}, provenance=_main_provenance())
    plan = planner.plan_shards(
        current_files=["tests/z/test_a.py", "tests/z/test_b.py", "tests/z/test_new.py"],
        weights_data=weights,
        python_version="3.12",
        shard_count=2,
    )
    est = plan["estimated_weights"]
    assert len(est) == 1
    assert est[0]["file"] == "tests/z/test_new.py"
    assert est[0]["estimated_weight_s"] == planner.MIN_UNKNOWN_WEIGHT_S
    assert est[0]["estimated_weight_s"] > 0.0


def test_rejects_wrong_missing_or_incomplete_python_version_and_bad_provenance() -> None:
    measured = {"tests/a/test_one.py": 2.0, "tests/a/test_two.py": 3.0}
    weights = _make_durations_input({"3.11": measured})
    mind = _make_durations_input({"3.11": {"tests/mind/test_m.py": 1.0}}, scope="mind")

    # Wrong/missing Python minor (never silently falls back to 3.11)
    with pytest.raises(planner.ShardPlanError, match="not present in weights"):
        planner.plan_shards(
            current_files=list(measured.keys()),
            weights_data=weights,
            mind_weights_data=mind,
            python_version="3.12",
            provenance=_main_provenance(),
        )

    # Incomplete weights_complete=False
    bad_incomplete = _make_durations_input({"3.11": measured})
    bad_incomplete["by_python_version"]["3.11"]["weights_complete"] = False
    bad_incomplete["by_python_version"]["3.11"]["coverage_status"] = "partial_sample"
    with pytest.raises(planner.ShardPlanError, match="incomplete"):
        planner.plan_shards(
            current_files=list(measured.keys()),
            weights_data=bad_incomplete,
            mind_weights_data=mind,
            python_version="3.11",
            provenance=_main_provenance(),
        )

    # Non-zero missing duration reports
    bad_missing_rep = _make_durations_input({"3.11": measured})
    bad_missing_rep["by_python_version"]["3.11"]["missing_duration_reports"] = 1
    with pytest.raises(planner.ShardPlanError, match="missing_duration_reports"):
        planner.plan_shards(
            current_files=list(measured.keys()),
            weights_data=bad_missing_rep,
            mind_weights_data=mind,
            python_version="3.11",
            provenance=_main_provenance(),
        )

    # Incomplete Mind weights
    bad_mind = _make_durations_input({"3.11": {"tests/mind/test_m.py": 1.0}}, scope="mind")
    bad_mind["by_python_version"]["3.11"]["weights_complete"] = False
    with pytest.raises(planner.ShardPlanError, match="mind weights.*incomplete"):
        planner.plan_shards(
            current_files=list(measured.keys()),
            weights_data=weights,
            mind_weights_data=bad_mind,
            python_version="3.11",
            provenance=_main_provenance(),
        )

    # Missing provenance
    with pytest.raises(planner.ShardPlanError, match="explicit provenance is required"):
        planner.plan_shards(
            current_files=list(measured.keys()),
            weights_data=weights,
            mind_weights_data=mind,
            python_version="3.11",
        )

    # PR test-merge provenance missing checked_out_sha
    bad_pr_prov = {
        "measurement_scope": "pr_test_merge",
        "source_commit": SAMPLE_PR_HEAD,
        "run_ids": {"ci": 1},
    }
    with pytest.raises(planner.ShardPlanError, match="checked_out_sha"):
        planner.plan_shards(
            current_files=list(measured.keys()),
            weights_data=weights,
            mind_weights_data=mind,
            python_version="3.11",
            provenance=bad_pr_prov,
        )

    # main_commit provenance with mismatched checked_out_sha
    bad_main_prov = {
        "measurement_scope": "main_commit",
        "source_commit": SAMPLE_MAIN_SHA,
        "checked_out_sha": SAMPLE_PR_HEAD,
        "run_ids": {"ci": 1},
    }
    with pytest.raises(planner.ShardPlanError, match="checked_out_sha == source_commit"):
        planner.plan_shards(
            current_files=list(measured.keys()),
            weights_data=weights,
            mind_weights_data=mind,
            python_version="3.11",
            provenance=bad_main_prov,
        )


def test_rejects_invalid_and_duplicate_inputs_and_invalid_renames() -> None:
    measured = {"tests/a/test_one.py": 2.0, "tests/a/test_two.py": 3.0}
    weights = _make_compact_weights_input({"3.13": measured}, {"3.13": 1.0}, provenance=_main_provenance())

    # Duplicate current_files
    with pytest.raises(planner.ShardPlanError, match="duplicate paths"):
        planner.plan_shards(
            current_files=["tests/a/test_one.py", "tests/a/test_one.py"],
            weights_data=weights,
            python_version="3.13",
        )

    # Empty current_files
    with pytest.raises(planner.ShardPlanError, match="non-empty"):
        planner.plan_shards(current_files=[], weights_data=weights, python_version="3.13")

    # Unsafe/non-POSIX paths
    for bad_path in ("../escape.py", "/abs/test_a.py", r"tests\a\test_one.py", "./tests/a/test_one.py", ""):
        with pytest.raises(planner.ShardPlanError):
            planner.plan_shards(
                current_files=[bad_path],
                weights_data=weights,
                python_version="3.13",
            )

    # Invalid weights: negative, NaN, bool
    for bad_val in (-1.0, float("nan"), float("inf"), True):
        bad_w = _make_compact_weights_input(
            {"3.13": {"tests/a/test_one.py": bad_val}},
            {"3.13": 1.0},
            provenance=_main_provenance(),
        )
        with pytest.raises(planner.ShardPlanError):
            planner.plan_shards(
                current_files=["tests/a/test_one.py"],
                weights_data=bad_w,
                python_version="3.13",
            )

    # Invalid rename_map cases
    with pytest.raises(planner.ShardPlanError, match="not present in measured"):
        planner.plan_shards(
            current_files=["tests/a/test_one.py", "tests/a/test_renamed.py"],
            weights_data=weights,
            python_version="3.13",
            rename_map={"tests/a/test_renamed.py": "tests/a/test_missing.py"},
        )
    with pytest.raises(planner.ShardPlanError, match="still exists in current_files"):
        planner.plan_shards(
            current_files=["tests/a/test_one.py", "tests/a/test_two.py", "tests/a/test_renamed.py"],
            weights_data=weights,
            python_version="3.13",
            rename_map={"tests/a/test_renamed.py": "tests/a/test_two.py"},
        )
    with pytest.raises(planner.ShardPlanError, match="same old_path"):
        planner.plan_shards(
            current_files=["tests/a/test_one.py", "tests/a/test_r1.py", "tests/a/test_r2.py"],
            weights_data=weights,
            python_version="3.13",
            rename_map={
                "tests/a/test_r1.py": "tests/a/test_two.py",
                "tests/a/test_r2.py": "tests/a/test_two.py",
            },
        )


def test_validate_shard_assignment_detects_missing_duplicate_and_extra_files() -> None:
    expected = ["tests/test_1.py", "tests/test_2.py", "tests/test_3.py", "tests/test_4.py"]

    ok, probs = planner.validate_shard_assignment(
        current_files=expected,
        shards=[["tests/test_1.py"], ["tests/test_2.py"], ["tests/test_3.py"], []],
        shard_count=4,
    )
    assert ok is False
    assert any("missing_files" in p for p in probs)

    ok, probs = planner.validate_shard_assignment(
        current_files=expected,
        shards=[["tests/test_1.py"], ["tests/test_1.py", "tests/test_2.py"], ["tests/test_3.py"], ["tests/test_4.py"]],
        shard_count=4,
    )
    assert ok is False
    assert any("duplicate_files_across_shards" in p for p in probs)

    ok, probs = planner.validate_shard_assignment(
        current_files=expected,
        shards=[["tests/test_1.py", "tests/test_1.py"], ["tests/test_2.py"], ["tests/test_3.py"], ["tests/test_4.py"]],
        shard_count=4,
    )
    assert ok is False
    assert any("within_shard_duplicates" in p for p in probs)

    ok, probs = planner.validate_shard_assignment(
        current_files=expected,
        shards=[["tests/test_1.py", "tests/test_ghost.py"], ["tests/test_2.py"], ["tests/test_3.py"], ["tests/test_4.py"]],
        shard_count=4,
    )
    assert ok is False
    assert any("extra_unexpected_files" in p for p in probs)


def test_cli_plan_and_compare_under_isolated_python(tmp_path: Path) -> None:
    measured = {
        "tests/t/test_0.py": 1.0,
        "tests/t/test_1.py": 2.0,
        "tests/t/test_2.py": 100.0,
        "tests/t/test_3.py": 3.0,
        "tests/t/test_4.py": 1.0,
        "tests/t/test_5.py": 2.0,
        "tests/t/test_6.py": 90.0,
        "tests/t/test_7.py": 3.0,
    }
    files_json = tmp_path / "files.json"
    weights_json = tmp_path / "weights.json"
    mind_json = tmp_path / "mind.json"
    prov_json = tmp_path / "prov.json"
    out_json = tmp_path / "out.json"

    files_json.write_text(json.dumps(sorted(measured.keys())), encoding="utf-8")
    weights_json.write_text(json.dumps(_make_durations_input({"3.13": measured})), encoding="utf-8")
    mind_json.write_text(
        json.dumps(_make_durations_input({"3.13": {"tests/mind/test_m.py": 15.0}}, scope="mind")),
        encoding="utf-8",
    )
    prov_json.write_text(json.dumps(_pr_provenance()), encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "tools" / "ci_shard_plan.py"),
            "compare",
            "--python-version",
            "3.13",
            "--shard-count",
            "4",
            "--files-json",
            str(files_json),
            "--weights-json",
            str(weights_json),
            "--mind-weights-json",
            str(mind_json),
            "--provenance-json",
            str(prov_json),
            "--json-out",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["plan"]["schema"] == planner.PLAN_SCHEMA
    assert payload["comparison"]["schema"] == planner.COMPARE_SCHEMA
    # Modulo puts 100.0 (idx 2) and 90.0 (idx 6) both on shard 2 (190s); LPT separates them!
    assert payload["comparison"]["modulo_baseline"]["max_shard_work_s"] == 190.0
    assert payload["comparison"]["lpt_candidate"]["max_shard_work_s"] == 100.0
    assert payload["comparison"]["delta"]["max_shard_work_reduction_s"] == 90.0

    # CLI exits 2 on missing Python minor
    bad_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "tools" / "ci_shard_plan.py"),
            "plan",
            "--python-version",
            "3.14",
            "--files-json",
            str(files_json),
            "--weights-json",
            str(weights_json),
            "--mind-weights-json",
            str(mind_json),
            "--provenance-json",
            str(prov_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 2
    assert "not present in weights" in bad_proc.stderr


def test_reconciles_provenance_rejects_conflicts_and_preserves_compatible_inputs() -> None:
    measured = {"tests/a.py": 1.0}
    embedded_pr = {
        "measurement_scope": "pr_test_merge",
        "source_commit": "a" * 40,
        "checked_out_sha": "b" * 40,
        "run_ids": {"ci": 11},
    }
    external_main = {
        "measurement_scope": "main_commit",
        "source_commit": "c" * 40,
        "checked_out_sha": "c" * 40,
        "run_ids": {"ci": 22},
    }
    weights_with_pr = _make_compact_weights_input({"3.11": measured}, {"3.11": 1.0}, provenance=embedded_pr)

    # Exact conflict repro: embedded pr_test_merge vs external main_commit MUST fail closed
    with pytest.raises(planner.ShardPlanError, match="conflicting provenance fields"):
        planner.plan_shards(
            current_files=["tests/a.py"],
            weights_data=weights_with_pr,
            python_version="3.11",
            provenance=external_main,
        )

    # Normalized run_id alias conflict (ci_run_id=11 vs run_ids={"ci": 22}) rejected
    weights_alias = _make_compact_weights_input(
        {"3.11": measured},
        {"3.11": 1.0},
        provenance={
            "measurement_scope": "main_commit",
            "source_commit": "c" * 40,
            "ci_run_id": 11,
        },
    )
    with pytest.raises(planner.ShardPlanError, match="run_ids.ci"):
        planner.plan_shards(
            current_files=["tests/a.py"],
            weights_data=weights_alias,
            python_version="3.11",
            provenance=external_main,
        )

    # Invalid embedded provenance cannot be bypassed by a valid external provenance
    weights_bad_embedded = _make_compact_weights_input(
        {"3.11": measured},
        {"3.11": 1.0},
        provenance={"measurement_scope": "pr_test_merge", "source_commit": "a" * 40, "run_ids": {"ci": 11}},
    )
    with pytest.raises(planner.ShardPlanError, match="weights_embedded provenance invalid"):
        planner.plan_shards(
            current_files=["tests/a.py"],
            weights_data=weights_bad_embedded,
            python_version="3.11",
            provenance=external_main,
        )

    # Conflicting mind_weights_data embedded provenance rejected
    mind_conflict = _make_durations_input({"3.11": {"tests/mind/test_m.py": 1.0}}, scope="mind")
    mind_conflict["provenance"] = external_main
    weights_no_mind = _make_durations_input({"3.11": measured})
    weights_no_mind["provenance"] = embedded_pr
    with pytest.raises(planner.ShardPlanError, match="conflicting provenance fields"):
        planner.plan_shards(
            current_files=["tests/a.py"],
            weights_data=weights_no_mind,
            mind_weights_data=mind_conflict,
            python_version="3.11",
        )

    # Compatible multi-source provenance (normalized alias + complementary run_ids/metadata) merges cleanly
    compatible_external = {
        "measurement_scope": "pr_test_merge",
        "source_commit": "a" * 40,
        "checked_out_sha": "b" * 40,
        "ci_run_id": 11,
        "tests_run_id": 12,
        "pr_number": 2292,
        "repo": "Ahkeratmehilaiset/waggledance-swarm",
    }
    merged_plan = planner.plan_shards(
        current_files=["tests/a.py"],
        weights_data=weights_with_pr,
        python_version="3.11",
        provenance=compatible_external,
    )
    assert merged_plan["provenance"]["measurement_scope"] == "pr_test_merge"
    assert merged_plan["provenance"]["is_pr_only_validation"] is True
    assert merged_plan["provenance"]["run_ids"] == {"ci": 11, "tests": 12}
    assert merged_plan["provenance"]["pr_number"] == 2292

    # Single-source embedded provenance alone remains valid
    single_embedded = planner.plan_shards(
        current_files=["tests/a.py"],
        weights_data=weights_with_pr,
        python_version="3.11",
    )
    assert single_embedded["provenance"]["measurement_scope"] == "pr_test_merge"
    assert single_embedded["provenance"]["run_ids"] == {"ci": 11}


def test_cli_provenance_conflict_and_compatible_paths(tmp_path: Path) -> None:
    files_json = tmp_path / "files.json"
    weights_json = tmp_path / "weights.json"
    conflict_prov_json = tmp_path / "conflict_prov.json"
    compat_prov_json = tmp_path / "compat_prov.json"
    out_json = tmp_path / "plan.json"

    embedded_pr = {
        "measurement_scope": "pr_test_merge",
        "source_commit": "a" * 40,
        "checked_out_sha": "b" * 40,
        "run_ids": {"ci": 11},
    }
    weights_doc = _make_compact_weights_input({"3.11": {"tests/a.py": 1.0}}, {"3.11": 1.0}, provenance=embedded_pr)
    files_json.write_text(json.dumps(["tests/a.py"]), encoding="utf-8")
    weights_json.write_text(json.dumps(weights_doc), encoding="utf-8")
    conflict_prov_json.write_text(
        json.dumps(
            {
                "measurement_scope": "main_commit",
                "source_commit": "c" * 40,
                "checked_out_sha": "c" * 40,
                "run_ids": {"ci": 22},
            }
        ),
        encoding="utf-8",
    )
    compat_prov_json.write_text(
        json.dumps(
            {
                "measurement_scope": "pr_test_merge",
                "source_commit": "a" * 40,
                "checked_out_sha": "b" * 40,
                "ci_run_id": 11,
                "tests_run_id": 12,
            }
        ),
        encoding="utf-8",
    )

    # Normal CLI path MUST reject conflicting embedded vs --provenance-json (exit 2)
    conflict_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "tools" / "ci_shard_plan.py"),
            "plan",
            "--python-version",
            "3.11",
            "--files-json",
            str(files_json),
            "--weights-json",
            str(weights_json),
            "--provenance-json",
            str(conflict_prov_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert conflict_proc.returncode == 2
    assert "conflicting provenance fields" in conflict_proc.stderr

    # Normal CLI path accepts compatible embedded + --provenance-json and preserves is_pr_only_validation=True
    compat_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "tools" / "ci_shard_plan.py"),
            "plan",
            "--python-version",
            "3.11",
            "--files-json",
            str(files_json),
            "--weights-json",
            str(weights_json),
            "--provenance-json",
            str(compat_prov_json),
            "--json-out",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert compat_proc.returncode == 0, compat_proc.stderr
    plan = json.loads(out_json.read_text(encoding="utf-8"))
    assert plan["provenance"]["is_pr_only_validation"] is True
    assert plan["provenance"]["run_ids"] == {"ci": 11, "tests": 12}

    # Normal CLI path accepts single-source embedded provenance without --provenance-json
    single_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO_ROOT / "tools" / "ci_shard_plan.py"),
            "plan",
            "--python-version",
            "3.11",
            "--files-json",
            str(files_json),
            "--weights-json",
            str(weights_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert single_proc.returncode == 0, single_proc.stderr
    single_plan = json.loads(single_proc.stdout)
    assert single_plan["provenance"]["measurement_scope"] == "pr_test_merge"
    assert single_plan["provenance"]["run_ids"] == {"ci": 11}
