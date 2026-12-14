"""Draft pull requests take a cheap fast path; ready heads keep the full gate.

Contract under test (.github/workflows/ci.yml and tests.yml):

* Draft pull request heads skip the three full 4-shard matrices and run only
  the ``draft fast path`` job: the fail-safe affected-test selector on the
  pull request merge diff, the selected test files, and light checks. A broad
  or unknown change is reported as a deferred full suite, never run as an
  implicit full suite on the draft.
* The four shard-backed required checks are never a skipped green on a draft:
  their upstream gate fails red and names the deferral.
* ``ready_for_review`` is a pull request trigger, so marking a draft ready
  runs the full gate on the same head without a new push. Push, dispatch and
  every non-draft pull request head run the full shards.

The job conditions are evaluated with a small evaluator for the GitHub
expression subset they use; the gate and selection steps are executed
verbatim under bash.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
REQUIRED = {"unified", "test (3.11)", "test (3.12)", "test (3.13)", "security-scan", "lock-resolver-check"}
SHARD_JOBS = [("ci.yml", "test-shard-311"), ("ci.yml", "test-shard-312"), ("tests.yml", "unified-shard")]
AGGREGATORS = [
    ("ci.yml", "test-py311", "test-shard-311"),
    ("ci.yml", "test-py312", "test-shard-312"),
    ("tests.yml", "unified", "unified-shard"),
    ("tests.yml", "test-py313", "unified-shard"),
]
DRAFT_JOB = ("ci.yml", "draft-fast-path")
SELECT_STEP = "Select affected tests"
CHEAP_STEP = "Cheap checks"
INSTALL_STEP = "Install dependencies"
RUN_STEP = "Run selected tests"
NARROW_ONLY = "${{ steps.select.outputs.mode == 'narrow' }}"

# (label, event_name, pull_request payload or None)
CONTEXTS = [
    ("push", "push", None),
    ("workflow_dispatch", "workflow_dispatch", None),
    ("pr_opened_ready", "pull_request", {"draft": False}),
    ("pr_synchronize_ready", "pull_request", {"draft": False}),
    ("pr_ready_for_review", "pull_request", {"draft": False}),
    ("pr_opened_draft", "pull_request", {"draft": True}),
    ("pr_synchronize_draft", "pull_request", {"draft": True}),
    ("pr_reopened_draft", "pull_request", {"draft": True}),
]


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOW_DIR / name).read_text(encoding="utf-8"))


def _job(name: str, job_id: str) -> dict:
    return _workflow(name)["jobs"][job_id]


def _step(job: dict, step_name: str) -> dict:
    steps = [s for s in job["steps"] if s.get("name") == step_name]
    assert len(steps) == 1, step_name
    return steps[0]


# --- GitHub expression subset: literals, property paths, !, ==, !=, &&, || ---
_TOKEN = re.compile(r"\s*(\|\||&&|==|!=|!|\(|\)|'[^']*'|[A-Za-z_][A-Za-z0-9_.\-]*)")


def _evaluate(expression: str, context: dict):
    text = expression.strip()
    assert text.startswith("${{") and text.endswith("}}"), expression
    body = text[3:-2]
    tokens, pos = [], 0
    while pos < len(body):
        match = _TOKEN.match(body, pos)
        if not match or not match.group(1):
            if body[pos:].strip() == "":
                break
            raise AssertionError(f"unsupported expression syntax at {body[pos:]!r}")
        tokens.append(match.group(1))
        pos = match.end()

    def lookup(path):
        if path == "true":
            return True
        if path == "false":
            return False
        if path == "null":
            return None
        value = context
        for part in path.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value

    def truthy(value):
        return value not in (None, False, "", 0)

    def parse_or(i):
        left, i = parse_and(i)
        while i < len(tokens) and tokens[i] == "||":
            right, i = parse_and(i + 1)
            left = left if truthy(left) else right
        return left, i

    def parse_and(i):
        left, i = parse_eq(i)
        while i < len(tokens) and tokens[i] == "&&":
            right, i = parse_eq(i + 1)
            left = right if truthy(left) else left
        return left, i

    def parse_eq(i):
        left, i = parse_unary(i)
        while i < len(tokens) and tokens[i] in ("==", "!="):
            op = tokens[i]
            right, i = parse_unary(i + 1)
            if isinstance(left, str) and isinstance(right, str):
                left, right = left.casefold(), right.casefold()  # GitHub compares strings ignoring case
            left = (left == right) if op == "==" else (left != right)
        return left, i

    def parse_unary(i):
        if tokens[i] == "!":
            value, i = parse_unary(i + 1)
            return (not truthy(value)), i
        if tokens[i] == "(":
            value, i = parse_or(i + 1)
            assert tokens[i] == ")"
            return value, i + 1
        token = tokens[i]
        if token.startswith("'"):
            return token[1:-1], i + 1
        return lookup(token), i + 1

    value, end = parse_or(0)
    assert end == len(tokens), expression
    return value


def _context(event_name, pull_request):
    github = {"event_name": event_name, "event": {}}
    if pull_request is not None:
        github["event"]["pull_request"] = dict(pull_request, number=7)
    return {"github": github}


def _runs(job: dict, ctx: dict) -> bool:
    condition = job.get("if")
    if condition is None:
        return True
    if condition == "${{ always() }}":
        return True
    return bool(_evaluate(condition, ctx))


@pytest.mark.parametrize("label,event_name,pr", CONTEXTS, ids=[c[0] for c in CONTEXTS])
def test_full_shards_skip_only_on_draft_pull_requests(label, event_name, pr):
    ctx = _context(event_name, pr)
    is_draft = bool(pr and pr["draft"])
    for name, job_id in SHARD_JOBS:
        assert _runs(_job(name, job_id), ctx) is (not is_draft), (label, name, job_id)


@pytest.mark.parametrize("label,event_name,pr", CONTEXTS, ids=[c[0] for c in CONTEXTS])
def test_draft_fast_path_runs_exactly_when_the_full_shards_do_not(label, event_name, pr):
    ctx = _context(event_name, pr)
    draft_runs = _runs(_job(*DRAFT_JOB), ctx)
    shard_runs = {_runs(_job(name, job_id), ctx) for name, job_id in SHARD_JOBS}
    assert len(shard_runs) == 1, label
    assert draft_runs is (not shard_runs.pop()), label


def test_a_missing_draft_flag_runs_the_full_shards_and_not_the_fast_path():
    ctx = _context("pull_request", {})
    for name, job_id in SHARD_JOBS:
        assert _runs(_job(name, job_id), ctx)
    assert not _runs(_job(*DRAFT_JOB), ctx)


@pytest.mark.parametrize("name", ["ci.yml", "tests.yml"])
def test_marking_a_draft_ready_triggers_the_full_gate(name):
    pull_request = _workflow(name)[True]["pull_request"]  # YAML 1.1: on -> True
    assert "ready_for_review" in pull_request["types"]
    assert {"opened", "synchronize", "reopened"} <= set(pull_request["types"])
    assert "paths" not in pull_request and "paths-ignore" not in pull_request


def test_required_names_are_unchanged_and_the_fast_path_is_not_one_of_them():
    emitted = set()
    for name in ("ci.yml", "tests.yml"):
        for job_id, job in _workflow(name)["jobs"].items():
            emitted.add(job.get("name", job_id))
    assert REQUIRED <= emitted
    assert _job(*DRAFT_JOB)["name"] == "draft fast path"
    assert "draft fast path" not in REQUIRED


def test_required_light_checks_still_run_on_drafts():
    ctx = _context("pull_request", {"draft": True})
    assert _runs(_job("ci.yml", "security-scan"), ctx)
    assert _runs(_job("tests.yml", "lock-resolver-check"), ctx)


def test_the_fast_path_gets_no_new_permissions_or_secrets():
    for name in ("ci.yml", "tests.yml"):
        workflow = _workflow(name)
        assert "permissions" not in workflow
        assert "pull_request_target" not in workflow[True]
    job = _job(*DRAFT_JOB)
    assert "permissions" not in job and "continue-on-error" not in job and "env" not in job
    text = yaml.safe_dump(job)
    assert "secrets." not in text and "GITHUB_TOKEN" not in text
    for step in job["steps"]:
        assert "continue-on-error" not in step and "env" not in step
        if step.get("name") in (INSTALL_STEP, RUN_STEP):
            assert step["if"] == NARROW_ONLY
        else:
            assert "if" not in step


# --- verbatim bash execution -------------------------------------------------

def _bash() -> str:
    if sys.platform == "win32":
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, check=True).stdout
        candidate = Path(exec_path.strip()).parents[2] / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
        pytest.fail(f"Git Bash not found at {candidate}")
    found = shutil.which("bash")
    if not found:
        pytest.fail("bash is required to run the CI step scripts")
    return found


def _render(script: str, values: dict) -> str:
    for expression, value in values.items():
        script = script.replace("${{ " + expression + " }}", value)
    assert "${{" not in script, script
    return script


@pytest.mark.parametrize("name,job_id,shard_job", AGGREGATORS)
@pytest.mark.parametrize("event_name,draft,result,ok,deferred", [
    ("pull_request", "true", "skipped", False, True),
    ("pull_request", "false", "skipped", False, False),
    ("pull_request", "false", "success", True, False),
    ("pull_request", "true", "failure", False, False),
    ("pull_request", "false", "cancelled", False, False),
    ("push", "", "skipped", False, False),
    ("push", "", "success", True, False),
])
def test_required_gates_fail_red_on_drafts_and_name_the_deferral(
    tmp_path, name, job_id, shard_job, event_name, draft, result, ok, deferred
):
    gate = _job(name, job_id)["steps"][0]
    assert gate["name"] == "Require upstream shards succeeded"
    script = _render(gate["run"], {
        f"needs.{shard_job}.result": result,
        "github.event_name": event_name,
        "github.event.pull_request.draft": draft,
    })
    proc = subprocess.run([_bash(), "-e"], input=script, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    if not ok:
        assert f"result={result}" in proc.stdout
    assert ("Full suite deferred: draft pull request" in proc.stdout) is deferred, proc.stdout


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=ci-fixture", "-c", "user.email=ci-fixture@example.invalid",
         "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _fixture_repo(tmp_path: Path, branch_files: dict, *, merge: bool = True) -> Path:
    """Base with a passing affected test and a failing unrelated test; HEAD = PR merge commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "checkout", "-q", "-b", "base")
    (repo / "tools").mkdir()
    shutil.copyfile(ROOT / "tools" / "select_affected_tests.py", repo / "tools" / "select_affected_tests.py")
    _write(repo, "waggledance/widget.py", "VALUE = 1\n")
    _write(repo, "tests/test_widget.py", "from waggledance.widget import VALUE\n\ndef test_value():\n    assert VALUE == 1\n")
    _write(repo, "tests/test_unrelated.py", "def test_never_run_on_the_fast_path():\n    raise AssertionError('UNRELATED TEST RAN')\n")
    _write(repo, "pytest.ini", "[pytest]\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "pr")
    for rel, text in branch_files.items():
        _write(repo, rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pr change")
    if merge:
        _git(repo, "checkout", "-q", "base")
        _write(repo, "docs/base-moved.md", "base advanced\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base advanced")
        _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pr into base", "pr")
    return repo


def _write_shim(tmp_path: Path) -> Path:
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir(exist_ok=True)
    shim = shim_dir / "python"
    shim.write_text(f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8", newline="\n")
    shim.chmod(0o755)
    return shim_dir


def _run_step(tmp_path: Path, repo: Path, step_name: str, *, poison_pytest: bool = False):
    """Run one verbatim draft fast path step under bash with the runner files GitHub provides."""
    shim_dir = _write_shim(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GITHUB_", "RUNNER_"))}
    env["PATH"] = str(shim_dir) + os.pathsep + env.get("PATH", "")
    env["GITHUB_OUTPUT"] = str(tmp_path / "github-output.txt")
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    env["RUNNER_TEMP"] = str(runner_temp)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    python_path = [str(repo)]
    if poison_pytest:
        # Any import of pytest (collection or a test run) leaves a marker file.
        poison = tmp_path / "poison"
        poison.mkdir(exist_ok=True)
        (poison / "pytest.py").write_text(
            "import pathlib\n"
            f"pathlib.Path({str(tmp_path / 'PYTEST_IMPORTED')!r}).write_text('x')\n"
            "raise SystemExit('pytest must not be imported on this path')\n",
            encoding="utf-8",
        )
        python_path.insert(0, str(poison))
    env["PYTHONPATH"] = os.pathsep.join(python_path)
    script = _step(_job(*DRAFT_JOB), step_name)["run"]
    assert "${{" not in script
    if sys.platform == "win32":
        bash_path = "/" + str(shim_dir)[0].lower() + str(shim_dir)[2:].replace("\\", "/")
        script = f'export PATH="{bash_path}:$PATH"\n' + script
    return subprocess.run([_bash(), "-e"], input=script, cwd=repo, env=env, capture_output=True, text=True, timeout=300)


def _mode(tmp_path: Path):
    path = tmp_path / "github-output.txt"
    if not path.exists():
        return None
    modes = [line.split("=", 1)[1] for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("mode=")]
    assert len(modes) <= 1, modes
    return modes[0] if modes else None


def _gated_steps_run(mode) -> bool:
    ctx = {"steps": {"select": {"outputs": {"mode": mode} if mode is not None else {}}}}
    job = _job(*DRAFT_JOB)
    results = {_evaluate(_step(job, name)["if"], ctx) for name in (INSTALL_STEP, RUN_STEP)}
    assert len(results) == 1
    return bool(results.pop())


def _simulate_job(tmp_path: Path, repo: Path, *, poison_pytest: bool = False):
    """Select, cheap checks, then install/run only when GitHub would evaluate the narrow condition true."""
    select = _run_step(tmp_path, repo, SELECT_STEP, poison_pytest=poison_pytest)
    out = select.stdout + select.stderr
    if select.returncode != 0:
        return select.returncode, out, None
    cheap = _run_step(tmp_path, repo, CHEAP_STEP, poison_pytest=poison_pytest)
    out += cheap.stdout + cheap.stderr
    if cheap.returncode != 0:
        return cheap.returncode, out, _mode(tmp_path)
    mode = _mode(tmp_path)
    if _gated_steps_run(mode):
        run = _run_step(tmp_path, repo, RUN_STEP)
        out += run.stdout + run.stderr
        return run.returncode, out, mode
    return 0, out, mode


def _summary(tmp_path: Path) -> str:
    path = tmp_path / "summary.md"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_the_fast_path_selects_before_any_install_or_collection():
    job = _job(*DRAFT_JOB)
    names = [s.get("name") or s.get("uses") for s in job["steps"]]
    assert names == ["actions/checkout@v7", "Set up Python 3.13", SELECT_STEP, CHEAP_STEP, INSTALL_STEP, RUN_STEP]
    assert _step(job, SELECT_STEP)["id"] == "select"
    text = yaml.safe_dump(job)
    assert "--collect-only" not in text and "pytest tests/" not in text
    assert "pytest" not in _step(job, SELECT_STEP)["run"] and "pytest" not in _step(job, CHEAP_STEP)["run"]
    assert "pip install" not in _step(job, SELECT_STEP)["run"] + _step(job, CHEAP_STEP)["run"]
    cheap = _step(job, CHEAP_STEP)["run"]
    assert "safe_eval" in cheap and "core/symbolic_solver.py" in cheap


@pytest.mark.parametrize("mode,expected", [("narrow", True), ("deferred", False), ("", False), (None, False)])
def test_install_and_test_run_happen_only_for_a_narrow_selection(mode, expected):
    assert _gated_steps_run(mode) is expected


def _copy_cheap_check_sources(repo: Path) -> None:
    for rel in ("core/__init__.py", "core/safe_eval.py", "core/symbolic_solver.py"):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, target)


def test_a_narrow_change_runs_only_the_selected_tests(tmp_path):
    repo = _fixture_repo(tmp_path, {"waggledance/widget.py": "VALUE = 1  # touched\n"})
    _copy_cheap_check_sources(repo)
    code, out, mode = _simulate_job(tmp_path, repo)
    assert code == 0, out
    assert mode == "narrow"
    assert "AFFECTED ONLY: 1 test files" in out and "tests/test_widget.py" in out
    assert "1 passed" in out and "Security OK" in out
    assert "UNRELATED TEST RAN" not in out and "test_unrelated" not in out
    assert "docs/base-moved.md" not in out  # the diff is against the merge base parent only
    assert json.loads((tmp_path / "runner-temp" / "draft-selection.json").read_text(encoding="utf-8")) == ["tests/test_widget.py"]
    assert "affected tests only" in _summary(tmp_path)


def test_a_failing_selected_test_fails_the_fast_path(tmp_path):
    repo = _fixture_repo(tmp_path, {"waggledance/widget.py": "VALUE = 2\n"})
    _copy_cheap_check_sources(repo)
    code, out, mode = _simulate_job(tmp_path, repo)
    assert code != 0, out
    assert mode == "narrow" and "1 failed" in out


@pytest.mark.parametrize("branch_files,reason", [
    ({"conftest.py": "\n"}, "broad-impact file changed: conftest.py"),
    ({"requirements-ci.txt": "pytest\n"}, "broad-impact file changed: requirements-ci.txt"),
    ({".github/workflows/ci.yml": "name: x\n"}, "unmapped changed file: .github/workflows/ci.yml"),
    ({"waggledance/orphan.py": "X = 1\n"}, "no affected test found for source: waggledance/orphan.py"),
])
def test_broad_or_unknown_changes_defer_without_install_or_collection(tmp_path, branch_files, reason):
    repo = _fixture_repo(tmp_path, branch_files)
    _copy_cheap_check_sources(repo)
    code, out, mode = _simulate_job(tmp_path, repo, poison_pytest=True)
    assert code == 0, out
    assert mode == "deferred"
    assert f"FULL SUITE DEFERRED: {reason}" in out and "Security OK" in out
    assert not (tmp_path / "PYTEST_IMPORTED").exists(), "pytest was imported on the deferred path"
    assert not (tmp_path / "runner-temp" / "draft-selection.json").exists()
    assert "UNRELATED TEST RAN" not in out and "AFFECTED ONLY" not in out
    summary = _summary(tmp_path)
    assert "full suite deferred" in summary and reason in summary


def test_a_non_merge_head_defers_instead_of_guessing_the_diff(tmp_path):
    repo = _fixture_repo(tmp_path, {"waggledance/widget.py": "VALUE = 1  # touched\n"}, merge=False)
    _copy_cheap_check_sources(repo)
    code, out, mode = _simulate_job(tmp_path, repo, poison_pytest=True)
    assert code == 0, out
    assert mode == "deferred"
    assert "FULL SUITE DEFERRED: HEAD is not a two-parent pull request merge commit (1 parents)" in out
    assert not (tmp_path / "PYTEST_IMPORTED").exists()


@pytest.mark.parametrize("bad_tests", [
    ["../outside.py"],
    ["tests/../tests/test_widget.py"],
    ["/etc/passwd"],
    ["tests\\test_widget.py"],
    ["tests/test_widget.py", "tests/test_widget.py"],
    ["tests/helpers.py"],
    ["tests/test_missing.py"],
    ["tests"],
    [],
    "tests/test_widget.py",
    [7],
])
def test_a_malformed_narrow_selection_fails_closed_before_any_collection(tmp_path, bad_tests):
    repo = _fixture_repo(tmp_path, {"waggledance/widget.py": "VALUE = 1  # touched\n"})
    _copy_cheap_check_sources(repo)
    (repo / "tests" / "helpers.py").write_text("X = 1\n", encoding="utf-8")
    selector = repo / "tools" / "select_affected_tests.py"
    selector.write_text(
        selector.read_text(encoding="utf-8")
        + "\n\ndef select_affected_tests(changed_files, repo_root='.'):\n"
          f"    return {{'full_suite': False, 'tests': {bad_tests!r}, 'reason': 'affected-only'}}\n",
        encoding="utf-8",
    )
    code, out, mode = _simulate_job(tmp_path, repo, poison_pytest=True)
    assert code != 0, out
    assert "invalid narrow selection" in out
    assert mode is None and not _gated_steps_run(mode)
    assert not (tmp_path / "PYTEST_IMPORTED").exists()
    assert "UNRELATED TEST RAN" not in out


@pytest.mark.parametrize("rel", ["tools/select_affected_tests.py", "core/safe_eval.py"])
def test_pre_install_steps_import_with_the_standard_library_only(rel):
    """The select step and the cheap checks run before any pip install (RCO1 pre-review point 1)."""
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('probe', {rel!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "third = sorted(n for n, m in sys.modules.items() if getattr(m, '__file__', None) and 'site-packages' in m.__file__)\n"
        "assert not third, third\n"
    )
    proc = subprocess.run([sys.executable, "-I", "-S", "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
