"""Contract for sharded CI execution, budgets, parity, and fail-closed aggregation.

Previously ``unified`` ran the entire pytest suite in one serial 60+ minute step
and Python 3.13 ran twice across ``tests.yml`` (``unified``) and ``ci.yml``
(``test (3.13)``). WP-2 A splits each Python version (3.11, 3.12, 3.13) across
4 isolated Ubuntu shard runners with deterministic file-level modulo sharding,
removes the duplicate Python 3.13 execution while preserving all 6 required
GitHub status check contexts and every non-overlapping step of ``unified``, and
enforces exact node-ID, multiplicity, and phase-record parity against serial
collection before any check can pass.

Scope: pins the workflow YAML contracts and exercises the verbatim shard-runner,
shard-aggregator, and xdist-measure comparison scripts against real synthetic
multi-file pytest suites (isolated in ``tmp_path``).
"""
from __future__ import annotations

import collections
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
WORKFLOW = WORKFLOW_DIR / "tests.yml"
CI_WORKFLOW = WORKFLOW_DIR / "ci.yml"
XDIST_WORKFLOW = WORKFLOW_DIR / "xdist-measure.yml"

SHARD_MIN_BUDGET_MINUTES = 30
SHARD_MAX_BUDGET_MINUTES = 60
AGGREGATOR_MIN_BUDGET_MINUTES = 20
AGGREGATOR_MAX_BUDGET_MINUTES = 45

UNIFIED_STEPS = [
    "Require upstream shards succeeded",
    "actions/checkout@v7",
    "Set up Python 3.13",
    "Install system dependencies",
    "Install Python dependencies",
    "Upload pip log on failure",
    "Compile all Python files",
    "Run legacy tests (informational)",
    "Download shard evidence",
    "Verify sharded pytest parity and results",
    "Run benchmark baseline",
    "Upload benchmark artifacts",
]

ALL_FOUR_AGGREGATORS = (
    (CI_WORKFLOW, "test-shard-311", "Run sharded tests", "test-py311", "ci-shard-py3.11-", "3.11"),
    (CI_WORKFLOW, "test-shard-312", "Run sharded tests", "test-py312", "ci-shard-py3.12-", "3.12"),
    (WORKFLOW, "unified-shard", "Run sharded pytest", "unified", "unified-shard-", "3.13"),
    (WORKFLOW, "unified-shard", "Run sharded pytest", "test-py313", "unified-shard-", "3.13"),
)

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


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _jobs() -> dict:
    return _load(WORKFLOW)["jobs"]


def _step(job: dict, name: str) -> dict:
    matches = [step for step in job["steps"] if step.get("name") == name]
    assert len(matches) == 1, (name, matches)
    return matches[0]


def _extract_heredoc_python(run_text: str) -> str:
    match = re.search(r"<<'EOF'\n(.*)\nEOF\s*$", run_text, re.DOTALL)
    assert match, "expected inline Python heredoc in workflow step"
    return match.group(1)


def _clean_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("WD_", "AGENT_BRIDGE_", "PYTEST_"))
    }
    env.pop("PYTHONPATH", None)
    return env


