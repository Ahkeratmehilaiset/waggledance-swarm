#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Inert regression tests for WP-2.1 backwards-compatible per-file shard duration capture."""
from __future__ import annotations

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
sys.path.insert(0, str(ROOT / "tools"))
import ci_shard_durations as dur  # noqa: E402
import compare_ci_shard_parity as parity  # noqa: E402

WORKFLOW_DIR = ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOW_DIR / "ci.yml"
TESTS_WORKFLOW = WORKFLOW_DIR / "tests.yml"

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

SHARD_TARGETS = (
    (CI_WORKFLOW, "test-shard-311", "Run sharded tests", "test-py311", "ci-shard-py3.11-", "3.11"),
    (CI_WORKFLOW, "test-shard-312", "Run sharded tests", "test-py312", "ci-shard-py3.12-", "3.12"),
    (TESTS_WORKFLOW, "unified-shard", "Run sharded pytest", "unified", "unified-shard-", "3.13"),
)


def _clean_env(extra_pythonpath: Path | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("WD_", "AGENT_BRIDGE_", "PYTEST_"))
    }
    env.pop("PYTHONPATH", None)
    if extra_pythonpath is not None:
        env["PYTHONPATH"] = str(extra_pythonpath)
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


def _build_inert_multi_file_suite(workspace: Path) -> None:
    """Create 8 disjoint test files (including slow setup/teardown + native subtests) and 10 Mind stubs."""
    tests_dir = workspace / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (workspace / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")

    (tests_dir / "test_0_fixture_timing.py").write_text(
        "import time, pytest\n"
        "@pytest.fixture(scope='module')\n"
        "def slow_mod():\n"
        "    time.sleep(0.08)\n"
        "    yield 'ok'\n"
        "    time.sleep(0.04)\n"
        "@pytest.mark.parametrize('val', [1, 2])\n"
        "def test_param_timed(slow_mod, val):\n"
        "    time.sleep(0.03)\n"
        "    assert val > 0\n",
        encoding="utf-8",
    )
    (tests_dir / "test_1_skip_xfail.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='static skip')\n"
        "def test_static_skip():\n"
        "    assert False\n"
        "def test_runtime_skip():\n"
        "    pytest.skip('runtime skip')\n"
        "@pytest.mark.xfail(reason='expected fail')\n"
        "def test_xfail():\n"
        "    assert False\n"
        "@pytest.mark.xfail(strict=False, reason='allowed xpass')\n"
        "def test_xpass():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_2_subtests.py").write_text(
        "import time, unittest, pytest\n"
        "class UnittestSubtests(unittest.TestCase):\n"
        "    def test_unittest_subtests(self):\n"
        "        for i in range(2):\n"
        "            with self.subTest(i=i):\n"
        "                time.sleep(0.05)\n"
        "                self.assertGreaterEqual(i, 0)\n"
        "        with self.subTest(kind='skip'):\n"
        "            self.skipTest('skip unittest subtest')\n"
        "def test_native_pytest_subtests(subtests):\n"
        "    for i in range(2):\n"
        "        with subtests.test(i=i):\n"
        "            time.sleep(0.05)\n"
        "            assert i >= 0\n"
        "    with subtests.test(kind='skip'):\n"
        "        pytest.skip('skip native subtest')\n",
        encoding="utf-8",
    )
    for idx in range(3, 8):
        (tests_dir / f"test_{idx}_plain.py").write_text(
            f"def test_plain_{idx}():\n    assert {idx} == {idx}\n",
            encoding="utf-8",
        )
    for rel in MIND_TESTS:
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"def test_{target.stem}():\n    assert True\n", encoding="utf-8")

    tools_dir = workspace / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "tools" / "ci_shard_plan.py", tools_dir / "ci_shard_plan.py")
    inert_files = {
        "tests/test_0_fixture_timing.py": 3.0,
        "tests/test_1_skip_xfail.py": 1.0,
        "tests/test_2_subtests.py": 2.5,
        "tests/test_3_plain.py": 1.5,
        "tests/test_4_plain.py": 2.0,
        "tests/test_5_plain.py": 1.2,
        "tests/test_6_plain.py": 2.2,
        "tests/test_7_plain.py": 1.8,
    }
    weights_payload = {
        "schema": "wd.ci-shard-weights.v1",
        "provenance": {
            "measurement_scope": "main_commit",
            "source_commit": "392b5b05ee060dd8466612b80ef409436dbc5291",
            "checked_out_sha": "392b5b05ee060dd8466612b80ef409436dbc5291",
            "run_ids": {"ci": 48471736936, "tests": 48471736916},
            "label": "inert-duration-fixture",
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
                "mind_fixed_load_s": 0.15,
                "files": dict(inert_files),
            }
            for py in ("3.11", "3.12", "3.13")
        },
    }
    ci_data_dir = workspace / ".github" / "ci"
    ci_data_dir.mkdir(parents=True, exist_ok=True)
    (ci_data_dir / "ci_shard_weights.data").write_text(json.dumps(weights_payload, indent=2), encoding="utf-8")


