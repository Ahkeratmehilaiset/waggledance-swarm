"""Exercise the read-only host preflight with inert local files."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest


REPO = Path(__file__).resolve().parents[2]
REBOOT = REPO / "ops" / "windows" / "reboot"
PREFLIGHT = REBOOT / "Test-WdHostSetup.ps1"
POWERSHELL = shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(
    os.name != "nt" or not POWERSHELL or REPO.drive.lower() != "c:",
    reason="Host setup preflight requires Windows and a persistent C drive.",
)


@pytest.fixture
def layout():
    audit = REPO / ".codex-audit"
    audit.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=audit, prefix="host-preflight-") as temporary:
        root = Path(temporary) / "Fresh Host Ty\u00f6"
        root.mkdir()
        repo = root / "source"
        git_head = repo / ".git" / "HEAD"
        git_head.parent.mkdir(parents=True)
        git_head.write_bytes(b"ref: refs/heads/fixture\n")
        git_executable = root / "Git Tools" / "git.exe"
        git_executable.parent.mkdir()
        git_executable.write_bytes(b"inert fixture")
        python_executable = root / "Python Tools" / "python.exe"
        python_executable.parent.mkdir()
        python_executable.write_bytes(b"inert fixture")
        codex_config = root / "Codex Guide" / "config.toml"
        codex_config.parent.mkdir()
        codex_config.write_text('sandbox_mode = "workspace-write"\n', encoding="utf-8")
        config = root / "wd-host.json"
        config.write_text(
            json.dumps(
                {
                    "schema": "wd.host-paths.v1",
                    "machine_root": str(root),
                    "primary_repo_root": str(repo),
                    "bridge_runtime_root": str(root / "runtime"),
                    "bundle_store": str(root / "bundles"),
                    "handshake_root": str(root / "runtime" / "handshakes"),
                    "lane_worktrees_root": str(root / "lanes"),
                    "git_executable": str(git_executable),
                    "bridge_python_executable": str(python_executable),
                    "codex_config_path": str(codex_config),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        yield root, config, python_executable


def run_preflight(config, *, dry_run=True):
    return subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "RemoteSigned",
            "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
            "& $env:WD_TEST_SETUP_SCRIPT -HostConfigPath $env:WD_TEST_SETUP_CONFIG "
            + ("-DryRun; " if dry_run else "; ")
            + "exit $LASTEXITCODE",
        ],
        cwd=REPO,
        env={
            **os.environ,
            "WD_TEST_SETUP_SCRIPT": str(PREFLIGHT),
            "WD_TEST_SETUP_CONFIG": str(config),
            "PSMODULEPATH": str(Path(POWERSHELL).parent / "Modules"),
        },
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )


def snapshot(root):
    return {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def test_preflight_checks_local_inputs_and_renders_without_writes(layout):
    root, config, _ = layout
    before = snapshot(root)
    result = run_preflight(config)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["schema"] == "wd.host-setup-preflight.v1"
    assert report["scope"] == "layout_and_local_staging_inputs"
    assert report["status"] == "ok"
    assert report["host_config_sha256"] == hashlib.sha256(config.read_bytes()).hexdigest()
    checks = {check["field"]: check for check in report["checks"]}
    assert checks["machine_root"]["path"] == str(root)
    assert {field for field, check in checks.items() if check["status"] == "planned"} == {
        "bridge_runtime_root", "bundle_store", "handshake_root", "lane_worktrees_root",
    }
    assert {field for field, check in checks.items() if check["status"] == "present"} == {
        "machine_root", "primary_repo_git_head", "git_executable",
        "bridge_python_executable", "codex_config_path",
    }
    assert {template["file"] for template in report["templates"]} == {
        "wd-fleet.json", "wd_supervisor_loop.json",
    }
    for template in report["templates"]:
        source = (REBOOT / template["file"]).read_bytes()
        assert template["source_sha256"] == hashlib.sha256(source).hexdigest()
        assert template["changed"] is True
        assert template["source_sha256"] != template["rendered_sha256"]
    assert snapshot(root) == before


def test_preflight_reports_missing_required_input(layout):
    root, config, python_executable = layout
    python_executable.unlink()
    before = snapshot(root)
    result = run_preflight(config)

    assert result.returncode == 1, result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "missing_inputs"
    assert [
        check["field"] for check in report["checks"] if check["status"] == "missing"
    ] == ["bridge_python_executable"]
    assert snapshot(root) == before


@pytest.mark.parametrize(
    ("dry_run", "missing_config", "error"),
    [
        (False, False, "Pass -DryRun"),
        (True, True, "explicit host configuration file is missing"),
    ],
)
def test_preflight_requires_dry_run_and_an_explicit_config(
    layout, dry_run, missing_config, error
):
    root, config, _ = layout
    if missing_config:
        config.unlink()
    before = snapshot(root)
    result = run_preflight(config, dry_run=dry_run)

    assert result.returncode != 0
    assert error in result.stderr
    assert not result.stdout.strip()
    assert snapshot(root) == before