def _build_synthetic_suite(workspace: Path) -> None:
    """Create 8 disjoint test files + 10 synthetic Mind test files covering pass/skip/xfail/subTest."""
    tests_dir = workspace / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    # Minimal pyproject.toml so pytest does not walk up into the real repository root.
    (workspace / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = [\"tests\"]\n", encoding="utf-8")

    (tests_dir / "test_0_basic.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('val', [1, 2, 3])\n"
        "def test_param_pass(val):\n"
        "    assert val > 0\n",
        encoding="utf-8",
    )
    (tests_dir / "test_1_skip_marker.py").write_text(
        "import pytest\n"
        "def test_ok_one():\n"
        "    assert True\n"
        "@pytest.mark.skip(reason='static marker skip')\n"
        "def test_marked_skip():\n"
        "    assert False\n",
        encoding="utf-8",
    )
    (tests_dir / "test_2_runtime_skip.py").write_text(
        "import pytest\n"
        "def test_runtime_skip():\n"
        "    pytest.skip('runtime skip in call phase')\n"
        "def test_ok_two():\n"
        "    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    (tests_dir / "test_3_xfail.py").write_text(
        "import pytest\n"
        "@pytest.mark.xfail(reason='expected failure')\n"
        "def test_expected_fail():\n"
        "    assert False\n"
        "@pytest.mark.xfail(strict=False, reason='allowed xpass')\n"
        "def test_non_strict_xpass():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_4_subtests.py").write_text(
        "import unittest\n"
        "class SubtestCases(unittest.TestCase):\n"
        "    def test_with_subtests(self):\n"
        "        for i in range(3):\n"
        "            with self.subTest(i=i):\n"
        "                self.assertGreaterEqual(i, 0)\n"
        "        with self.subTest(skipped='yes'):\n"
        "            self.skipTest('skipped subtest')\n",
        encoding="utf-8",
    )
    for idx in (5, 6, 7):
        (tests_dir / f"test_{idx}_more.py").write_text(
            f"def test_file_{idx}_a():\n"
            f"    assert {idx} == {idx}\n"
            f"def test_file_{idx}_b():\n"
            f"    assert True\n",
            encoding="utf-8",
        )

    for rel in MIND_TESTS:
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        stem = target.stem
        target.write_text(
            f"def test_{stem}_ok():\n"
            f"    assert True\n",
            encoding="utf-8",
        )

    tools_dir = workspace / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "tools" / "ci_shard_plan.py", tools_dir / "ci_shard_plan.py")
    synth_files = {
        "tests/test_0_basic.py": 4.0,
        "tests/test_1_skip_marker.py": 1.0,
        "tests/test_2_runtime_skip.py": 2.5,
        "tests/test_3_xfail.py": 1.5,
        "tests/test_4_subtests.py": 3.5,
        "tests/test_5_more.py": 2.0,
        "tests/test_6_more.py": 3.0,
        "tests/test_7_more.py": 1.2,
    }
    weights_payload = {
        "schema": "wd.ci-shard-weights.v1",
        "provenance": {
            "measurement_scope": "main_commit",
            "source_commit": "392b5b05ee060dd8466612b80ef409436dbc5291",
            "checked_out_sha": "392b5b05ee060dd8466612b80ef409436dbc5291",
            "run_ids": {"ci": 48471736936, "tests": 48471736916},
            "label": "synthetic-contract-fixture",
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
                "mind_fixed_load_s": 0.25,
                "files": dict(synth_files),
            }
            for py in ("3.11", "3.12", "3.13")
        },
    }
    ci_data_dir = workspace / ".github" / "ci"
    ci_data_dir.mkdir(parents=True, exist_ok=True)
    (ci_data_dir / "ci_shard_weights.data").write_text(json.dumps(weights_payload, indent=2), encoding="utf-8")