@pytest.mark.parametrize("wf_path,shard_job,shard_step,agg_job,prefix,py_ver", SHARD_TARGETS)
def test_workflow_shards_emit_durations_preserve_aggregators_and_exclude_subtest_double_count(
    tmp_path: Path,
    wf_path: Path,
    shard_job: str,
    shard_step: str,
    agg_job: str,
    prefix: str,
    py_ver: str,
) -> None:
    """Verbatim workflow runners capture per-phase durations without breaking aggregators or double-counting subtests."""
    _build_inert_multi_file_suite(tmp_path)
    runner_py = _step_python(wf_path, shard_job, shard_step)
    verify_py = _step_python(wf_path, agg_job, "Verify sharded pytest parity and results")

    artifacts_root = tmp_path / "shard-artifacts"
    artifacts_root.mkdir()
    env = _clean_env()

    shard_records = []
    total_elapsed = 0.0
    for idx in range(4):
        shard_dir = tmp_path / "shard"
        if shard_dir.exists():
            shutil.rmtree(shard_dir)
        proc = subprocess.run(
            [sys.executable, "-", str(idx), "4", py_ver],
            input=runner_py,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        dest = artifacts_root / f"{prefix}{idx}"
        shutil.copytree(shard_dir, dest)
        meta = json.loads((dest / "meta.json").read_text(encoding="utf-8"))
        assert meta["report_duration_captured"] is True
        assert isinstance(meta["pytest_version"], str) and meta["pytest_version"]
        total_elapsed += float(meta["elapsed_seconds_tests"])

        # Every emitted JSONL line carries a valid non-negative finite duration.
        rows = [json.loads(line) for line in (dest / "tests-reports.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        assert rows
        assert all(isinstance(r.get("duration"), (int, float)) and not isinstance(r.get("duration"), bool) and r["duration"] >= 0.0 for r in rows)

        shard_records.append(dur.extract_shard_file_durations(dest, scope="tests"))

    # Verbatim workflow aggregator still passes with zero modifications.
    agg = subprocess.run(
        [sys.executable, "-", "shard-artifacts", prefix, "4", py_ver, "success", "4"],
        input=verify_py,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert agg.returncode == 0, (agg.stdout, agg.stderr)

    merged = dur.merge_python_version_durations(shard_records)
    assert merged["python_versions"] == [py_ver]
    py_block = merged["by_python_version"][py_ver]
    assert py_block["weights_complete"] is True
    assert py_block["collected_files_count"] == 8
    assert py_block["measured_files_count"] == 8
    assert py_block["missing_duration_files_count"] == 0
    assert py_block["invalid_duration_reports"] == 0

    timed = py_block["files"]["tests/test_0_fixture_timing.py"]
    assert timed["duration_status"] == "measured"
    assert timed["setup_s"] >= 0.05
    assert timed["call_s"] >= 0.04
    assert timed["teardown_s"] >= 0.02
    assert timed["duration_s"] == pytest.approx(timed["setup_s"] + timed["call_s"] + timed["teardown_s"], abs=1e-4)

    # Native pytest 9 SubtestReports (3 unittest subTest + 3 pytest subtests = 6) excluded from sum.
    sub_entry = py_block["files"]["tests/test_2_subtests.py"]
    assert sub_entry["duration_status"] == "measured"
    assert sub_entry["subtest_reports_excluded"] == 6
    assert sub_entry["subtest_outcomes"] == {"passed": 4, "skipped": 2}
    assert sub_entry["distinct_nodeids"] == 2
    assert sub_entry["phase_rows"] == 6  # 2 parent tests * (setup + call + teardown)
    assert sub_entry["duration_s"] >= 0.16
    # Parent already accounts for all 4 * 0.05s = 0.20s once; must never double-count past wall clock.
    assert py_block["total_measured_duration_s"] <= total_elapsed


def test_parity_comparator_accepts_duration_bearing_shards_against_legacy_serial_reports(tmp_path: Path) -> None:
    """Adding duration to shard JSONL preserves exact tools/compare_ci_shard_parity.py parity vs legacy serial."""
    _build_inert_multi_file_suite(tmp_path)
    runner_py = _step_python(TESTS_WORKFLOW, "unified-shard", "Run sharded pytest")
    env = _clean_env()

    shards_root = tmp_path / "shards"
    shards_root.mkdir()
    for idx in range(4):
        shard_dir = tmp_path / "shard"
        if shard_dir.exists():
            shutil.rmtree(shard_dir)
        proc = subprocess.run(
            [sys.executable, "-", str(idx), "4", "3.13"],
            input=runner_py,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        shutil.copytree(shard_dir, shards_root / f"unified-shard-{idx}")

    # Build a legacy serial directory (NO 'duration' key in JSONL, matching current shard-parity-measure.yml).
    serial_dir = tmp_path / "serial-py3.13"
    serial_dir.mkdir()
    plugin = serial_dir / "wd_legacy_serial.py"
    plugin.write_text(
        "import json, os, pytest\n"
        "_rep = None\n"
        "def pytest_configure(config):\n"
        "    global _rep\n"
        "    _rep = open(os.environ['WD_REPORTS_OUT'], 'w', encoding='utf-8')\n"
        "@pytest.hookimpl(trylast=True)\n"
        "def pytest_collection_modifyitems(session, config, items):\n"
        "    with open(os.environ['WD_COLLECT_OUT'], 'w', encoding='utf-8') as f:\n"
        "        json.dump([item.nodeid for item in items], f)\n"
        "def pytest_runtest_logreport(report):\n"
        "    _rep.write(json.dumps({'nodeid': report.nodeid, 'when': report.when, 'outcome': report.outcome, 'subtest': type(report).__name__ == 'SubtestReport'}) + '\\n')\n"
        "    _rep.flush()\n"
        "def pytest_unconfigure(config):\n"
        "    _rep.close()\n",
        encoding="utf-8",
    )
    serial_env = _clean_env(serial_dir)
    for scope, targets in (("tests", ["tests/"]), ("mind", list(MIND_TESTS))):
        s_env = dict(
            serial_env,
            WD_COLLECT_OUT=str((serial_dir / f"{scope}-collected.json").resolve()),
            WD_REPORTS_OUT=str((serial_dir / f"{scope}-reports.jsonl").resolve()),
        )
        p = subprocess.run(
            [sys.executable, "-m", "pytest", *targets, "-q", "-p", "no:warnings", "-p", "wd_legacy_serial"],
            cwd=tmp_path,
            env=s_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert p.returncode == 0, (p.stdout, p.stderr)

    checked_out = "a" * 40
    pr_head = "b" * 40
    (serial_dir / "meta.json").write_text(
        json.dumps({
            "python_version": "3.13",
            "checked_out_sha": checked_out,
            "pr_head": pr_head,
            "pytest_exit_tests": 0,
            "pytest_exit_mind": 0,
            "elapsed_seconds_tests": 1.0,
            "elapsed_seconds_mind": 0.2,
        }),
        encoding="utf-8",
    )
    provenance = {
        "schema": "wd.ci-shard-provenance.v1",
        "ok": True,
        "pr_head": pr_head,
        "checked_out_sha": checked_out,
        "runs": {
            "tests": {
                "run_id": 123,
                "workflow_path": ".github/workflows/tests.yml",
                "status": "completed",
                "run_attempt": 1,
                "head_sha": pr_head,
                "jobs": {
                    f"unified-shard ({i})": {
                        "job_id": 200 + i,
                        "status": "completed",
                        "run_attempt": 1,
                        "head_sha": pr_head,
                        "checked_out_sha": checked_out,
                    }
                    for i in range(4)
                },
            }
        },
    }

    report = parity.compare_parity(
        python_version="3.13",
        serial_dir=serial_dir,
        shards_dir=shards_root,
        shard_prefix="unified-shard-",
        shard_count=4,
        expected_checked_out_sha=checked_out,
        expected_pr_head=pr_head,
        provenance=provenance,
    )
    assert report["ok"] is True, report["problems"]
    assert report["tests"]["sharded_subtests"] == {"passed": 4, "skipped": 2}
    assert report["tests"]["serial_subtests"] == {"passed": 4, "skipped": 2}


def test_supported_pytest_version_fixtures_and_explicit_missing_duration_provenance(tmp_path: Path) -> None:
    """Inert fixtures across pytest 7/8, legacy pre-WP-2.1, and pytest 9 preserve explicit provenance."""
    # 1. Pytest 7/8 style fixture (no 'subtest' key on TestReport rows, valid durations).
    # Single shard of a 2-shard run is shard_files_complete=True, but NOT complete per-version weights.
    s_py7 = tmp_path / "shard_py7"
    s_py7.mkdir()
    (s_py7 / "meta.json").write_text(
        json.dumps({"workflow": "ci", "python_version": "3.11", "pytest_version": "7.4.4", "shard_index": 0, "shard_count": 2}),
        encoding="utf-8",
    )
    (s_py7 / "tests-collected.json").write_text(json.dumps(["tests/test_old.py::test_a"]), encoding="utf-8")
    (s_py7 / "tests-reports.jsonl").write_text(
        "\n".join([
            json.dumps({"nodeid": "tests/test_old.py::test_a", "when": "setup", "outcome": "passed", "duration": 0.1}),
            json.dumps({"nodeid": "tests/test_old.py::test_a", "when": "call", "outcome": "passed", "duration": 1.25}),
            json.dumps({"nodeid": "tests/test_old.py::test_a", "when": "teardown", "outcome": "passed", "duration": 0.05}),
        ]) + "\n",
        encoding="utf-8",
    )
    rec_py7 = dur.extract_shard_file_durations(s_py7)
    assert rec_py7["shard_files_complete"] is True
    assert rec_py7["weights_complete"] is False
    assert rec_py7["coverage_status"] == "partial_sample"
    assert rec_py7["pytest_version"] == "7.4.4"
    assert rec_py7["subtest_reports_excluded"] == 0
    assert rec_py7["files"]["tests/test_old.py"]["duration_status"] == "measured"
    assert rec_py7["files"]["tests/test_old.py"]["duration_s"] == pytest.approx(1.4)

    # 2. Legacy pre-WP-2.1 artifact (absent 'duration' key -> explicit missing_duration, NEVER 0.0).
    s_legacy = tmp_path / "shard_legacy"
    s_legacy.mkdir()
    (s_legacy / "meta.json").write_text(
        json.dumps({"workflow": "ci", "python_version": "3.12", "shard_index": 0, "shard_count": 2}),
        encoding="utf-8",
    )
    (s_legacy / "tests-collected.json").write_text(json.dumps(["tests/test_leg.py::test_a"]), encoding="utf-8")
    (s_legacy / "tests-reports.jsonl").write_text(
        "\n".join([
            json.dumps({"nodeid": "tests/test_leg.py::test_a", "when": "setup", "outcome": "passed", "subtest": False}),
            json.dumps({"nodeid": "tests/test_leg.py::test_a", "when": "call", "outcome": "passed", "subtest": False}),
            json.dumps({"nodeid": "tests/test_leg.py::test_a", "when": "teardown", "outcome": "passed", "subtest": False}),
        ]) + "\n",
        encoding="utf-8",
    )
    rec_leg = dur.extract_shard_file_durations(s_legacy)
    assert rec_leg["weights_complete"] is False
    assert rec_leg["missing_duration_reports"] == 3
    assert rec_leg["missing_duration_provenance"] == {
        "absent_key_reports": 3,
        "null_value_reports": 0,
        "invalid_value_reports": 0,
    }
    leg_file = rec_leg["files"]["tests/test_leg.py"]
    assert leg_file["duration_status"] == "missing_duration"
    assert leg_file["duration_s"] is None
    assert rec_leg["coverage"]["missing_duration_files"] == ["tests/test_leg.py"]

    # 3. Pytest 9 fixture with SubtestReport exclusion + partial missing/invalid duration + unexecuted file.
    s_py9 = tmp_path / "shard_py9"
    s_py9.mkdir()
    (s_py9 / "meta.json").write_text(
        json.dumps({"workflow": "tests", "python_version": "3.13", "pytest_version": "9.0.3", "shard_index": 0, "shard_count": 2}),
        encoding="utf-8",
    )
    (s_py9 / "tests-collected.json").write_text(
        json.dumps([
            "tests/test_ok_sub.py::test_sub",
            "tests/test_partial.py::test_p",
            "tests/test_unrun.py::test_never",
        ]),
        encoding="utf-8",
    )
    (s_py9 / "tests-reports.jsonl").write_text(
        "\n".join([
            json.dumps({"nodeid": "tests/test_ok_sub.py::test_sub", "when": "setup", "outcome": "passed", "subtest": False, "duration": 0.1}),
            json.dumps({"nodeid": "tests/test_ok_sub.py::test_sub", "when": "call", "outcome": "passed", "subtest": True, "duration": 0.5}),
            json.dumps({"nodeid": "tests/test_ok_sub.py::test_sub", "when": "call", "outcome": "passed", "subtest": False, "duration": 0.6}),
            json.dumps({"nodeid": "tests/test_ok_sub.py::test_sub", "when": "teardown", "outcome": "passed", "subtest": False, "duration": 0.05}),
            json.dumps({"nodeid": "tests/test_partial.py::test_p", "when": "setup", "outcome": "passed", "subtest": False, "duration": 0.2}),
            json.dumps({"nodeid": "tests/test_partial.py::test_p", "when": "call", "outcome": "passed", "subtest": False, "duration": None}),
            json.dumps({"nodeid": "tests/test_partial.py::test_p", "when": "teardown", "outcome": "passed", "subtest": False, "duration": -1.0}),
        ]) + "\n",
        encoding="utf-8",
    )
    rec_py9 = dur.extract_shard_file_durations(s_py9)
    assert rec_py9["weights_complete"] is False
    assert rec_py9["subtest_reports_excluded"] == 1
    assert rec_py9["files"]["tests/test_ok_sub.py"]["duration_status"] == "measured"
    # 0.1 + 0.6 + 0.05 = 0.75 (0.5 subtest excluded!)
    assert rec_py9["files"]["tests/test_ok_sub.py"]["duration_s"] == pytest.approx(0.75)

    part = rec_py9["files"]["tests/test_partial.py"]
    assert part["duration_status"] == "partial_missing_duration"
    assert part["duration_s"] is None
    assert part["partial_duration_s"] == pytest.approx(0.2)
    assert part["missing_duration_rows"] == 1
    assert part["invalid_duration_rows"] == 1

    unrun = rec_py9["files"]["tests/test_unrun.py"]
    assert unrun["duration_status"] == "unexecuted"
    assert unrun["duration_s"] is None
    assert rec_py9["coverage"]["unexecuted_files"] == ["tests/test_unrun.py"]
    assert rec_py9["coverage"]["missing_duration_files"] == ["tests/test_partial.py", "tests/test_unrun.py"]
    assert rec_py9["missing_duration_provenance"] == {
        "absent_key_reports": 0,
        "null_value_reports": 1,
        "invalid_value_reports": 1,
    }


def test_cli_stdlib_only_extract_shards_separates_python_versions_and_fails_closed(tmp_path: Path) -> None:
    """`python -I -B tools/ci_shard_durations.py extract-shards` separates 3.11/3.12/3.13 without pytest installed."""
    root = tmp_path / "artifacts"
    for py_ver, dur_val in (("3.11", 12.5), ("3.12", 10.0), ("3.13", 8.25)):
        d = root / f"shard-py{py_ver}-0"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(
            json.dumps({"workflow": "ci" if py_ver != "3.13" else "tests", "python_version": py_ver, "pytest_version": "9.0.3", "shard_index": 0, "shard_count": 1}),
            encoding="utf-8",
        )
        (d / "tests-collected.json").write_text(json.dumps(["tests/test_shared.py::test_one"]), encoding="utf-8")
        (d / "tests-reports.jsonl").write_text(
            "\n".join([
                json.dumps({"nodeid": "tests/test_shared.py::test_one", "when": "setup", "outcome": "passed", "subtest": False, "duration": 0.0}),
                json.dumps({"nodeid": "tests/test_shared.py::test_one", "when": "call", "outcome": "passed", "subtest": False, "duration": dur_val}),
                json.dumps({"nodeid": "tests/test_shared.py::test_one", "when": "teardown", "outcome": "passed", "subtest": False, "duration": 0.0}),
            ]) + "\n",
            encoding="utf-8",
        )

    out_json = tmp_path / "merged.json"
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(root), "--json-out", str(out_json)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    merged = json.loads(out_json.read_text(encoding="utf-8"))
    assert merged["schema"] == dur.SCHEMA_MERGED_DURATIONS
    assert merged["python_versions"] == ["3.11", "3.12", "3.13"]
    assert merged["by_python_version"]["3.11"]["files"]["tests/test_shared.py"]["duration_s"] == 12.5
    assert merged["by_python_version"]["3.12"]["files"]["tests/test_shared.py"]["duration_s"] == 10.0
    assert merged["by_python_version"]["3.13"]["files"]["tests/test_shared.py"]["duration_s"] == 8.25
    assert all(merged["by_python_version"][v]["weights_complete"] is True for v in ("3.11", "3.12", "3.13"))

    # Duplicate shard_index within one Python version must fail closed.
    rec_311 = dur.extract_shard_file_durations(root / "shard-py3.11-0")
    with pytest.raises(ValueError, match="duplicate shard_index"):
        dur.merge_python_version_durations([rec_311, rec_311])

    # Duplicate file across distinct shard indices within one Python version must also fail closed.
    rec_311_s0 = json.loads(json.dumps(rec_311))
    rec_311_s0["shard_index"] = 0
    rec_311_s0["shard_count"] = 2
    rec_311_s1 = json.loads(json.dumps(rec_311))
    rec_311_s1["shard_index"] = 1
    rec_311_s1["shard_count"] = 2
    with pytest.raises(ValueError, match="duplicate file"):
        dur.merge_python_version_durations([rec_311_s0, rec_311_s1])

    # Non-None duration_s on non-measured file must fail closed.
    bad = json.loads(json.dumps(rec_311))
    bad["files"]["tests/test_shared.py"]["duration_status"] = "missing_duration"
    with pytest.raises(ValueError, match="duration_s=None"):
        dur.merge_python_version_durations([bad])


def test_standalone_plugin_portable_with_nested_basetemp_and_maxfail_provenance(tmp_path: Path) -> None:
    """Standalone `-p ci_shard_durations` uses explicit suite rootdir/ini and records unexecuted files on `-x`."""
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (suite / "test_01_fail.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")
    (suite / "test_02_unrun.py").write_text("def test_unrun():\n    assert True\n", encoding="utf-8")
    out_json = tmp_path / "plugin_out.json"
    basetemp = tmp_path / "bt"

    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest",
            "-c", str(suite / "pytest.ini"),
            "--rootdir", str(suite),
            "-o", f"cache_dir={basetemp / 'cache'}",
            "-p", "ci_shard_durations",
            f"--wd-durations-out={out_json}",
            "--wd-durations-shard-label=local-x",
            "-x", "-q", "--basetemp", str(basetemp),
            str(suite),
        ],
        cwd=suite,
        env=_clean_env(ROOT / "tools"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["schema"] == dur.SCHEMA_SHARD_DURATIONS
    assert data["source_kind"] == "pytest_plugin"
    assert data["weights_complete"] is False
    assert data["coverage"]["collected_files_count"] == 2
    assert data["coverage"]["measured_files_count"] == 1
    assert data["coverage"]["unexecuted_files"] == ["test_02_unrun.py"]
    assert data["files"]["test_01_fail.py"]["duration_status"] == "measured"
    assert data["files"]["test_02_unrun.py"]["duration_status"] == "unexecuted"
    assert data["files"]["test_02_unrun.py"]["duration_s"] is None

    # Intentional complete standalone plugin session remains usable_weights when all collected files are measured.
    ok_suite = tmp_path / "suite_ok"
    ok_suite.mkdir()
    (ok_suite / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (ok_suite / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    ok_json = tmp_path / "plugin_ok.json"
    ok_bt = tmp_path / "bt_ok"
    ok_proc = subprocess.run(
        [
            sys.executable, "-m", "pytest",
            "-c", str(ok_suite / "pytest.ini"),
            "--rootdir", str(ok_suite),
            "-o", f"cache_dir={ok_bt / 'cache'}",
            "-p", "ci_shard_durations",
            f"--wd-durations-out={ok_json}",
            "--wd-durations-shard-label=standalone-ok",
            "-q", "--basetemp", str(ok_bt),
            str(ok_suite),
        ],
        cwd=ok_suite,
        env=_clean_env(ROOT / "tools"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok_proc.returncode == 0
    ok_rec = json.loads(ok_json.read_text(encoding="utf-8"))
    assert ok_rec["weights_complete"] is True
    assert ok_rec["coverage_status"] == "usable_weights"
    merged_plugin = dur.merge_python_version_durations([ok_rec])
    assert merged_plugin["all_versions_usable_weights"] is True
    py_key = ok_rec["python_minor"]
    assert merged_plugin["by_python_version"][py_key]["shard_coverage"]["mode"] == "standalone_plugin"
    assert merged_plugin["by_python_version"][py_key]["coverage_status"] == "usable_weights"
    assert merged_plugin["by_python_version"][py_key]["weights_complete"] is True


def _write_synthetic_shard(
    folder: Path,
    *,
    python_version: str = "3.11",
    shard_index: int = 0,
    shard_count: int = 4,
    workflow: str = "ci",
    files: list[tuple[str, float]] | None = None,
    write_tests_reports: bool = True,
    write_tests_collected: bool = True,
    mind_files: list[tuple[str, float]] | None = None,
    pytest_exit_mind: int | None = None,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    meta = {
        "workflow": workflow,
        "python_version": python_version,
        "pytest_version": "9.0.3",
        "report_duration_captured": True,
        "shard_index": shard_index,
        "shard_count": shard_count,
        "pytest_exit_tests": 0,
        "pytest_exit_mind": pytest_exit_mind,
    }
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if files is not None:
        nodeids = [f"{fpath}::test_case" for fpath, _ in files]
        if write_tests_collected:
            (folder / "tests-collected.json").write_text(json.dumps(nodeids), encoding="utf-8")
        if write_tests_reports:
            lines = []
            for fpath, total_s in files:
                part = round(total_s / 3.0, 6)
                for phase in ("setup", "call", "teardown"):
                    lines.append(
                        json.dumps({
                            "nodeid": f"{fpath}::test_case",
                            "when": phase,
                            "outcome": "passed",
                            "subtest": False,
                            "duration": part,
                        })
                    )
            (folder / "tests-reports.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    if mind_files is not None:
        m_nodes = [f"{fpath}::test_mind" for fpath, _ in mind_files]
        (folder / "mind-collected.json").write_text(json.dumps(m_nodes), encoding="utf-8")
        m_lines = []
        for fpath, total_s in mind_files:
            part = round(total_s / 3.0, 6)
            for phase in ("setup", "call", "teardown"):
                m_lines.append(
                    json.dumps({
                        "nodeid": f"{fpath}::test_mind",
                        "when": phase,
                        "outcome": "passed",
                        "subtest": False,
                        "duration": part,
                    })
                )
        (folder / "mind-reports.jsonl").write_text("\n".join(m_lines) + "\n", encoding="utf-8")
    return folder


def test_per_version_shard_coverage_four_shard_positive_control_and_partial_missing_shards(tmp_path: Path) -> None:
    """Repro of missing shards (1 of 4) is partial_sample; full 4-shard positive control is usable_weights."""
    # 1. Exact Lead repro: only ci-shard-py3.11-0 out of shard_count=4.
    partial_root = tmp_path / "partial"
    _write_synthetic_shard(
        partial_root / "ci-shard-py3.11-0",
        python_version="3.11",
        shard_index=0,
        shard_count=4,
        files=[("tests/test_a.py", 0.3)],
    )
    partial_out = tmp_path / "partial_result.json"
    p_default = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(partial_root), "--json-out", str(partial_out)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_default.returncode == 0, p_default.stderr
    partial_data = json.loads(partial_out.read_text(encoding="utf-8"))
    assert partial_data["all_versions_usable_weights"] is False
    py311 = partial_data["by_python_version"]["3.11"]
    assert py311["weights_complete"] is False
    assert py311["coverage_status"] == "partial_sample"
    assert py311["shard_coverage"] == {
        "mode": "sharded",
        "scope": "tests",
        "expected_shard_count": 4,
        "expected_shard_indices": [0, 1, 2, 3],
        "observed_shard_indices": [0],
        "reported_shard_indices": [0],
        "missing_shard_indices": [1, 2, 3],
        "shards_missing_reports": [],
        "empty_shard_indices": [],
        "non_applicable_shard_indices": [],
        "complete": False,
    }
    assert "missing_shard_indices:[1, 2, 3]" in py311["incomplete_reasons"]

    p_strict = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(partial_root), "--require-complete"],
        capture_output=True, text=True, timeout=30,
    )
    assert p_strict.returncode == 2

    # 2. Four-shard positive control: shards 0..3 present and complete -> usable_weights.
    full_root = tmp_path / "full4"
    for idx in range(4):
        _write_synthetic_shard(
            full_root / f"ci-shard-py3.11-{idx}",
            python_version="3.11",
            shard_index=idx,
            shard_count=4,
            files=[(f"tests/test_s{idx}.py", 0.3 + idx * 0.3)],
        )
    full_out = tmp_path / "full_result.json"
    p_full = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(full_root), "--require-complete", "--json-out", str(full_out)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_full.returncode == 0, (p_full.stdout, p_full.stderr)
    full_data = json.loads(full_out.read_text(encoding="utf-8"))
    assert full_data["all_versions_usable_weights"] is True
    py311_full = full_data["by_python_version"]["3.11"]
    assert py311_full["weights_complete"] is True
    assert py311_full["coverage_status"] == "usable_weights"
    assert py311_full["incomplete_reasons"] == []
    assert py311_full["shard_coverage"]["complete"] is True
    assert py311_full["shard_coverage"]["reported_shard_indices"] == [0, 1, 2, 3]
    assert py311_full["shard_coverage"]["missing_shard_indices"] == []
    assert py311_full["measured_files_count"] == 4


def test_shard_coverage_rejects_duplicate_out_of_range_conflicting_and_tracks_missing_reports(tmp_path: Path) -> None:
    """Duplicate/out-of-range shard indices and conflicting shard_count fail closed; missing reports mark partial."""
    # 1. Duplicate shard_index even with disjoint files -> fail closed.
    dup_root = tmp_path / "dup_idx"
    _write_synthetic_shard(dup_root / "a", shard_index=0, shard_count=4, files=[("tests/test_a.py", 0.3)])
    _write_synthetic_shard(dup_root / "b", shard_index=0, shard_count=4, files=[("tests/test_b.py", 0.3)])
    recs = [dur.extract_shard_file_durations(dup_root / "a"), dur.extract_shard_file_durations(dup_root / "b")]
    with pytest.raises(ValueError, match="duplicate shard_index"):
        dur.merge_python_version_durations(recs)

    # 2. Out-of-range shard_index and invalid shard_count -> fail closed.
    for bad_name, bad_idx, bad_cnt in (
        ("neg", -1, 4),
        ("oob", 4, 4),
        ("zero_cnt", 0, 0),
    ):
        d = _write_synthetic_shard(
            tmp_path / f"bad_{bad_name}",
            shard_index=bad_idx,
            shard_count=bad_cnt,
            files=[("tests/test_x.py", 0.3)],
        )
        with pytest.raises(ValueError, match="shard_index|shard_count"):
            dur.extract_shard_file_durations(d)

    # Missing shard_index in shard meta.json -> fail closed.
    d_missing_idx = tmp_path / "missing_idx"
    d_missing_idx.mkdir()
    (d_missing_idx / "meta.json").write_text(json.dumps({"workflow": "ci", "python_version": "3.11", "shard_count": 4}), encoding="utf-8")
    (d_missing_idx / "tests-collected.json").write_text(json.dumps(["tests/t.py::test_1"]), encoding="utf-8")
    (d_missing_idx / "tests-reports.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="shard_index"):
        dur.extract_shard_file_durations(d_missing_idx)

    # 3. Conflicting shard_count across shards of same Python version -> fail closed.
    conf_root = tmp_path / "conflict_cnt"
    _write_synthetic_shard(conf_root / "s0", shard_index=0, shard_count=4, files=[("tests/test_a.py", 0.3)])
    _write_synthetic_shard(conf_root / "s1", shard_index=1, shard_count=2, files=[("tests/test_b.py", 0.3)])
    conf_recs = [dur.extract_shard_file_durations(conf_root / "s0"), dur.extract_shard_file_durations(conf_root / "s1")]
    with pytest.raises(ValueError, match="conflicting shard_count"):
        dur.merge_python_version_durations(conf_recs)

    # 4. Artifact present with meta.json but WITHOUT tests-reports.jsonl is never silently skipped.
    norep_root = tmp_path / "missing_report"
    for idx in range(4):
        _write_synthetic_shard(
            norep_root / f"ci-shard-py3.11-{idx}",
            shard_index=idx,
            shard_count=4,
            files=[(f"tests/test_{idx}.py", 0.3)],
            write_tests_reports=(idx != 2),
        )
    norep_out = tmp_path / "norep.json"
    p_norep = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(norep_root), "--json-out", str(norep_out)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_norep.returncode == 0, p_norep.stderr
    norep_data = json.loads(norep_out.read_text(encoding="utf-8"))
    assert norep_data["all_versions_usable_weights"] is False
    py311_nr = norep_data["by_python_version"]["3.11"]
    assert py311_nr["weights_complete"] is False
    assert py311_nr["coverage_status"] == "partial_sample"
    assert py311_nr["shard_coverage"]["observed_shard_indices"] == [0, 1, 2, 3]
    assert py311_nr["shard_coverage"]["reported_shard_indices"] == [0, 1, 3]
    assert py311_nr["shard_coverage"]["shards_missing_reports"] == [2]
    assert py311_nr["shard_coverage"]["missing_shard_indices"] == []
    assert py311_nr["shard_coverage"]["complete"] is False
    assert "shards_missing_reports:[2]" in py311_nr["incomplete_reasons"]

    p_norep_strict = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(norep_root), "--require-complete"],
        capture_output=True, text=True, timeout=30,
    )
    assert p_norep_strict.returncode == 2


def test_mind_scope_shard0_coverage_rules_and_unexpected_nonzero_shard_refusal(tmp_path: Path) -> None:
    """Actual CI Mind scope runs only on shard 0: 4-shard dir with mind on shard 0 is usable_weights."""
    # 1. Positive control: 4 shards (0..3); only shard 0 has mind-* artifacts, shards 1..3 have tests-* only.
    mind_ok = tmp_path / "mind_ok"
    for idx in range(4):
        _write_synthetic_shard(
            mind_ok / f"ci-shard-py3.12-{idx}",
            python_version="3.12",
            shard_index=idx,
            shard_count=4,
            files=[(f"tests/test_{idx}.py", 0.3)],
            mind_files=[("sandbox/mind/test_join_turn.py", 0.9)] if idx == 0 else None,
            pytest_exit_mind=0 if idx == 0 else None,
        )
    ok_out = tmp_path / "mind_ok.json"
    p_ok = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(mind_ok), "--scope", "mind", "--require-complete", "--json-out", str(ok_out)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_ok.returncode == 0, (p_ok.stdout, p_ok.stderr)
    ok_data = json.loads(ok_out.read_text(encoding="utf-8"))
    assert ok_data["all_versions_usable_weights"] is True
    py312 = ok_data["by_python_version"]["3.12"]
    assert py312["weights_complete"] is True
    assert py312["coverage_status"] == "usable_weights"
    assert py312["shard_coverage"] == {
        "mode": "mind_shard0",
        "scope": "mind",
        "expected_shard_count": 4,
        "expected_shard_indices": [0],
        "observed_shard_indices": [0, 1, 2, 3],
        "reported_shard_indices": [0],
        "missing_shard_indices": [],
        "shards_missing_reports": [],
        "empty_shard_indices": [],
        "non_applicable_shard_indices": [1, 2, 3],
        "complete": True,
    }
    assert py312["files"]["sandbox/mind/test_join_turn.py"]["duration_s"] == pytest.approx(0.9)

    # 2. Missing shard 0 (only shards 1..3 present) -> partial_sample, missing_shard_indices=[0].
    mind_no0 = tmp_path / "mind_no0"
    for idx in (1, 2, 3):
        _write_synthetic_shard(
            mind_no0 / f"ci-shard-py3.12-{idx}",
            python_version="3.12",
            shard_index=idx,
            shard_count=4,
            files=[(f"tests/test_{idx}.py", 0.3)],
        )
    no0_out = tmp_path / "mind_no0.json"
    p_no0 = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(mind_no0), "--scope", "mind", "--json-out", str(no0_out)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_no0.returncode == 0, p_no0.stderr
    no0_data = json.loads(no0_out.read_text(encoding="utf-8"))
    assert no0_data["all_versions_usable_weights"] is False
    assert no0_data["by_python_version"]["3.12"]["weights_complete"] is False
    assert no0_data["by_python_version"]["3.12"]["shard_coverage"]["missing_shard_indices"] == [0]

    # 3. Shard 0 present WITHOUT mind-reports.jsonl -> shards_missing_reports=[0], partial_sample.
    mind_s0_norep = tmp_path / "mind_s0_norep"
    _write_synthetic_shard(
        mind_s0_norep / "ci-shard-py3.12-0",
        python_version="3.12",
        shard_index=0,
        shard_count=4,
        files=[("tests/test_0.py", 0.3)],
    )
    s0_out = tmp_path / "mind_s0_norep.json"
    p_s0 = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(mind_s0_norep), "--scope", "mind", "--json-out", str(s0_out)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_s0.returncode == 0, p_s0.stderr
    s0_data = json.loads(s0_out.read_text(encoding="utf-8"))
    assert s0_data["by_python_version"]["3.12"]["weights_complete"] is False
    assert s0_data["by_python_version"]["3.12"]["shard_coverage"]["shards_missing_reports"] == [0]

    # 4. Unexpected Mind artifact on non-zero shard -> fail closed (ValueError / non-zero CLI exit).
    mind_dup = tmp_path / "mind_dup"
    _write_synthetic_shard(
        mind_dup / "ci-shard-py3.12-2",
        python_version="3.12",
        shard_index=2,
        shard_count=4,
        files=[("tests/test_2.py", 0.3)],
        mind_files=[("sandbox/mind/test_join_turn.py", 0.9)],
        pytest_exit_mind=0,
    )
    with pytest.raises(ValueError, match="unexpected mind artifact"):
        dur.extract_shard_file_durations(mind_dup / "ci-shard-py3.12-2", scope="mind", allow_missing_reports=True)


def test_partial_nodeids_interrupted_run_and_multiplicity_are_rejected_as_usable_weights(tmp_path: Path) -> None:
    """Two collected node IDs in one file with only the first executed (exit 2 or exit 0) must be partial_sample."""
    # 1. Exact Lead counterexample: 2 collected node IDs in tests/test_a.py, only test_a ran, pytest_exit_tests=2.
    repro_root = tmp_path / "partial_nodeids"
    s0 = repro_root / "shard-0"
    s0.mkdir(parents=True)
    (s0 / "meta.json").write_text(
        json.dumps({"workflow": "ci", "shard_index": 0, "shard_count": 1, "python_version": "3.11", "pytest_exit_tests": 2}),
        encoding="utf-8",
    )
    (s0 / "tests-collected.json").write_text(
        json.dumps(["tests/test_a.py::test_a", "tests/test_a.py::test_b"]),
        encoding="utf-8",
    )
    (s0 / "tests-reports.jsonl").write_text(
        "\n".join([
            json.dumps({"duration": 0.1, "nodeid": "tests/test_a.py::test_a", "when": "setup", "outcome": "passed"}),
            json.dumps({"duration": 0.1, "nodeid": "tests/test_a.py::test_a", "when": "call", "outcome": "passed"}),
            json.dumps({"duration": 0.1, "nodeid": "tests/test_a.py::test_a", "when": "teardown", "outcome": "passed"}),
        ]) + "\n",
        encoding="utf-8",
    )

    out_json = tmp_path / "partial_nodeids_out.json"
    p_strict = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(repro_root), "--require-complete", "--json-out", str(out_json)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_strict.returncode == 2
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["all_versions_usable_weights"] is False
    py311 = data["by_python_version"]["3.11"]
    assert py311["weights_complete"] is False
    assert py311["coverage_status"] == "partial_sample"
    assert py311["collected_executions_count"] == 2
    assert py311["complete_executions_count"] == 1
    assert py311["missing_executions_count"] == 1
    assert py311["execution_coverage_ratio"] == 0.5
    assert py311["interrupted_shards"] == [{"shard_label": "ci-py3.11-0", "shard_index": 0, "pytest_exit": 2}]
    f_a = py311["files"]["tests/test_a.py"]
    assert f_a["duration_status"] == "incomplete_execution"
    assert f_a["duration_s"] is None
    assert f_a["partial_duration_s"] == pytest.approx(0.3)
    assert f_a["missing_nodeids"] == ["tests/test_a.py::test_b"]

    # 2. Same partial node-ID case even if pytest_exit_tests == 0 -> still rejected by execution coverage!
    (s0 / "meta.json").write_text(
        json.dumps({"workflow": "ci", "shard_index": 0, "shard_count": 1, "python_version": "3.11", "pytest_exit_tests": 0}),
        encoding="utf-8",
    )
    rec_exit0 = dur.extract_shard_file_durations(s0)
    assert rec_exit0["weights_complete"] is False
    assert rec_exit0["files"]["tests/test_a.py"]["duration_status"] == "incomplete_execution"
    assert rec_exit0["files"]["tests/test_a.py"]["duration_s"] is None

    # 3. Interrupted exit 2 even if collected/executed match -> still not usable_weights.
    (s0 / "meta.json").write_text(
        json.dumps({"workflow": "ci", "shard_index": 0, "shard_count": 1, "python_version": "3.11", "pytest_exit_tests": 2}),
        encoding="utf-8",
    )
    (s0 / "tests-collected.json").write_text(json.dumps(["tests/test_a.py::test_a"]), encoding="utf-8")
    rec_int = dur.extract_shard_file_durations(s0)
    assert rec_int["interrupted_exit"] is True
    assert rec_int["weights_complete"] is False
    assert rec_int["files"]["tests/test_a.py"]["duration_status"] == "measured"
    assert rec_int["files"]["tests/test_a.py"]["duration_s"] == pytest.approx(0.3)

    # 4. Duplicate collected multiplicity (2 collected, 1 executed) -> incomplete_execution.
    (s0 / "meta.json").write_text(
        json.dumps({"workflow": "ci", "shard_index": 0, "shard_count": 1, "python_version": "3.11", "pytest_exit_tests": 0}),
        encoding="utf-8",
    )
    (s0 / "tests-collected.json").write_text(
        json.dumps(["tests/test_a.py::test_a", "tests/test_a.py::test_a"]),
        encoding="utf-8",
    )
    rec_mult = dur.extract_shard_file_durations(s0)
    assert rec_mult["weights_complete"] is False
    assert rec_mult["files"]["tests/test_a.py"]["duration_status"] == "incomplete_execution"
    assert rec_mult["files"]["tests/test_a.py"]["missing_executions"] == 1


def test_truncated_reports_preserve_valid_file_measurements_and_mark_truncated_file_incomplete(tmp_path: Path) -> None:
    """A truncated phase sequence + truncated JSONL line must keep unaffected valid files while failing completeness."""
    root = tmp_path / "trunc"
    s0 = root / "ci-shard-py3.13-0"
    s0.mkdir(parents=True)
    (s0 / "meta.json").write_text(
        json.dumps({"workflow": "tests", "shard_index": 0, "shard_count": 1, "python_version": "3.13", "pytest_exit_tests": 2}),
        encoding="utf-8",
    )
    (s0 / "tests-collected.json").write_text(
        json.dumps(["tests/test_good.py::test_ok", "tests/test_cut.py::test_cut"]),
        encoding="utf-8",
    )
    (s0 / "tests-reports.jsonl").write_text(
        "\n".join([
            json.dumps({"nodeid": "tests/test_good.py::test_ok", "when": "setup", "outcome": "passed", "subtest": False, "duration": 0.1}),
            json.dumps({"nodeid": "tests/test_good.py::test_ok", "when": "call", "outcome": "passed", "subtest": False, "duration": 0.4}),
            json.dumps({"nodeid": "tests/test_good.py::test_ok", "when": "teardown", "outcome": "passed", "subtest": False, "duration": 0.1}),
            json.dumps({"nodeid": "tests/test_cut.py::test_cut", "when": "setup", "outcome": "passed", "subtest": False, "duration": 0.05}),
            json.dumps({"nodeid": "tests/test_cut.py::test_cut", "when": "call", "outcome": "passed", "subtest": False, "duration": 0.3}),
            '{"nodeid": "tests/test_cut.py::test_cut", "when": "tear',
        ]) + "\n",
        encoding="utf-8",
    )

    out_json = tmp_path / "trunc_out.json"
    p_def = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(root), "--json-out", str(out_json)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_def.returncode == 0, p_def.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["all_versions_usable_weights"] is False
    py313 = data["by_python_version"]["3.13"]
    assert py313["weights_complete"] is False
    assert py313["coverage_status"] == "partial_sample"
    assert py313["truncated_or_malformed_report_lines"] == 1
    assert py313["incomplete_phase_executions_count"] == 1
    # Unaffected file keeps its exact valid measurement intact!
    assert py313["files"]["tests/test_good.py"]["duration_status"] == "measured"
    assert py313["files"]["tests/test_good.py"]["duration_s"] == pytest.approx(0.6)
    # Truncated file is explicitly incomplete with partial_duration_s preserved and duration_s=None.
    cut = py313["files"]["tests/test_cut.py"]
    assert cut["duration_status"] == "incomplete_execution"
    assert cut["duration_s"] is None
    assert cut["partial_duration_s"] == pytest.approx(0.35)
    assert cut["incomplete_phase_executions"] == 1


def test_setup_skips_setup_errors_and_subtests_count_as_complete_without_double_counting(tmp_path: Path) -> None:
    """Setup skips and setup errors have no call phase and are complete; native subtests are never double-counted."""
    root = tmp_path / "setup_skips"
    s0 = root / "ci-shard-py3.13-0"
    s0.mkdir(parents=True)
    (s0 / "meta.json").write_text(
        json.dumps({"workflow": "tests", "shard_index": 0, "shard_count": 1, "python_version": "3.13", "pytest_exit_tests": 1}),
        encoding="utf-8",
    )
    (s0 / "tests-collected.json").write_text(
        json.dumps([
            "tests/test_mixed.py::test_setup_skip",
            "tests/test_mixed.py::test_setup_error",
            "tests/test_mixed.py::test_with_subtests",
        ]),
        encoding="utf-8",
    )
    (s0 / "tests-reports.jsonl").write_text(
        "\n".join([
            # Setup skip: setup + teardown only (no call phase) -> complete!
            json.dumps({"nodeid": "tests/test_mixed.py::test_setup_skip", "when": "setup", "outcome": "skipped", "subtest": False, "duration": 0.02}),
            json.dumps({"nodeid": "tests/test_mixed.py::test_setup_skip", "when": "teardown", "outcome": "passed", "subtest": False, "duration": 0.01}),
            # Setup error: setup + teardown only (no call phase) -> complete!
            json.dumps({"nodeid": "tests/test_mixed.py::test_setup_error", "when": "setup", "outcome": "failed", "subtest": False, "duration": 0.04}),
            json.dumps({"nodeid": "tests/test_mixed.py::test_setup_error", "when": "teardown", "outcome": "passed", "subtest": False, "duration": 0.01}),
            # Passing test with 2 native SubtestReports -> excluded from duration sum!
            json.dumps({"nodeid": "tests/test_mixed.py::test_with_subtests", "when": "setup", "outcome": "passed", "subtest": False, "duration": 0.05}),
            json.dumps({"nodeid": "tests/test_mixed.py::test_with_subtests", "when": "call", "outcome": "passed", "subtest": True, "duration": 0.4}),
            json.dumps({"nodeid": "tests/test_mixed.py::test_with_subtests", "when": "call", "outcome": "skipped", "subtest": True, "duration": 0.4}),
            json.dumps({"nodeid": "tests/test_mixed.py::test_with_subtests", "when": "call", "outcome": "passed", "subtest": False, "duration": 0.9}),
            json.dumps({"nodeid": "tests/test_mixed.py::test_with_subtests", "when": "teardown", "outcome": "passed", "subtest": False, "duration": 0.02}),
        ]) + "\n",
        encoding="utf-8",
    )

    out_json = tmp_path / "setup_skips_out.json"
    p_ok = subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tools" / "ci_shard_durations.py"),
         "extract-shards", "--artifacts-root", str(root), "--require-complete", "--json-out", str(out_json)],
        capture_output=True, text=True, timeout=30,
    )
    assert p_ok.returncode == 0, (p_ok.stdout, p_ok.stderr)
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["all_versions_usable_weights"] is True
    py313 = data["by_python_version"]["3.13"]
    assert py313["weights_complete"] is True
    assert py313["coverage_status"] == "usable_weights"
    assert py313["collected_executions_count"] == 3
    assert py313["complete_executions_count"] == 3
    assert py313["incomplete_phase_executions_count"] == 0
    assert py313["subtest_reports_excluded"] == 2
    mixed = py313["files"]["tests/test_mixed.py"]
    assert mixed["duration_status"] == "measured"
    # 0.02 + 0.01 + 0.04 + 0.01 + 0.05 + 0.9 + 0.02 = 1.05 (two 0.4s subtests excluded!)
    assert mixed["duration_s"] == pytest.approx(1.05)
    assert mixed["subtest_outcomes"] == {"passed": 1, "skipped": 1}
