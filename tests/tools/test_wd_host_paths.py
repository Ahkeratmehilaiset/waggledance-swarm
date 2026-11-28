"""Fixture-only checks for the host layout reader. No launcher or deploy code runs."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest


REBOOT = Path(__file__).resolve().parents[2] / "ops" / "windows" / "reboot"
POWERSHELL = shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(
    os.name != "nt" or not POWERSHELL or REBOOT.drive.lower() != "c:",
    reason="The host layout resolver targets Windows on the persistent C drive.",
)

READ_LAYOUT = r"""
$ErrorActionPreference = 'Stop'
$src = $env:WD_TEST_HOST_REBOOT
. (Join-Path $src 'WdHostPaths.ps1')
$fleet = [IO.File]::ReadAllText((Join-Path $src 'wd-fleet.json')) | ConvertFrom-Json
$supervisor = [IO.File]::ReadAllText((Join-Path $src 'wd_supervisor_loop.json')) | ConvertFrom-Json
$layout = Resolve-WdHostPaths -LegacyFleet $fleet -LegacySupervisor $supervisor -HostConfigPath $env:WD_TEST_HOST_JSON
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$layout | ConvertTo-Json -Depth 5 -Compress
"""


def read_layout(path):
    return subprocess.run(
        [
            POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
            "RemoteSigned", "-Command", READ_LAYOUT,
        ],
        env={
            **os.environ,
            "WD_TEST_HOST_REBOOT": str(REBOOT),
            "WD_TEST_HOST_JSON": str(path),
        },
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )


@pytest.fixture
def config_path(tmp_path):
    # Some test runners put their default base on a non-C drive.
    if tmp_path.drive.lower() == "c:":
        yield tmp_path / "wd-host.json"
    else:
        with tempfile.TemporaryDirectory(dir=REBOOT.parents[2]) as work:
            yield Path(work) / "wd-host.json"


def example():
    return json.loads((REBOOT / "wd-host.example.json").read_text(encoding="utf-8"))


def test_missing_config_returns_exact_legacy_values_without_writing(config_path):
    fleet = json.loads((REBOOT / "wd-fleet.json").read_text(encoding="utf-8-sig"))
    supervisor = json.loads((REBOOT / "wd_supervisor_loop.json").read_text(encoding="utf-8-sig"))
    lead = next(lane for lane in fleet["lanes"] if lane["agent"] == "codex-lead-1")
    result = read_layout(config_path)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "ConfigSha256": None,
        "Paths": {
            "machine_root": r"C:\Python",
            "primary_repo_root": fleet["primary_repo_root"],
            "bridge_runtime_root": fleet["runtime_root"],
            "bundle_store": supervisor["bundle_store"],
            "handshake_root": fleet["handshake_root"],
            "lane_worktrees_root": str(Path(fleet["tools_supervisor"]["worktree"]).parent),
            "git_executable": fleet["git_executable"],
            "bridge_python_executable": fleet["bridge_python"]["executable"],
            "codex_config_path": lead["conversation_config_baseline"]["path"],
        },
    }
    assert not config_path.exists()


def test_config_paths_with_spaces_and_unicode_and_byte_hash(config_path):
    values = example()
    values["machine_root"] = r"C:\WaggleDance Test\Työ"
    raw = json.dumps(values, ensure_ascii=False).encode("utf-8")
    config_path.write_bytes(raw)
    result = read_layout(config_path)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "ConfigSha256": hashlib.sha256(raw).hexdigest(),
        "Paths": {key: value for key, value in values.items() if key != "schema"},
    }
    assert config_path.read_bytes() == raw


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        ("schema", "wd.host-paths.v2", "schema is unsupported"),
        ("expected_manifest_sha256", "example", "unknown, duplicate, or non-string"),
        ("git_executable", ["git"], "unknown, duplicate, or non-string"),
        ("git_executable", None, "unknown, duplicate, or non-string"),
        ("primary_repo_root", "repo", "absolute local C:"),
        ("primary_repo_root", r"C:repo", "absolute local C:"),
        ("primary_repo_root", r"U:\repo", "absolute local C:"),
        ("primary_repo_root", r"R:\repo", "absolute local C:"),
        ("primary_repo_root", r"\\host\share\repo", "absolute local C:"),
        ("primary_repo_root", r"C:\WaggleDance\..\repo", "not canonical"),
        ("primary_repo_root", r"C:\WaggleDance\NUL.txt", "not canonical"),
        ("primary_repo_root", r"C:\WaggleDance\repo:stream", "absolute local C:"),
        ("primary_repo_root", r"C:\WaggleDance\repo.zip\repo", "archive extraction"),
    ],
)
def test_invalid_config_paths_and_schema_fail_closed(config_path, field, value, detail):
    values = example()
    values[field] = value
    config_path.write_text(json.dumps(values), encoding="utf-8")
    result = read_layout(config_path)

    assert result.returncode != 0
    assert detail in result.stderr


def test_duplicate_key_and_missing_key_fail_closed(config_path):
    values = example()
    duplicate = '{"machine_root":"C:\\\\Other",' + json.dumps(values)[1:]
    config_path.write_text(duplicate, encoding="utf-8")
    result = read_layout(config_path)
    assert result.returncode != 0
    assert "unknown, duplicate, or non-string" in result.stderr

    del values["primary_repo_root"]
    config_path.write_text(json.dumps(values), encoding="utf-8")
    result = read_layout(config_path)
    assert result.returncode != 0
    assert "missing 'primary_repo_root'" in result.stderr


def test_root_below_temp_is_refused(config_path):
    temp_root = Path(tempfile.gettempdir())
    if temp_root.drive.lower() != "c:":
        pytest.skip("TEMP uses a non-C drive, which would be refused earlier.")
    values = example()
    values["primary_repo_root"] = str(temp_root / "unused-host-repo")
    config_path.write_text(json.dumps(values), encoding="utf-8")
    result = read_layout(config_path)

    assert result.returncode != 0
    assert "temporary directory" in result.stderr


def test_config_path_beneath_junction_is_refused(config_path):
    junction = config_path.parent / "link"
    target = config_path.parent / "target"
    target.mkdir()
    result = subprocess.run(
        [
            POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "New-Item -ItemType Junction -Path $env:WD_TEST_HOST_LINK "
            "-Target $env:WD_TEST_HOST_TARGET | Out-Null",
        ],
        env={
            **os.environ,
            "WD_TEST_HOST_LINK": str(junction),
            "WD_TEST_HOST_TARGET": str(target),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode:
        pytest.skip("The runner could not create a fixture junction.")
    try:
        (target / "wd-host.json").write_text(json.dumps(example()), encoding="utf-8")
        lookup = read_layout(junction / "wd-host.json")
        assert lookup.returncode != 0
        assert "contains a reparse point" in lookup.stderr
    finally:
        junction.rmdir()