def _run_all_shards(
    workspace: Path,
    runner_py: str,
    prefix: str,
    py_ver: str,
    shard_count: int = 4,
) -> list[subprocess.CompletedProcess[str]]:
    artifacts_root = workspace / "shard-artifacts"
    if artifacts_root.exists():
        shutil.rmtree(artifacts_root)
    artifacts_root.mkdir(parents=True)
    results = []
    env = _clean_env()
    for idx in range(shard_count):
        shard_dir = workspace / "shard"
        if shard_dir.exists():
            shutil.rmtree(shard_dir)
        proc = subprocess.run(
            [sys.executable, "-", str(idx), str(shard_count), py_ver],
            input=runner_py,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        results.append(proc)
        if shard_dir.exists():
            shutil.copytree(shard_dir, artifacts_root / f"{prefix}{idx}")
    return results


def _run_aggregator(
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


def test_the_workflow_keeps_expected_sharded_and_required_jobs():
    assert set(_jobs()) == {"unified-shard", "unified", "test-py313", "lock-resolver-check"}


def test_the_unified_job_keeps_every_non_overlapping_step_in_order():
    steps = _jobs()["unified"]["steps"]
    assert [step.get("name") or step.get("uses") for step in steps] == UNIFIED_STEPS


def test_the_sharded_pytest_steps_run_full_suite_and_can_fail():
    jobs = _jobs()
    shard_job = jobs["unified-shard"]
    assert shard_job["strategy"] == {"fail-fast": False, "matrix": {"shard": [0, 1, 2, 3]}}
    shard_step = _step(shard_job, "Run sharded pytest")
    assert "continue-on-error" not in shard_step and "continue-on-error" not in shard_job
    assert "if" not in shard_step and "timeout-minutes" not in shard_step
    # The only allowed job condition skips the full shards for draft pull requests.
    assert shard_job["if"] == "${{ github.event_name != 'pull_request' || !github.event.pull_request.draft }}"

    for agg_id in ("unified", "test-py313"):
        agg_job = jobs[agg_id]
        assert agg_job["needs"] == ["unified-shard"]
        assert agg_job["if"] == "${{ always() }}"
        gate_step = agg_job["steps"][0]
        assert gate_step["name"] == "Require upstream shards succeeded"
        assert gate_step["if"] == "${{ always() }}"
        assert "continue-on-error" not in gate_step
        verify_step = _step(agg_job, "Verify sharded pytest parity and results")
        assert "continue-on-error" not in verify_step and "continue-on-error" not in agg_job
        assert "if" not in verify_step and "timeout-minutes" not in verify_step


def test_the_sharded_and_aggregator_budgets_are_bounded_integers():
    jobs = _jobs()
    shard_budget = jobs["unified-shard"]["timeout-minutes"]
    unified_budget = jobs["unified"]["timeout-minutes"]
    py313_budget = jobs["test-py313"]["timeout-minutes"]

    assert type(shard_budget) is int and SHARD_MIN_BUDGET_MINUTES <= shard_budget <= SHARD_MAX_BUDGET_MINUTES
    assert type(unified_budget) is int and AGGREGATOR_MIN_BUDGET_MINUTES <= unified_budget <= AGGREGATOR_MAX_BUDGET_MINUTES
    assert type(py313_budget) is int and 10 <= py313_budget <= 30


def test_the_lock_resolver_budget_is_unchanged_and_omits_bloated_pip_cache():
    lock_job = _jobs()["lock-resolver-check"]
    assert lock_job["timeout-minutes"] == 10
    for job_id, job in _jobs().items():
        for step in job["steps"]:
            if str(step.get("uses", "")).startswith("actions/setup-python@"):
                assert "cache" not in (step.get("with") or {}), (
                    f"{job_id} must not restore the multi-GB pip cache during setup-python"
                )


def test_nothing_in_the_workflow_can_skip_or_narrow_the_pytest_run():
    """Grok advice 4f94920d (Q2): no env, defaults, working-directory, shell, or export can narrow CI."""
    workflow = _load(WORKFLOW)
    assert set(workflow) == {"name", True, "concurrency", "jobs"}  # YAML 1.1: "on" -> True
    assert set(workflow["concurrency"]) == {"group", "cancel-in-progress"}

    shard_job = workflow["jobs"]["unified-shard"]
    assert set(shard_job) == {"if", "runs-on", "timeout-minutes", "strategy", "steps"}
    assert set(_step(shard_job, "Run sharded pytest")) == {"name", "run"}

    unified_job = workflow["jobs"]["unified"]
    assert set(unified_job) == {"needs", "if", "runs-on", "timeout-minutes", "steps"}
    assert set(_step(unified_job, "Verify sharded pytest parity and results")) == {"name", "run"}

    for job in workflow["jobs"].values():
        assert not [
            step
            for step in job["steps"]
            if "env" in step or "working-directory" in step or "shell" in step
        ]
    text = WORKFLOW.read_text(encoding="utf-8")
    for token in ("PYTEST_ADDOPTS", "GITHUB_ENV", "GITHUB_PATH"):
        assert token not in text, token


def _bash() -> str:
    if sys.platform == "win32":
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, check=True).stdout
        candidate = Path(exec_path.strip()).parents[2] / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
        pytest.fail(f"Git Bash not found at {candidate}")
    found = shutil.which("bash")
    assert found, "bash is required"
    return found


def test_all_four_verify_scripts_are_byte_identical_and_guard_cancelled_upstream():
    """RCO2 finding on #2289: pin all four aggregators' upstream gate and verify scripts."""
    scripts = []
    for wf_path, shard_job, _, agg_job, _, _ in ALL_FOUR_AGGREGATORS:
        wf = _load(wf_path)
        job = wf["jobs"][agg_job]
        assert job["if"] == "${{ always() }}", (wf_path.name, agg_job)
        gate = job["steps"][0]
        assert gate["name"] == "Require upstream shards succeeded"
        assert gate["if"] == "${{ always() }}"
        assert f'RESULT="${{{{ needs.{shard_job}.result }}}}"' in gate["run"]
        scripts.append(_extract_heredoc_python(_step(job, "Verify sharded pytest parity and results")["run"]))
    assert len(set(scripts)) == 1, "all four aggregators must share byte-identical verify logic"


@pytest.mark.parametrize("wf_path,shard_job,_,agg_job,__,___", ALL_FOUR_AGGREGATORS)
@pytest.mark.parametrize("upstream_result,expect_ok", [
    ("success", True),
    ("cancelled", False),
    ("failure", False),
    ("skipped", False),
    ("", False),
])
def test_all_four_upstream_gates_pass_only_on_success_and_fail_on_cancel_or_incomplete(
    tmp_path, wf_path, shard_job, _, agg_job, __, ___, upstream_result, expect_ok
):
    """Execute the verbatim Require upstream shards succeeded bash step from every aggregator."""
    wf = _load(wf_path)
    gate_run = wf["jobs"][agg_job]["steps"][0]["run"]
    expr = f"${{{{ needs.{shard_job}.result }}}}"
    assert expr in gate_run
    rendered = gate_run.replace(expr, upstream_result)
    proc = subprocess.run(
        [_bash(), "-e"],
        input=rendered,
        cwd=tmp_path,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if expect_ok:
        assert proc.returncode == 0, proc.stdout + proc.stderr
    else:
        assert proc.returncode != 0, f"expected fail-closed on {upstream_result!r}: {proc.stdout}"
        assert f"result={upstream_result}" in proc.stdout


@pytest.mark.parametrize(
    "wf_path,shard_job,shard_step,agg_job,prefix,py_ver",
    ALL_FOUR_AGGREGATORS,
)
def test_verbatim_sharded_scripts_prove_exact_serial_nodeid_multiplicity_and_outcome_parity(
    tmp_path, wf_path, shard_job, shard_step, agg_job, prefix, py_ver
):
    """Run the verbatim workflow scripts end-to-end and verify exact parity against serial pytest."""
    _build_synthetic_suite(tmp_path)
    wf = _load(wf_path)
    runner_py = _extract_heredoc_python(_step(wf["jobs"][shard_job], shard_step)["run"])
    verify_py = _extract_heredoc_python(_step(wf["jobs"][agg_job], "Verify sharded pytest parity and results")["run"])

    # 1. Execute all 4 shards with the verbatim workflow runner.
    shard_runs = _run_all_shards(tmp_path, runner_py, prefix, py_ver)
    for idx, proc in enumerate(shard_runs):
        assert proc.returncode == 0, f"shard {idx} failed:\n{proc.stdout}\n{proc.stderr}"

    # 2. Execute the verbatim workflow aggregator -> must pass with exact parity.
    agg = _run_aggregator(tmp_path, verify_py, prefix, py_ver, min_tests_floor=4)
    assert agg.returncode == 0, agg.stdout + agg.stderr
    assert "ALL SHARD PARITY AND RESULT CHECKS PASSED" in agg.stdout

    # 3. Independently run SERIAL pytest on tests/ and compare exact node IDs, multiplicities,
    #    phase outcomes, and subtest outcomes against the union of all 4 shards.
    serial_dir = tmp_path / "serial-check"
    serial_dir.mkdir()
    shutil.copy(tmp_path / "shard-artifacts" / f"{prefix}0" / "wd_shard_plugin.py", serial_dir / "wd_shard_plugin.py")
    serial_collect = serial_dir / "serial-collected.json"
    serial_reports = serial_dir / "serial-reports.jsonl"
    serial_env = _clean_env()
    serial_env["PYTHONPATH"] = str(serial_dir.resolve())
    serial_env["WD_COLLECT_OUT"] = str(serial_collect.resolve())
    serial_env["WD_REPORTS_OUT"] = str(serial_reports.resolve())
    serial_proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-q", "--tb=short", "-p", "no:warnings", "-p", "wd_shard_plugin"],
        cwd=tmp_path,
        env=serial_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert serial_proc.returncode == 0, serial_proc.stdout + serial_proc.stderr

    def parse_outcomes(jsonl_paths: list[Path]):
        phases = collections.defaultdict(list)
        subtests = collections.defaultdict(list)
        for p in jsonl_paths:
            for line in p.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                entry = json.loads(line)
                if entry.get("subtest"):
                    subtests[entry["nodeid"]].append((entry["when"], entry["outcome"]))
                else:
                    phases[entry["nodeid"]].append((entry["when"], entry["outcome"]))
        return dict(phases), {k: sorted(v) for k, v in subtests.items()}

    serial_collected = collections.Counter(json.loads(serial_collect.read_text(encoding="utf-8")))
    sharded_collected = collections.Counter()
    shard_report_files = []
    for idx in range(4):
        folder = tmp_path / "shard-artifacts" / f"{prefix}{idx}"
        sharded_collected += collections.Counter(json.loads((folder / "tests-collected.json").read_text(encoding="utf-8")))
        shard_report_files.append(folder / "tests-reports.jsonl")

    assert sharded_collected == serial_collected
    assert parse_outcomes(shard_report_files) == parse_outcomes([serial_reports])
    assert "tests/test_4_subtests.py::SubtestCases::test_with_subtests" in parse_outcomes(shard_report_files)[1]


def test_verbatim_aggregator_fails_closed_on_tampering_missing_and_floor(tmp_path):
    """Verify every fail-closed guard in Verify sharded pytest parity and results."""
    _build_synthetic_suite(tmp_path)
    wf = _load(WORKFLOW)
    runner_py = _extract_heredoc_python(_step(wf["jobs"]["unified-shard"], "Run sharded pytest")["run"])
    verify_py = _extract_heredoc_python(_step(wf["jobs"]["unified"], "Verify sharded pytest parity and results")["run"])
    prefix = "unified-shard-"

    shard_runs = _run_all_shards(tmp_path, runner_py, prefix, "3.13")
    assert all(p.returncode == 0 for p in shard_runs)

    # Control: clean pass.
    ok = _run_aggregator(tmp_path, verify_py, prefix, "3.13", min_tests_floor=4)
    assert ok.returncode == 0, ok.stdout + ok.stderr

    # 1. Floor guard (production passes 4200).
    too_few = _run_aggregator(tmp_path, verify_py, prefix, "3.13", min_tests_floor=4200)
    assert too_few.returncode != 0 and "dropped below 4200" in too_few.stdout

    # 2. Upstream shard job non-success (cancelled, failure, skipped) even if artifacts look green.
    for non_success in ("cancelled", "failure", "skipped"):
        upstream_fail = _run_aggregator(
            tmp_path, verify_py, prefix, "3.13", shard_job_result=non_success, min_tests_floor=4
        )
        assert upstream_fail.returncode != 0 and f"upstream shard job result is {non_success!r}" in upstream_fail.stdout

    # 3. Snapshot artifacts for mutation cases.
    backup = tmp_path / "backup-artifacts"
    shutil.copytree(tmp_path / "shard-artifacts", backup)

    def reset_artifacts():
        shutil.rmtree(tmp_path / "shard-artifacts")
        shutil.copytree(backup, tmp_path / "shard-artifacts")

    # 3a. Missing shard folder.
    shutil.rmtree(tmp_path / "shard-artifacts" / f"{prefix}2")
    missing_shard = _run_aggregator(tmp_path, verify_py, prefix, "3.13", min_tests_floor=4)
    assert missing_shard.returncode != 0 and "shard 2: missing artifact files" in missing_shard.stdout

    # 3b. Dropped node ID from shard 1 collected + reports.
    reset_artifacts()
    s1_col = tmp_path / "shard-artifacts" / f"{prefix}1" / "tests-collected.json"
    s1_rep = tmp_path / "shard-artifacts" / f"{prefix}1" / "tests-reports.jsonl"
    nodeids = json.loads(s1_col.read_text(encoding="utf-8"))
    dropped = nodeids.pop()
    s1_col.write_text(json.dumps(nodeids), encoding="utf-8")
    kept_lines = [ln for ln in s1_rep.read_text(encoding="utf-8").splitlines() if json.loads(ln)["nodeid"] != dropped]
    s1_rep.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")
    dropped_res = _run_aggregator(tmp_path, verify_py, prefix, "3.13", min_tests_floor=4)
    assert dropped_res.returncode != 0
    assert "tests/ collected parity mismatch" in dropped_res.stdout
    assert "tests/ executed parity mismatch" in dropped_res.stdout

    # 3c. Duplicate file assignment across shards.
    reset_artifacts()
    s0_meta = tmp_path / "shard-artifacts" / f"{prefix}0" / "meta.json"
    s1_meta = tmp_path / "shard-artifacts" / f"{prefix}1" / "meta.json"
    m0 = json.loads(s0_meta.read_text(encoding="utf-8"))
    m1 = json.loads(s1_meta.read_text(encoding="utf-8"))
    m1["shard_files"].append(m0["shard_files"][0])
    s1_meta.write_text(json.dumps(m1), encoding="utf-8")
    dup_res = _run_aggregator(tmp_path, verify_py, prefix, "3.13", min_tests_floor=4)
    assert dup_res.returncode != 0 and "duplicate file assignment" in dup_res.stdout

    # 3d. Unexpected duplicate Mind execution on shard 1.
    reset_artifacts()
    s1_meta_p = tmp_path / "shard-artifacts" / f"{prefix}1" / "meta.json"
    m1 = json.loads(s1_meta_p.read_text(encoding="utf-8"))
    m1["pytest_exit_mind"] = 0
    s1_meta_p.write_text(json.dumps(m1), encoding="utf-8")
    dup_mind = _run_aggregator(tmp_path, verify_py, prefix, "3.13", min_tests_floor=4)
    assert dup_mind.returncode != 0 and "unexpected duplicate Mind execution" in dup_mind.stdout

    # 3e. Python version mismatch in shard metadata.
    reset_artifacts()
    s3_meta_p = tmp_path / "shard-artifacts" / f"{prefix}3" / "meta.json"
    m3 = json.loads(s3_meta_p.read_text(encoding="utf-8"))
    m3["python_version"] = "3.12"
    s3_meta_p.write_text(json.dumps(m3), encoding="utf-8")
    py_mismatch = _run_aggregator(tmp_path, verify_py, prefix, "3.13", min_tests_floor=4)
    assert py_mismatch.returncode != 0 and "python_version" in py_mismatch.stdout


@pytest.mark.parametrize("failure_mode", ["call_failure", "subtest_failure", "setup_error"])
def test_verbatim_sharded_pipeline_fails_closed_on_real_test_subtest_and_setup_failures(
    tmp_path, failure_mode
):
    """Prove failing tests, failing unittest subTests, and setup errors all fail closed."""
    _build_synthetic_suite(tmp_path)
    if failure_mode == "call_failure":
        (tmp_path / "tests" / "test_1_skip_marker.py").write_text(
            "def test_boom():\n    assert 1 == 2\n", encoding="utf-8"
        )
        expected_error = "failed/errored tests"
    elif failure_mode == "subtest_failure":
        (tmp_path / "tests" / "test_4_subtests.py").write_text(
            "import unittest\n"
            "class SubtestBoom(unittest.TestCase):\n"
            "    def test_subtest_boom(self):\n"
            "        with self.subTest(case='bad'):\n"
            "            self.assertEqual(1, 2)\n",
            encoding="utf-8",
        )
        expected_error = "failed subtests"
    else:
        (tmp_path / "tests" / "test_2_runtime_skip.py").write_text(
            "import pytest\n"
            "@pytest.fixture\n"
            "def broken():\n"
            "    raise RuntimeError('setup boom')\n"
            "def test_uses_broken(broken):\n"
            "    assert True\n",
            encoding="utf-8",
        )
        expected_error = "failed/errored tests"

    wf = _load(WORKFLOW)
    runner_py = _extract_heredoc_python(_step(wf["jobs"]["unified-shard"], "Run sharded pytest")["run"])
    verify_py = _extract_heredoc_python(_step(wf["jobs"]["unified"], "Verify sharded pytest parity and results")["run"])
    prefix = "unified-shard-"

    shard_runs = _run_all_shards(tmp_path, runner_py, prefix, "3.13")
    failed_shards = [i for i, proc in enumerate(shard_runs) if proc.returncode != 0]
    assert len(failed_shards) == 1, [p.returncode for p in shard_runs]

    # Even if an attacker/bug forged shard_job_result='success' and meta.pytest_exit_tests=0,
    # the report verifier MUST still catch the failure from tests-reports.jsonl.
    failed_meta_p = tmp_path / "shard-artifacts" / f"{prefix}{failed_shards[0]}" / "meta.json"
    meta = json.loads(failed_meta_p.read_text(encoding="utf-8"))
    assert meta["pytest_exit_tests"] != 0
    meta["pytest_exit_tests"] = 0
    failed_meta_p.write_text(json.dumps(meta), encoding="utf-8")

    agg = _run_aggregator(tmp_path, verify_py, prefix, "3.13", shard_job_result="success", min_tests_floor=4)
    assert agg.returncode != 0
    assert expected_error in agg.stdout


def test_xdist_measure_workflow_handles_pytest9_subtest_reports_without_false_incomplete(tmp_path):
    """Regression guard for xdist-measure run 48166915722 (pytest 9 SubtestReport)."""
    _build_synthetic_suite(tmp_path)
    wf = _load(XDIST_WORKFLOW)
    recorder_run = _step(wf["jobs"]["measure"], "Write the report recorder")["run"]
    recorder_py = _extract_heredoc_python(recorder_run)
    compare_py = _extract_heredoc_python(_step(wf["jobs"]["compare"], "Compare serial and two workers")["run"])

    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    (plugin_dir / "wd_measure_reports.py").write_text(recorder_py, encoding="utf-8")

    env = _clean_env()
    env["PYTHONPATH"] = str(plugin_dir.resolve())

    # Produce identical serial and xdist2 artifact folders from real pytest execution of tests/ and Mind.
    for mode in ("serial", "xdist2"):
        out = tmp_path / "runs" / f"xdist-measure-{mode}"
        out.mkdir(parents=True)
        runner_lines = [f"mode={mode}"]
        for scope, paths in (("tests", ["tests/"]), ("mind", list(MIND_TESTS))):
            col_proc = subprocess.run(
                [sys.executable, "-m", "pytest", *paths, "--collect-only", "-q", "-p", "no:warnings"],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert col_proc.returncode == 0, col_proc.stdout + col_proc.stderr
            col_ids = [ln for ln in col_proc.stdout.splitlines() if "::" in ln]
            (out / f"{scope}-collected.txt").write_text("\n".join(col_ids) + "\n", encoding="utf-8")

            rep_file = out / f"{scope}-reports.jsonl"
            run_env = dict(env, WD_MEASURE_REPORTS=str(rep_file.resolve()))
            run_proc = subprocess.run(
                [sys.executable, "-m", "pytest", *paths, "-q", "--tb=short", "-p", "no:warnings", "-p", "wd_measure_reports"],
                cwd=tmp_path,
                env=run_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert run_proc.returncode == 0, run_proc.stdout + run_proc.stderr
            runner_lines.append(f"pytest_exit_{scope}=0")
        (out / "runner.txt").write_text("\n".join(runner_lines) + "\n", encoding="utf-8")

    comp = subprocess.run(
        [sys.executable, "-"],
        input=compare_py,
        cwd=tmp_path,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert comp.returncode == 0, comp.stdout + comp.stderr
    assert "the two runs collected and completely executed the same tests with the same outcomes" in comp.stdout
