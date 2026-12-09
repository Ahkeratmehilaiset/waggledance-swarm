"""The CI "Check test count" step must fail closed.

K 011920df job 113510581050 printed ``[: 28144\\n13\\n80: integer expression
expected`` and still passed: ``grep -oP '\\d+'`` also took the duration digits of
``28144 tests collected in 13.80s``, the ``[`` error made the ``if`` false, and a
failed collection was never checked. These tests run the real step script from
``.github/workflows/ci.yml`` and ``.github/workflows/tests.yml`` under bash with
fake ``pytest`` and module-entrypoint ``python`` commands first on PATH. Neither
command imports or runs real tests.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
COUNT_GUARD_TARGETS = (
    ("ci.yml", "test-py311"),
    ("ci.yml", "test-py312"),
    ("tests.yml", "test-py313"),
)
STEP_NAME = "Check test count"
FLOOR = 4200


def _bash() -> str:
    if sys.platform == "win32":
        # Git for Windows bash, never the WSL launcher in System32.
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, check=True).stdout
        candidate = Path(exec_path.strip()).parents[2] / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
        pytest.fail(f"Git for Windows bash not found at {candidate}")
    found = shutil.which("bash")
    if found is None:
        pytest.fail("bash is required to run the CI step script")
    return found


def _step_script(filename: str = "ci.yml", job_id: str = "test-py311") -> str:
    workflow = yaml.safe_load((WORKFLOW_DIR / filename).read_text(encoding="utf-8"))
    steps = [step for step in workflow["jobs"][job_id]["steps"] if step.get("name") == STEP_NAME]
    assert len(steps) == 1, f"exactly one {STEP_NAME!r} step expected in {filename}::{job_id}"
    return steps[0]["run"]


def _non_comment_lines(script: str) -> list[str]:
    return [line.strip() for line in script.splitlines() if line.strip() and not line.strip().startswith("#")]


def _run(tmp_path: Path, stdout: str, exit_code: int = 0, *,
         mind_exit_code: int = 0, filename: str = "ci.yml",
         job_id: str = "test-py311") -> subprocess.CompletedProcess[str]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_program = (
        b'#!/usr/bin/env bash\n'
        b'printf "%s:%s\\n" "${0##*/}" "$*" >> "$FAKE_PYTEST_TRACE"\n'
        b'if [ "${0##*/}" = "python" ]; then\n'
        b'  if [ "$1" != "-m" ] || [ "$2" != "pytest" ]; then exit 96; fi\n'
        b'  printf "%s" "$FAKE_MIND_OUT"\n'
        b'  exit "$FAKE_MIND_EXIT"\n'
        b'fi\n'
        b'printf "%s" "$FAKE_PYTEST_OUT"\n'
        b'exit "$FAKE_PYTEST_EXIT"\n'
    )
    for name in ("pytest", "python"):
        fake = fake_bin / name
        fake.write_bytes(fake_program)
        fake.chmod(0o755)
    script = tmp_path / "step.sh"
    script.write_bytes(_step_script(filename, job_id).encode("utf-8"))
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("WD_", "AGENT_BRIDGE_"))}
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    env["FAKE_PYTEST_OUT"] = stdout
    env["FAKE_PYTEST_EXIT"] = str(exit_code)
    env["FAKE_PYTEST_TRACE"] = str(tmp_path / "calls.txt")
    env["FAKE_MIND_OUT"] = "10 tests collected in 1.00s\n"
    env["FAKE_MIND_EXIT"] = str(mind_exit_code)
    # GitHub runs an unannotated run step as ``bash -e {0}`` (see the job log).
    return subprocess.run([_bash(), "-e", script.name], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)


def test_all_three_python_versions_share_the_exact_same_count_guard_logic():
    baseline = _non_comment_lines(_step_script(*COUNT_GUARD_TARGETS[0]))
    for filename, job_id in COUNT_GUARD_TARGETS[1:]:
        assert _non_comment_lines(_step_script(filename, job_id)) == baseline, (filename, job_id)


@pytest.mark.parametrize("filename,job_id", COUNT_GUARD_TARGETS)
def test_each_python_version_target_passes_at_floor_and_fails_below(tmp_path, filename, job_id):
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    ok = _run(ok_dir, f"{FLOOR} tests collected in 13.80s\n", filename=filename, job_id=job_id)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"Test count: {FLOOR}\n" in ok.stdout
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad = _run(bad_dir, f"{FLOOR - 1} tests collected in 9.99s\n", filename=filename, job_id=job_id)
    assert bad.returncode != 0
    assert "dropped below" in bad.stdout


@pytest.mark.parametrize("duration", ["13.80s", "60.00s (0:01:00)", "61.23s (0:01:01)", "3601.00s (1:00:01)"])
@pytest.mark.parametrize("count", [FLOOR, 28144])
def test_a_single_count_at_or_above_the_floor_passes_despite_duration_digits(tmp_path, count, duration):
    # pytest's format_session_duration appends " (H:MM:SS)" from 60 s on (Root probe 21:09Z: M refused these).
    done = _run(tmp_path, f"tests/a.py::test_x\n\n{count} tests collected in {duration}\n")
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"Test count: {count}\n" in done.stdout
    # The K step "passed" this case only because the [ comparison errored
    # ("integer expression expected" on Linux bash, "integer expected" in Git Bash).
    assert done.stderr.strip() == ""


def test_a_count_below_the_floor_fails(tmp_path):
    done = _run(tmp_path, f"{FLOOR - 1} tests collected in 9.99s\n")
    assert done.returncode != 0
    assert "dropped below" in done.stdout


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "\n",
        "no tests ran in 0.01s\n",
        "28144 13 80\n",
        "28144 tests collected, 3 errors in 13.80s\n",
        "28144 tests collected in 13.80s\n4199 tests collected in 1.00s\n4\n",
        "tests collected in 13.80s\n",
        "-28144 tests collected in 13.80s\n",
        "28144 tests collected in 13.80s trailing\n",
        # Root probe 20:52Z on L 57772fb2: both of these exited 0.
        "4199 tests collected in 1.00s\n28144 tests collected in 13.80s\n",
        "999999999999999999999999999999 tests collected in 13.80s\n",
        "28144 tests collected in 13.80s\n28144 tests collected in 13.80s\n",
        "9999999999 tests collected in 13.80s\n",
        # Only the exact " (H:MM:SS)" timedelta suffix is accepted; a day count is refused.
        "28144 tests collected in 60.00s (0:1:00)\n",
        "28144 tests collected in 60.00s (0:01:60)\n",
        "28144 tests collected in 60.00s (junk)\n",
        "28144 tests collected in 60.00s(0:01:00)\n",
        "28144 tests collected in 60.00s (0:01:00\n",
        "28144 tests collected in 60.00s (0:01:00) trailing\n",
        "28144 tests collected in 60.00s (0:01:00) (0:01:00)\n",
        "28144 tests collected in 86401.00s (1 day, 0:00:01)\n",
    ],
    ids=["empty", "blank", "no-tests", "bare-numbers", "errors", "trailing-number",
         "missing-count", "negative", "trailing-text", "two-summaries", "oversized-30-digits",
         "duplicate-summary", "oversized-10-digits", "suffix-short-minutes", "suffix-bad-seconds",
         "suffix-junk", "suffix-no-space", "suffix-unclosed", "suffix-trailing-text", "suffix-twice",
         "suffix-days"],
)
def test_a_missing_multiple_or_malformed_count_fails(tmp_path, stdout):
    done = _run(tmp_path, stdout)
    assert done.returncode != 0, done.stdout + done.stderr


@pytest.mark.parametrize("exit_code", [1, 2, 4, 5])
def test_a_failed_collection_fails_even_with_a_valid_count_line(tmp_path, exit_code):
    done = _run(tmp_path, "28144 tests collected in 13.80s\n", exit_code)
    assert done.returncode != 0, done.stdout + done.stderr


def test_module_collection_uses_a_fake_python_and_records_both_commands(tmp_path):
    # CI 3a5f1817: only pytest was stubbed, so python -m pytest escaped this fixture.
    done = _run(tmp_path, "4200 tests collected in 13.80s\n")
    assert done.returncode == 0, done.stdout + done.stderr
    calls = (tmp_path / "calls.txt").read_text(encoding="utf-8").splitlines()
    assert len(calls) == 2
    assert calls[0] == "pytest:tests/ --collect-only -q"
    assert calls[1].startswith("python:-m pytest sandbox/mind/")
    assert calls[1].endswith(" --collect-only -q")
    assert done.stderr == ""


def test_a_failed_module_collection_does_not_pass_the_count_guard(tmp_path):
    done = _run(tmp_path, "4200 tests collected in 13.80s\n", mind_exit_code=7)
    assert done.returncode != 0
    assert "Test count: 4200\n" in done.stdout
    assert "Mind test collection failed" in done.stdout
    calls = (tmp_path / "calls.txt").read_text(encoding="utf-8").splitlines()
    assert len(calls) == 2
    assert calls[1].startswith("python:-m pytest sandbox/mind/")


def test_mutant_refusing_module_shim_is_killed_after_positive_control(tmp_path, monkeypatch):
    control = tmp_path / "control"
    control.mkdir()
    done = _run(control, "4200 tests collected in 13.80s\n")
    assert done.returncode == 0, done.stdout + done.stderr
    original_write = Path.write_bytes

    def refusing_module_shim(path, data):
        if path.name == "python":
            # MUTANT_REFUSING_MODULE_SHIM: do not launch a real Python as a fallback.
            data = b"#!/usr/bin/env bash\nexit 97\n"
        return original_write(path, data)

    monkeypatch.setattr(Path, "write_bytes", refusing_module_shim)
    mutant = tmp_path / "mutant"
    mutant.mkdir()
    refused = _run(mutant, "4200 tests collected in 13.80s\n")
    with pytest.raises(AssertionError, match="Mind test collection failed"):
        assert refused.returncode == 0, refused.stdout + refused.stderr
