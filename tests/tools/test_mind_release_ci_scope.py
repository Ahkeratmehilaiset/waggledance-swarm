"""The bounded Mind release is executed AND collected, never all of sandbox.

Only parse workflow text here: no Mind import, dataset discovery or CLI launch.
The final composition supplies the ten explicitly admitted synthetic test files.
"""
import ast
from copy import deepcopy
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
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
SHARD_RUN_TARGETS = (
    ("ci.yml", "test-shard-311", "Run sharded tests", ["-q", "--tb=short", "-p", "no:warnings", "-p", "wd_shard_plugin"]),
    ("ci.yml", "test-shard-312", "Run sharded tests", ["-q", "--tb=short", "-p", "no:warnings", "-p", "wd_shard_plugin"]),
    ("tests.yml", "unified-shard", "Run sharded pytest", ["-v", "--tb=short", "-p", "wd_shard_plugin"]),
)
COLLECTION_TARGETS = (
    ("ci.yml", "test-py311"),
    ("ci.yml", "test-py312"),
    ("tests.yml", "test-py313"),
)
VERIFY_TARGETS = (
    ("ci.yml", "test-py311"),
    ("ci.yml", "test-py312"),
    ("tests.yml", "unified"),
    ("tests.yml", "test-py313"),
)


def _workflow(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def _step(workflow, job, name):
    matches = [s for s in workflow["jobs"][job]["steps"] if s.get("name") == name]
    assert len(matches) == 1
    return matches[0]


def _extract_heredoc_python(run_text):
    match = re.search(r"<<'EOF'\n(.*)\nEOF\s*$", run_text, re.DOTALL)
    assert match, "expected inline Python heredoc"
    return match.group(1)


def _extract_mind_tests_const(py_source):
    tree = ast.parse(py_source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "MIND_TESTS":
                    return ast.literal_eval(node.value)
    raise AssertionError("MIND_TESTS constant missing from workflow Python script")


def _assert_runs(workflow, job, name, expected_options):
    step = _step(workflow, job, name)
    assert set(step) == {"name", "run"}, "a conditional/optional run is not scope coverage"
    py_source = _extract_heredoc_python(step["run"])
    mind_const = _extract_mind_tests_const(py_source)
    assert tuple(mind_const) == MIND_TESTS, "exact ten finite Mind test files must be pinned"
    assert "@pytest.hookimpl(trylast=True)" in py_source
    assert "planner.plan_shards(" in py_source
    assert 'WEIGHTS_REL_PATH = ".github/ci/ci_shard_weights.data"' in py_source
    opt_literal = ", ".join(f'"{o}"' for o in expected_options)
    assert f'[sys.executable, "-m", "pytest", "tests/", {opt_literal}]' in py_source, "sharded full-suite run must use sys.executable -m pytest"
    assert f'[sys.executable, "-m", "pytest", *MIND_TESTS, {opt_literal}]' in py_source, "console entrypoint loses repo imports"
    assert "if shard_index == 0:" in py_source, "Mind suite must run exactly once on shard 0"
    assert "worst = tests_proc.returncode if tests_proc.returncode != 0 else (mind_exit or 0)" in py_source


def _assert_verify_mind_parity(workflow, job):
    step = _step(workflow, job, "Verify sharded pytest parity and results")
    assert set(step) == {"name", "run"}
    py_source = _extract_heredoc_python(step["run"])
    assert tuple(_extract_mind_tests_const(py_source)) == MIND_TESTS
    assert 'fresh_mind = collect_exact(MIND_TESTS, "fresh-mind.json")' in py_source
    assert "if mind_collected != fresh_mind or mind_executed != fresh_mind:" in py_source


def _assert_collection(workflow, job="test-py311"):
    text = _step(workflow, job, "Check test count")["run"]
    match = re.search(r'if ! OUT=\$\((pytest [^\n]+) 2>/dev/null\); then', text)
    assert match, "failed collection must still refuse"
    assert shlex.split(match.group(1)) == ["pytest", "tests/", "--collect-only", "-q"]
    mind = re.search(r'if ! MIND_OUT=\$\((python -m pytest [^\n]+) 2>/dev/null\); then', text)
    assert mind, "the separate Mind collection must also refuse failure"
    assert shlex.split(mind.group(1)) == ["python", "-m", "pytest", *MIND_TESTS, "--collect-only", "-q"]
    assert '"$COUNT" -ge 4200' in text, "never lower the existing full-suite floor"
    assert '"$SUMMARIES" != "1"' in text, "retain the exact-one-summary guard"


@pytest.mark.parametrize("filename,job,name,options", SHARD_RUN_TARGETS)
def test_sharded_jobs_execute_full_suite_and_exact_finite_mind_scope(filename, job, name, options):
    _assert_runs(_workflow(filename), job, name, options)


@pytest.mark.parametrize("filename,job", VERIFY_TARGETS)
def test_aggregators_verify_exact_finite_mind_parity(filename, job):
    _assert_verify_mind_parity(_workflow(filename), job)


@pytest.mark.parametrize("filename,job", COLLECTION_TARGETS)
def test_collection_covers_the_same_finite_scope_and_preserves_count_guards(filename, job):
    _assert_collection(_workflow(filename), job)


def _assert_mind_entrypoint(workflow, job, step_name):
    # CI ffa21 passed tests/ but the separate console pytest could not import tools.
    # Both execution and collection must keep the repository on sys.path without a global env override.
    text = _step(workflow, job, step_name)["run"]
    if step_name in ("Run sharded tests", "Run sharded pytest"):
        py_source = _extract_heredoc_python(text)
        assert '[sys.executable, "-m", "pytest", *MIND_TESTS,' in py_source, "console entrypoint loses repo imports"
    else:
        match = re.search(r'if ! MIND_OUT=\$\(([^;\n]+) 2>/dev/null\); then', text)
        assert match
        command = match.group(1)
        assert shlex.split(command)[:3] == ["python", "-m", "pytest"], "console entrypoint loses repo imports"


@pytest.mark.parametrize("filename,job,step_name", [
    ("ci.yml", "test-shard-311", "Run sharded tests"),
    ("ci.yml", "test-shard-312", "Run sharded tests"),
    ("tests.yml", "unified-shard", "Run sharded pytest"),
    ("ci.yml", "test-py311", "Check test count"),
    ("ci.yml", "test-py312", "Check test count"),
    ("tests.yml", "test-py313", "Check test count"),
])
def test_mind_uses_repository_aware_module_entrypoint(filename, job, step_name):
    _assert_mind_entrypoint(_workflow(filename), job, step_name)


@pytest.mark.parametrize("filename,job,step_name,old,new", [
    ("ci.yml", "test-shard-311", "Run sharded tests",
     '[sys.executable, "-m", "pytest", *MIND_TESTS,', '["pytest", *MIND_TESTS,'),
    ("ci.yml", "test-py311", "Check test count",
     "python -m pytest sandbox/mind/", "pytest sandbox/mind/"),
    ("tests.yml", "test-py313", "Check test count",
     "python -m pytest sandbox/mind/", "pytest sandbox/mind/"),
])
def test_mutant_console_mind_entrypoint_is_killed_with_positive_control(filename, job, step_name, old, new):
    workflow = _workflow(filename)
    _assert_mind_entrypoint(workflow, job, step_name)
    mutant = deepcopy(workflow)
    step = _step(mutant, job, step_name)
    original = step["run"]
    step["run"] = original.replace(old, new)
    assert step["run"] != original
    # MUTANT_CONSOLE_MIND_RUN and MUTANT_CONSOLE_MIND_COLLECTION keep all paths/options, lose repo imports.
    with pytest.raises(AssertionError, match="console entrypoint"):
        _assert_mind_entrypoint(mutant, job, step_name)


@pytest.mark.parametrize("filename,job,name,options", SHARD_RUN_TARGETS)
def test_mutant_drop_mind_run_is_killed(filename, job, name, options):
    mutant = deepcopy(_workflow(filename))
    step = _step(mutant, job, name)
    step["run"] = step["run"].replace("if shard_index == 0:", "if False:")  # MUTANT_DROP_MIND_RUN
    with pytest.raises(AssertionError, match="shard 0"):
        _assert_runs(mutant, job, name, options)


@pytest.mark.parametrize("filename,job", COLLECTION_TARGETS)
def test_mutant_drop_mind_collection_is_killed(filename, job):
    mutant = deepcopy(_workflow(filename))
    step = _step(mutant, job, "Check test count")
    step["run"] = step["run"].replace("pytest " + " ".join(MIND_TESTS), "pytest tests/")
    # MUTANT_DROP_MIND_COLLECTION: all existing tests remain, only Mind disappears.
    with pytest.raises(AssertionError):
        _assert_collection(mutant, job)


@pytest.mark.parametrize("filename,job", COLLECTION_TARGETS)
def test_mutant_whole_sandbox_collection_is_killed(filename, job):
    mutant = deepcopy(_workflow(filename))
    step = _step(mutant, job, "Check test count")
    step["run"] = step["run"].replace(" ".join(MIND_TESTS), "sandbox/")
    # MUTANT_RECURSIVE_SANDBOX: deferred/private modules are not admitted.
    with pytest.raises(AssertionError):
        _assert_collection(mutant, job)


def test_scope_contains_only_ten_unique_explicit_python_test_files():
    assert len(MIND_TESTS) == len(set(MIND_TESTS)) == 10
    assert all(p.startswith("sandbox/mind/") and Path(p).name.startswith("test_")
               and p.endswith(".py") and ".." not in Path(p).parts for p in MIND_TESTS)
    assert not any("remember" in p or "learn" in p or "run_" in Path(p).name for p in MIND_TESTS)


def _bash():
    if sys.platform == "win32":
        done = subprocess.run(["git", "--exec-path"], capture_output=True, text=True,
                              check=True, timeout=10)
        path = Path(done.stdout.strip()).parents[2] / "bin/bash.exe"
        assert path.is_file(), "Git Bash is required; do not fall back to WSL"
        return str(path)
    path = shutil.which("bash")
    assert path, "bash is required to exercise the actual workflow run block"
    return path


def _run_block(tmp_path, text, exit_code=0, full_count=4200, mind_count=10,
               mind_exit_code=None, mind_summary=None):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    # Synthetic argv recorder only: no Python/Mind module is executed or imported.
    fake = ('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$MIND_CI_TEST_TRACE"\n'
            'COUNT=0; HAS_MIND=0\nfor ARG in "$@"; do\n'
            '  case "$ARG" in tests/) COUNT=$((COUNT + MIND_CI_TEST_FULL_COUNT));; '
            'sandbox/mind/*) HAS_MIND=1;; esac\ndone\n'
            'if [ "$HAS_MIND" = 1 ]; then COUNT=$((COUNT + MIND_CI_TEST_MIND_COUNT)); fi\n'
            'if [ "$HAS_MIND" = 1 ] && [ "$MIND_CI_TEST_CUSTOM_OUT" = 1 ]; then\n'
            '  printf "%s" "$MIND_CI_TEST_MIND_OUT"\n'
            'else printf "%s tests collected in 1.00s\\n" "$COUNT"; fi\n'
            'if [ "$HAS_MIND" = 1 ]; then exit "$MIND_CI_TEST_MIND_EXIT"; fi\n'
            'exit "$MIND_CI_TEST_EXIT"\n')
    for name in ("pytest", "python"):
        tool = fake_bin / name
        tool.write_bytes(fake.encode("utf-8"))
        tool.chmod(0o755)
    script = tmp_path / "step.sh"
    script.write_bytes(text.encode("utf-8"))
    trace = tmp_path / "argv.txt"
    # No inherited provider credentials, bridge state or peer runtime pins needed.
    safe_keys = {"path", "systemroot", "windir", "systemdrive", "pathext", "comspec", "temp", "tmp"}
    env = {k: v for k, v in os.environ.items() if k.lower() in safe_keys}
    env["PATH"] = str(fake_bin) + os.pathsep + os.environ.get("PATH", "")
    env["MIND_CI_TEST_TRACE"] = str(trace)
    env["MIND_CI_TEST_EXIT"] = str(exit_code)
    env["MIND_CI_TEST_FULL_COUNT"] = str(full_count)
    env["MIND_CI_TEST_MIND_COUNT"] = str(mind_count)
    env["MIND_CI_TEST_MIND_EXIT"] = str(exit_code if mind_exit_code is None else mind_exit_code)
    env["MIND_CI_TEST_CUSTOM_OUT"] = "0" if mind_summary is None else "1"
    env["MIND_CI_TEST_MIND_OUT"] = "" if mind_summary is None else mind_summary
    done = subprocess.run([_bash(), "-e", script.name], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=30)
    calls = [shlex.split(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    return done, calls


@pytest.mark.parametrize("filename,job", COLLECTION_TARGETS)
def test_native_bash_collection_passes_the_same_ten_paths(tmp_path, filename, job):
    done, calls = _run_block(tmp_path, _step(_workflow(filename), job, "Check test count")["run"])
    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == [["tests/", "--collect-only", "-q"], ["-m", "pytest", *MIND_TESTS, "--collect-only", "-q"]]


def test_mind_count_cannot_mask_a_full_suite_drop_below_the_existing_floor(tmp_path):
    done, calls = _run_block(tmp_path, _step(_workflow("ci.yml"), "test-py311", "Check test count")["run"],
                             full_count=4199, mind_count=1000)
    assert done.returncode != 0, "Mind tests must not inflate the original tests/ floor"
    assert "dropped below 4200" in done.stdout
    assert calls == [["tests/", "--collect-only", "-q"]]


def test_native_mind_collection_failure_is_not_swallowed(tmp_path):
    done, calls = _run_block(tmp_path, _step(_workflow("ci.yml"), "test-py311", "Check test count")["run"],
                             mind_exit_code=7)
    assert done.returncode != 0
    assert "Mind test collection failed" in done.stdout
    assert len(calls) == 2


@pytest.mark.parametrize("summary", ["", "no tests collected\n", "0 tests collected in 1.00s\n",
    "10 tests collected in 1.00s trailing\n", "10 tests collected in 1.00s\n20 tests collected in 1.00s\n"])
def test_native_mind_collection_requires_one_positive_unambiguous_summary(tmp_path, summary):
    done, calls = _run_block(tmp_path, _step(_workflow("ci.yml"), "test-py311", "Check test count")["run"],
                             mind_summary=summary)
    assert done.returncode != 0, done.stdout + done.stderr
    assert len(calls) == 2


def test_mutant_combined_collection_can_mask_the_old_floor_and_is_killed(tmp_path):
    mutant = deepcopy(_workflow("ci.yml"))
    step = _step(mutant, "test-py311", "Check test count")
    step["run"] = step["run"].replace("pytest tests/ --collect-only",
        "pytest tests/ " + " ".join(MIND_TESTS) + " --collect-only")
    # MUTANT_COMBINED_COLLECTION_FLOOR: 4199 full + 1000 Mind looks like 5199.
    done, _ = _run_block(tmp_path, step["run"], full_count=4199, mind_count=1000)
    assert done.returncode == 0 and "Test count: 5199" in done.stdout
    with pytest.raises(AssertionError):
        _assert_collection(mutant, "test-py311")
