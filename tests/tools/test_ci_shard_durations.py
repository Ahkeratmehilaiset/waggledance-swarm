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
    assert rec_py7["weights_complete"] is True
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
            json.dumps({"nodeid": "tests/test_shared.py::test_one", "when": "call", "outcome": "passed", "subtest": False, "duration": dur_val}) + "\n",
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

    # Duplicate file within one Python version must fail closed.
    rec_311 = dur.extract_shard_file_durations(root / "shard-py3.11-0")
    with pytest.raises(ValueError, match="duplicate file"):
        dur.merge_python_version_durations([rec_311, rec_311])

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
