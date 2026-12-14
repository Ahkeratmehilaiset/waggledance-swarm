#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""End-to-end regression tests for WP-2.1 Slice 2 live LPT workflow wiring and fail-closed integrity."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

from tools import ci_shard_plan

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOW_DIR / "ci.yml"
TESTS_WORKFLOW = WORKFLOW_DIR / "tests.yml"
CHECKED_IN_WEIGHTS = ROOT / ".github" / "ci" / "ci_shard_weights.data"

MIND_TESTS = (
    "sandbox/mind/test_mind_capture_producer_reader.py",
    "sandbox/mind/test_mind_capture_producer_state.py",
    "sandbox/mind/test_join_turn.py",
    "sandbox/mind/test_join_card.py",
    "sandbox/mind/test_join_card_delivery.py",
    "sandbox/mind/step1/test_adapter.py",
    "sandbox/mind/step1/test_lane_view.py",
    "sandbox/mind/capture/test_capacity_lens.py",
    "sandbox/mind/capture/test_overlap_lens.py",
    "sandbox/mind/test_mind_chain_driver.py",
)

ALL_FOUR_TARGETS = (
    (CI_WORKFLOW, "test-shard-311", "Run sharded tests", "test-py311", "ci-shard-py3.11-", "3.11"),
    (CI_WORKFLOW, "test-shard-312", "Run sharded tests", "test-py312", "ci-shard-py3.12-", "3.12"),
    (TESTS_WORKFLOW, "unified-shard", "Run sharded pytest", "unified", "unified-shard-", "3.13"),
    (TESTS_WORKFLOW, "unified-shard", "Run sharded pytest", "test-py313", "unified-shard-", "3.13"),
)

THREE_MINOR_RUNNERS = (
    (CI_WORKFLOW, "test-shard-311", "Run sharded tests", "test-py311", "ci-shard-py3.11-", "3.11"),
    (CI_WORKFLOW, "test-shard-312", "Run sharded tests", "test-py312", "ci-shard-py3.12-", "3.12"),
    (TESTS_WORKFLOW, "unified-shard", "Run sharded pytest", "unified", "unified-shard-", "3.13"),
)


def _clean_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("WD_", "AGENT_BRIDGE_", "PYTEST_"))
    }
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _extract_heredoc_python(run_text: str) -> str:
    match = re.search(r"<<'EOF'\n(.*)\nEOF\s*$", run_text, re.DOTALL)
    assert match, "expected inline Python heredoc in workflow step"
    return match.group(1)


def _step_python(wf_path: Path, job_id: str, step_name: str) -> str:
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    matches = [s for s in wf["jobs"][job_id]["steps"] if s.get("name") == step_name]
    assert len(matches) == 1, (wf_path.name, job_id, step_name)
    return _extract_heredoc_python(matches[0]["run"])


def _make_weights_payload(
    by_minor_files: dict[str, dict[str, float]],
    *,
    mind_by_minor: dict[str, float] | None = None,
) -> dict:
    mind_map = mind_by_minor or {py: 1.5 for py in by_minor_files}
    return {
        "schema": "wd.ci-shard-weights.v1",
        "provenance": {
            "measurement_scope": "main_commit",
            "source_commit": "392b5b05ee060dd8466612b80ef409436dbc5291",
            "checked_out_sha": "392b5b05ee060dd8466612b80ef409436dbc5291",
            "run_ids": {"ci": 48471736936, "tests": 48471736916},
            "repo": "Ahkeratmehilaiset/waggledance-swarm",
            "label": "synthetic-lpt-wiring-test",
        },
        "by_python_version": {
            py: {
                "python_minor": py,
                "scope": "tests",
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
                "mind_fixed_load_s": mind_map[py],
                "files": dict(files),
            }
            for py, files in by_minor_files.items()
        },
    }


def _stage_workspace(
    workspace: Path,
    test_names: list[str],
    weights_payload: dict | None,
    *,
    include_planner: bool = True,
) -> None:
    tests_dir = workspace / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (workspace / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    for idx, rel in enumerate(test_names):
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"def test_case_{idx}_a():\n    assert {idx} == {idx}\n"
            f"def test_case_{idx}_b():\n    assert True\n",
            encoding="utf-8",
        )
    for rel in MIND_TESTS:
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"def test_{target.stem}():\n    assert True\n", encoding="utf-8")

    tools_dir = workspace / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    if include_planner:
        shutil.copy(ROOT / "tools" / "ci_shard_plan.py", tools_dir / "ci_shard_plan.py")
    if weights_payload is not None:
        weights_dir = workspace / ".github" / "ci"
        weights_dir.mkdir(parents=True, exist_ok=True)
        (weights_dir / "ci_shard_weights.data").write_text(
            json.dumps(weights_payload, indent=2),
            encoding="utf-8",
        )


def _run_shard(
    workspace: Path,
    runner_py: str,
    shard_index: int,
    py_ver: str,
    *,
    shard_count: int = 4,
) -> subprocess.CompletedProcess[str]:
    shard_dir = workspace / "shard"
    if shard_dir.exists():
        shutil.rmtree(shard_dir)
    return subprocess.run(
        [sys.executable, "-", str(shard_index), str(shard_count), py_ver],
        input=runner_py,
        cwd=workspace,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _run_all_shards(
    workspace: Path,
    runner_py: str,
    prefix: str,
    py_ver: str,
    *,
    shard_count: int = 4,
) -> list[subprocess.CompletedProcess[str]]:
    artifacts_root = workspace / "shard-artifacts"
    if artifacts_root.exists():
        shutil.rmtree(artifacts_root)
    artifacts_root.mkdir(parents=True)
    procs = []
    for idx in range(shard_count):
        proc = _run_shard(workspace, runner_py, idx, py_ver, shard_count=shard_count)
        procs.append(proc)
        shard_dir = workspace / "shard"
        if shard_dir.exists():
            shutil.copytree(shard_dir, artifacts_root / f"{prefix}{idx}")
    return procs


def _run_verify(
    workspace: Path,
    verify_py: str,
    prefix: str,
    py_ver: str,
    *,
    shard_count: int = 4,
    shard_job_result: str = "success",
    min_tests_floor: int = 4,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-",
            "shard-artifacts",
            prefix,
            str(shard_count),
            py_ver,
            shard_job_result,
            str(min_tests_floor),
        ],
        input=verify_py,
        cwd=workspace,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("wf_path,shard_job,shard_step,agg_job,prefix,py_ver", ALL_FOUR_TARGETS)
def test_lpt_wiring_balances_skewed_files_assigns_new_files_and_ignores_removed(
    tmp_path: Path,
    wf_path: Path,
    shard_job: str,
    shard_step: str,
    agg_job: str,
    prefix: str,
    py_ver: str,
) -> None:
    """Real LPT wiring differs from mod-4, handles added+removed churn, keeps Mind on shard 0, and passes parity."""
    # Indices 0 and 4 are both mod-4 == 0 AND heavy; LPT must separate them onto distinct shards.
    existing_files = [f"tests/test_{i:02d}.py" for i in range(8)]
    added_file = "tests/test_99_brand_new.py"
    removed_file = "tests/test_removed_legacy.py"
    current_files = existing_files + [added_file]

    skewed = {
        "tests/test_00.py": 100.0,
        "tests/test_01.py": 10.0,
        "tests/test_02.py": 10.0,
        "tests/test_03.py": 10.0,
        "tests/test_04.py": 95.0,
        "tests/test_05.py": 10.0,
        "tests/test_06.py": 10.0,
        "tests/test_07.py": 10.0,
        removed_file: 42.0,
    }
    weights_payload = _make_weights_payload(
        {"3.11": skewed, "3.12": skewed, "3.13": skewed},
        mind_by_minor={"3.11": 25.0, "3.12": 25.0, "3.13": 25.0},
    )
    _stage_workspace(tmp_path, current_files, weights_payload)

    runner_py = _step_python(wf_path, shard_job, shard_step)
    verify_py = _step_python(wf_path, agg_job, "Verify sharded pytest parity and results")

    procs = _run_all_shards(tmp_path, runner_py, prefix, py_ver)
    for idx, proc in enumerate(procs):
        assert proc.returncode == 0, f"shard {idx} failed:\n{proc.stdout}\n{proc.stderr}"

    metas = [
        json.loads((tmp_path / "shard-artifacts" / f"{prefix}{i}" / "meta.json").read_text(encoding="utf-8"))
        for i in range(4)
    ]

    # Every shard reports identical LPT plan metadata and provenance.
    plan_shas = {m["plan_assignment_sha256"] for m in metas}
    weight_shas = {m["weights_sha256"] for m in metas}
    assert len(plan_shas) == 1
    assert len(weight_shas) == 1
    for idx, meta in enumerate(metas):
        assert meta["shard_selection_mode"] == "lpt"
        assert meta["weights_path"] == ".github/ci/ci_shard_weights.data"
        assert meta["plan_summary"]["estimated_files_count"] == 1
        assert meta["plan_summary"]["added_unknown_files_count"] == 1
        assert meta["plan_summary"]["ignored_removed_files_count"] == 1
        if idx == 0:
            assert meta["pytest_exit_mind"] == 0
        else:
            assert meta["pytest_exit_mind"] is None

    # Disjoint full coverage across all 4 shards (including added file, excluding removed file).
    per_shard_files = [m["shard_files"] for m in metas]
    flat = [f for s in per_shard_files for f in s]
    assert len(flat) == len(set(flat)) == len(current_files)
    assert set(flat) == set(current_files)
    assert removed_file not in flat
    assert added_file in flat

    # Heavy files tests/test_00.py (100s) and tests/test_04.py (95s) MUST NOT collide on shard 0.
    shard_of_00 = next(i for i, s in enumerate(per_shard_files) if "tests/test_00.py" in s)
    shard_of_04 = next(i for i, s in enumerate(per_shard_files) if "tests/test_04.py" in s)
    assert shard_of_00 != shard_of_04
    # Because shard 0 starts with Mind fixed load 25s, heaviest file (100s) goes to shard 1, NOT shard 0.
    assert shard_of_00 == 1
    assert shard_of_04 == 2

    # Downstream parity aggregator passes and emits LPT_PLAN summary.
    agg = _run_verify(tmp_path, verify_py, prefix, py_ver, min_tests_floor=4)
    assert agg.returncode == 0, agg.stdout + agg.stderr
    assert "LPT_PLAN " in agg.stdout
    assert "ALL SHARD PARITY AND RESULT CHECKS PASSED" in agg.stdout


def test_python_minors_select_their_own_per_minor_weights_independently(tmp_path: Path) -> None:
    """Python 3.11, 3.12, and 3.13 use their own per-minor weights and produce distinct plans when weights differ."""
    files = [f"tests/test_{i:02d}.py" for i in range(8)]
    weights_311 = {f: (80.0 if i == 0 else 5.0) for i, f in enumerate(files)}
    weights_312 = {f: (80.0 if i == 1 else 5.0) for i, f in enumerate(files)}
    weights_313 = {f: (80.0 if i == 2 else 5.0) for i, f in enumerate(files)}
    payload = _make_weights_payload(
        {"3.11": weights_311, "3.12": weights_312, "3.13": weights_313},
        mind_by_minor={"3.11": 3.0, "3.12": 3.0, "3.13": 3.0},
    )

    plan_shas = {}
    for wf_path, shard_job, shard_step, agg_job, prefix, py_ver in THREE_MINOR_RUNNERS:
        ws = tmp_path / f"ws_{py_ver}"
        _stage_workspace(ws, files, payload)
        runner_py = _step_python(wf_path, shard_job, shard_step)
        verify_py = _step_python(wf_path, agg_job, "Verify sharded pytest parity and results")

        procs = _run_all_shards(ws, runner_py, prefix, py_ver)
        assert all(p.returncode == 0 for p in procs), [(p.returncode, p.stderr) for p in procs]
        agg = _run_verify(ws, verify_py, prefix, py_ver, min_tests_floor=4)
        assert agg.returncode == 0, agg.stdout + agg.stderr

        m0 = json.loads((ws / "shard-artifacts" / f"{prefix}0" / "meta.json").read_text(encoding="utf-8"))
        plan_shas[py_ver] = m0["plan_assignment_sha256"]

    assert len(set(plan_shas.values())) == 3, plan_shas


@pytest.mark.parametrize(
    "failure_case",
    [
        "missing_weights",
        "missing_planner",
        "corrupt_weights_json",
        "missing_requested_minor",
        "incomplete_weights",
        "missing_provenance",
        "out_of_range_shard_index",
    ],
)
def test_shard_runner_fails_closed_without_modulo_fallback(tmp_path: Path, failure_case: str) -> None:
    """Every missing/corrupt/incomplete planner or weights condition fails closed (no silent modulo fallback)."""
    files = [f"tests/test_{i:02d}.py" for i in range(8)]
    base_weights = {f: 2.0 + i for i, f in enumerate(files)}
    payload = _make_weights_payload({"3.11": base_weights, "3.12": base_weights, "3.13": base_weights})

    if failure_case == "missing_weights":
        _stage_workspace(tmp_path, files, None, include_planner=True)
    elif failure_case == "missing_planner":
        _stage_workspace(tmp_path, files, payload, include_planner=False)
    elif failure_case == "corrupt_weights_json":
        _stage_workspace(tmp_path, files, payload)
        (tmp_path / ".github" / "ci" / "ci_shard_weights.data").write_text("{not valid json", encoding="utf-8")
    elif failure_case == "missing_requested_minor":
        del payload["by_python_version"]["3.13"]
        _stage_workspace(tmp_path, files, payload)
    elif failure_case == "incomplete_weights":
        payload["by_python_version"]["3.13"]["weights_complete"] = False
        payload["by_python_version"]["3.13"]["coverage_status"] = "partial_sample"
        _stage_workspace(tmp_path, files, payload)
    elif failure_case == "missing_provenance":
        del payload["provenance"]
        _stage_workspace(tmp_path, files, payload)
    elif failure_case == "out_of_range_shard_index":
        _stage_workspace(tmp_path, files, payload)
    else:
        raise AssertionError(failure_case)

    runner_py = _step_python(TESTS_WORKFLOW, "unified-shard", "Run sharded pytest")
    shard_idx = 4 if failure_case == "out_of_range_shard_index" else 0
    proc = _run_shard(tmp_path, runner_py, shard_idx, "3.13")
    assert proc.returncode != 0, f"expected fail-closed non-zero exit for {failure_case}"
    assert not (tmp_path / "shard" / "meta.json").exists(), f"meta.json must not be emitted on {failure_case}"


@pytest.mark.parametrize(
    "tamper_case,expected_error",
    [
        ("tamper_selection_mode", "shard_selection_mode"),
        ("tamper_weights_sha", "weights_sha256"),
        ("tamper_plan_sha", "plan_assignment_sha256"),
        ("tamper_shard_files_json_mismatch", "shard-files.json disagrees"),
        ("swap_files_between_shards", "shard_files diverge from deterministic LPT plan"),
        ("missing_weights_on_aggregator", "missing shard weights"),
    ],
)
def test_aggregator_fails_closed_on_lpt_integrity_tampering(
    tmp_path: Path,
    tamper_case: str,
    expected_error: str,
) -> None:
    """Verify sharded pytest parity and results catches every LPT metadata/weights/plan tampering vector."""
    files = [f"tests/test_{i:02d}.py" for i in range(8)]
    base_weights = {f: 10.0 + i * 3.0 for i, f in enumerate(files)}
    payload = _make_weights_payload({"3.11": base_weights, "3.12": base_weights, "3.13": base_weights})
    _stage_workspace(tmp_path, files, payload)

    runner_py = _step_python(CI_WORKFLOW, "test-shard-311", "Run sharded tests")
    verify_py = _step_python(CI_WORKFLOW, "test-py311", "Verify sharded pytest parity and results")
    prefix = "ci-shard-py3.11-"

    procs = _run_all_shards(tmp_path, runner_py, prefix, "3.11")
    assert all(p.returncode == 0 for p in procs)

    # Positive control before tampering.
    ok = _run_verify(tmp_path, verify_py, prefix, "3.11", min_tests_floor=4)
    assert ok.returncode == 0, ok.stdout + ok.stderr

    s0 = tmp_path / "shard-artifacts" / f"{prefix}0"
    s1 = tmp_path / "shard-artifacts" / f"{prefix}1"
    m0 = json.loads((s0 / "meta.json").read_text(encoding="utf-8"))
    m1 = json.loads((s1 / "meta.json").read_text(encoding="utf-8"))

    if tamper_case == "tamper_selection_mode":
        m0["shard_selection_mode"] = "modulo"
        (s0 / "meta.json").write_text(json.dumps(m0), encoding="utf-8")
    elif tamper_case == "tamper_weights_sha":
        m0["weights_sha256"] = "0" * 64
        (s0 / "meta.json").write_text(json.dumps(m0), encoding="utf-8")
    elif tamper_case == "tamper_plan_sha":
        m0["plan_assignment_sha256"] = "f" * 64
        (s0 / "meta.json").write_text(json.dumps(m0), encoding="utf-8")
    elif tamper_case == "tamper_shard_files_json_mismatch":
        (s0 / "shard-files.json").write_text(json.dumps(list(reversed(m0["shard_files"]))), encoding="utf-8")
    elif tamper_case == "swap_files_between_shards":
        # Swap shard_files between shard 0 and shard 1 while keeping union disjoint and complete.
        m0_files, m1_files = copy.deepcopy(m0["shard_files"]), copy.deepcopy(m1["shard_files"])
        m0["shard_files"], m1["shard_files"] = m1_files, m0_files
        (s0 / "meta.json").write_text(json.dumps(m0), encoding="utf-8")
        (s1 / "meta.json").write_text(json.dumps(m1), encoding="utf-8")
        (s0 / "shard-files.json").write_text(json.dumps(m1_files), encoding="utf-8")
        (s1 / "shard-files.json").write_text(json.dumps(m0_files), encoding="utf-8")
    elif tamper_case == "missing_weights_on_aggregator":
        (tmp_path / ".github" / "ci" / "ci_shard_weights.data").unlink()
    else:
        raise AssertionError(tamper_case)

    res = _run_verify(tmp_path, verify_py, prefix, "3.11", min_tests_floor=4)
    assert res.returncode != 0, f"expected fail-closed on {tamper_case}: {res.stdout}"
    assert expected_error in res.stdout, (tamper_case, res.stdout)


def test_checked_in_weights_plan_real_repo_tests_disjoint_and_non_empty_for_all_minors() -> None:
    """Validate real checked-in .github/ci/ci_shard_weights.data against current repo tests/ for 3.11, 3.12, and 3.13."""
    assert CHECKED_IN_WEIGHTS.is_file(), "checked-in .github/ci/ci_shard_weights.data is required for live CI Slice 2"
    weights_data = json.loads(CHECKED_IN_WEIGHTS.read_text(encoding="utf-8"))
    repo_test_files = sorted(
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "tests").rglob("test_*.py")
        if p.is_file()
    )
    assert len(repo_test_files) >= 1000

    for py in ("3.11", "3.12", "3.13"):
        plan = ci_shard_plan.plan_shards(
            current_files=repo_test_files,
            weights_data=weights_data,
            python_version=py,
            shard_count=4,
            unknown_policy="measured_median",
        )
        assert plan["provenance"]["measurement_scope"] == "main_commit"
        assert plan["algorithm"]["mind_fixed_load_shard0_s"] > 0.0
        shards = [s["files"] for s in plan["shards"]]
        assert all(len(s) > 0 for s in shards), f"empty shard in Python {py} plan"
        ok, problems = ci_shard_plan.validate_shard_assignment(
            current_files=repo_test_files,
            shards=shards,
            shard_count=4,
        )
        assert ok, problems
