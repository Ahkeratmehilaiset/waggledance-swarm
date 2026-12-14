# SPDX-License-Identifier: BUSL-1.1
"""Focused regression tests for WD-CapacityObserver scheduled-task priority."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "ops/windows/reboot/Install-WdCapacityObserver.ps1"
RUNTIME_HELPER = ROOT / "ops/windows/reboot/WdCapacityPythonRuntime.ps1"
HOSTS = [h for h in ("powershell", "pwsh") if sys.platform == "win32" and shutil.which(h)]


def _standard_python() -> str | None:
    """Return a standard CPython layout for the installer, as test_wd_capacity_observer.py does.

    A venv's Scripts/python.exe is a redirector without pythonXY.dll or the standard
    library beside it, so a venv run uses its base interpreter. A Store-backed base is
    replaced by the per-user python.org install of the same version, or None (skip).
    """
    candidate = str(Path(sys.base_prefix) / "python.exe") if sys.prefix != sys.base_prefix else sys.executable
    if sys.platform == "win32" and "windowsapps" in [part.lower() for part in Path(candidate).parts]:
        local_appdata = os.environ.get("LOCALAPPDATA")
        if not local_appdata:
            return None
        version = f"{sys.version_info.major}{sys.version_info.minor}"
        base = Path(local_appdata) / "Programs" / "Python" / f"Python{version}"
        runtime_files = ("python.exe", f"python{version}.dll", "Lib/sqlite3/dbapi2.py")
        if all((base / name).is_file() for name in runtime_files):
            return str(base / "python.exe")
        return None
    return candidate


INSTALLER_PYTHON = _standard_python()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _configured_temp_root() -> Path:
    """Return the runner-configured temp root without probing or falling back outside it."""
    return Path(tempfile.gettempdir())


def _is_reparse_or_link(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse_attr)


def _is_owned_ordinary_readonly(root: Path, path_str: str) -> os.stat_result | None:
    """Return lstat result only for an owned, ordinary, non-link read-only entry inside root."""
    root_abs = os.path.abspath(str(root))
    target_abs = os.path.abspath(path_str)
    try:
        if os.path.commonpath([os.path.normcase(root_abs), os.path.normcase(target_abs)]) != os.path.normcase(root_abs):
            return None
    except ValueError:
        return None
    # Verify every path component from root down to target via lstat without following links.
    rel = os.path.relpath(target_abs, root_abs)
    parts = () if rel == "." else Path(rel).parts
    cursor = Path(root_abs)
    try:
        st = os.lstat(cursor)
    except OSError:
        return None
    if _is_reparse_or_link(st):
        return None
    for part in parts:
        cursor = cursor / part
        try:
            st = os.lstat(cursor)
        except OSError:
            return None
        if _is_reparse_or_link(st):
            return None
    if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
        return None
    if sys.platform == "win32":
        readonly_attr = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)
        if not (getattr(st, "st_file_attributes", 0) & readonly_attr):
            return None
    elif st.st_mode & stat.S_IWUSR:
        return None
    return st


def _remove_tree_verified(root: Path, *, timeout_s: float = 10.0) -> None:
    """Remove a uniquely owned test directory with bounded Windows handle retries and verify absence."""
    def _on_remove_error(func: Any, path_str: str, exc: BaseException) -> None:
        if not isinstance(exc, PermissionError) or func not in (os.unlink, os.remove, os.rmdir):
            raise exc
        st = _is_owned_ordinary_readonly(root, path_str)
        if st is None:
            raise exc
        # On Windows os.chmod(..., S_IWRITE) clears only FILE_ATTRIBUTE_READONLY without modifying ACLs.
        os.chmod(path_str, stat.S_IMODE(st.st_mode) | stat.S_IWRITE)
        func(path_str)

    deadline = time.monotonic() + timeout_s
    while root.exists():
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(root, onexc=_on_remove_error)
            else:
                shutil.rmtree(root, onerror=lambda fn, p, ei: _on_remove_error(fn, p, ei[1]))
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
    assert not root.exists(), f"temporary install root was not removed: {root}"


@contextmanager
def _short_install_root() -> Iterator[Path]:
    """Create a minimal-depth uniquely owned install root strictly inside configured temp.

    Install-WdCapacityObserver.ps1 also writes helper scripts (such as
    Get-WdCapacityStatus.ps1) into Split-Path $InstallRoot -Parent, so yield a
    1-char child directory ('r') inside the uniquely owned temp directory and
    remove the owning parent on exit to prevent any residue in configured temp.
    """
    base = _configured_temp_root()
    owner = Path(tempfile.mkdtemp(prefix="w", dir=str(base)))
    root = owner / "r"
    try:
        yield root
    finally:
        _remove_tree_verified(owner)


def _stage_fixture_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    repo = tmp_path / "repo"
    source = repo / "ops/windows/reboot"
    source.mkdir(parents=True)
    installer = source / "Install-WdCapacityObserver.ps1"
    shutil.copyfile(INSTALLER, installer)
    shutil.copyfile(RUNTIME_HELPER, source / "WdCapacityPythonRuntime.ps1")
    for relative in (
        "tools/bridge_capacity_collector.py",
        "tools/bridge_capacity_advisor.py",
        "tools/bridge_capacity_attribution.py",
        "tools/bridge_model_qualification.py",
        "tools/bridge_capacity_recovery.py",
        "ops/windows/reboot/Invoke-WdCapacityObserver.ps1",
        "ops/windows/reboot/Get-WdCapacityStatus.ps1",
        "ops/windows/reboot/Get-WdInstalledCapacity.ps1",
        "tools/wd_capacity_lane_view.py",
        "tools/wd_capacity_pool_map.py",
        "tools/wd_capacity_pacing.py",
        "tools/lane_profile_catalog.py",
        "tools/wd_agy_capacity.py",
        "tools/wd_grok_capacity.py",
        "tools/wd_grok_billing_log.py",
        "ops/windows/reboot/wd-fleet.json",
        "ops/windows/reboot/wd-worker-lanes.json",
        "ops/windows/reboot/wd-capacity-pools.json",
    ):
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# fixture\n", encoding="utf-8")
    launcher = tmp_path / "wd_silent_launch.exe"
    launcher.write_bytes(b"fixture launcher")
    return installer, launcher, _sha256(launcher)


PRIORITY_HARNESS = r"""
param($Installer, $Python, $Root, $Launcher, $LauncherSha, $Case)
$ErrorActionPreference = 'Stop'
# Preload ScheduledTasks so its CDXML functions do not shadow our mocks later
# when Install-WdCapacityObserver.ps1 invokes the real New-ScheduledTaskSettingsSet.
Import-Module ScheduledTasks -ErrorAction Stop
$global:wd_test_attempt = 0
$global:wd_test_starts = 0
$global:wd_test_exports = 0
$global:wd_test_task = $null
$global:wd_test_head = '1111111111111111111111111111111111111111'
$global:wd_last_settings = $null
$global:wd_transition_to_running_on_export = $false

function git { $global:LASTEXITCODE = 0; if ($args -contains 'rev-parse') { $global:wd_test_head } }
function New-ScheduledTaskAction { param($Execute, $Argument, $WorkingDirectory) [pscustomobject]@{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory} }
function New-ScheduledTaskTrigger { param([switch]$AtLogOn, $User, [switch]$Once, $At, $RepetitionInterval) [pscustomobject]@{} }
# Keep real ScheduledTasks\New-ScheduledTaskSettingsSet so Priority, ExecutionTimeLimit,
# MultipleInstances, and idle/power defaults are validated against the real Windows cmdlet.
function New-ScheduledTaskPrincipal { param($UserId, $LogonType, $RunLevel) [pscustomobject]@{UserId=$UserId; LogonType=$LogonType; RunLevel=$RunLevel} }
function Get-ScheduledTask { param($TaskName, $ErrorAction) $global:wd_test_task }
function Export-ScheduledTask {
    param($TaskName)
    $global:wd_test_exports++
    if ($global:wd_transition_to_running_on_export -and $null -ne $global:wd_test_task) {
        $global:wd_test_task.State = 'Running'
    }
    '<Task><Settings><Priority>7</Priority></Settings></Task>'
}
function Register-ScheduledTask { param($TaskName, $Action, $Trigger, $Settings, $Principal, [switch]$Force)
    $global:wd_test_attempt++
    $global:wd_last_settings = $Settings
    $global:wd_test_task = [pscustomobject]@{Actions=@($Action); Principal=$Principal; Settings=$Settings; State='Ready'}
}
function Start-ScheduledTask { param($TaskName) $global:wd_test_starts++ }

function Run-Install([string]$LauncherPath = $Launcher, [switch]$Update) {
    $warns = $null
    & $Installer -PythonExecutable $Python -CodexExecutable $Python -InstallRoot $Root -Apply -Update:$Update -SilentLauncher $LauncherPath -SilentLauncherSha256 $LauncherSha -WarningVariable warns 3>$null | Out-Null
    return (@($warns | ForEach-Object { [string]$_ }) -join '|')
}

switch ($Case) {
    'fresh' {
        $w = Run-Install
        $s = $global:wd_last_settings
        [ordered]@{
            attempts = $global:wd_test_attempt
            exports = $global:wd_test_exports
            starts = $global:wd_test_starts
            priority = [int]$s.Priority
            multiple_instances = [string]$s.MultipleInstances
            execution_time_limit = [string]$s.ExecutionTimeLimit
            start_when_available = [bool]$s.StartWhenAvailable
            disallow_on_batteries = [bool]$s.DisallowStartIfOnBatteries
            stop_on_batteries = [bool]$s.StopIfGoingOnBatteries
            run_level = [string]$global:wd_test_task.Principal.RunLevel
            warnings = $w
        } | ConvertTo-Json -Compress
    }
    'same_release_priority_upgrade' {
        Run-Install | Out-Null
        $priorPointer = Get-Content -LiteralPath (Join-Path $Root 'current.json') -Raw
        $legacySettings = ScheduledTasks\New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable
        $legacyPriority = [int]$legacySettings.Priority
        $global:wd_test_task.Settings = $legacySettings

        $global:wd_test_task.State = 'Running'
        $runningRefused = ''
        try { Run-Install | Out-Null } catch { $runningRefused = $_.Exception.Message }
        $attemptsWhileRunning = $global:wd_test_attempt
        $exportsWhileRunning = $global:wd_test_exports

        $global:wd_test_task.State = 'Ready'
        $wUpgrade = Run-Install
        $afterUpgradePriority = [int]$global:wd_test_task.Settings.Priority
        $attemptsAfterUpgrade = $global:wd_test_attempt
        $exportsAfterUpgrade = $global:wd_test_exports
        $pointerAfterUpgrade = Get-Content -LiteralPath (Join-Path $Root 'current.json') -Raw

        $wRerun = Run-Install
        [ordered]@{
            legacy_default_priority = $legacyPriority
            running_refused = $runningRefused
            attempts_while_running = $attemptsWhileRunning
            exports_while_running = $exportsWhileRunning
            after_upgrade_priority = $afterUpgradePriority
            attempts_after_upgrade = $attemptsAfterUpgrade
            exports_after_upgrade = $exportsAfterUpgrade
            attempts_after_rerun = $global:wd_test_attempt
            exports_after_rerun = $global:wd_test_exports
            pointer_preserved = ($priorPointer.Trim() -ceq $pointerAfterUpgrade.Trim())
            upgrade_warnings = $wUpgrade
            rerun_warnings = $wRerun
        } | ConvertTo-Json -Compress
    }
    'priority_edge_values' {
        # Start at Priority 4 (idempotent: no warning, no re-register).
        Run-Install | Out-Null
        $wFour = Run-Install
        $attemptsAfterFour = $global:wd_test_attempt

        # Absent Settings property (legacy mock shape): explicit warning, no spurious migration.
        $global:wd_test_task = [pscustomobject]@{
            Actions = $global:wd_test_task.Actions
            Principal = $global:wd_test_task.Principal
            State = 'Ready'
        }
        $wAbsent = Run-Install
        $attemptsAfterAbsent = $global:wd_test_attempt
        $exportsAfterAbsent = $global:wd_test_exports

        # Present Settings with Priority = $null: must NOT cast to 0 or migrate; explicit warning.
        $global:wd_test_task = [pscustomobject]@{
            Actions = $global:wd_test_task.Actions
            Principal = $global:wd_test_task.Principal
            Settings = [pscustomobject]@{ Priority = $null }
            State = 'Ready'
        }
        $wNull = Run-Install
        $attemptsAfterNull = $global:wd_test_attempt
        $exportsAfterNull = $global:wd_test_exports

        # Legitimate numeric Priority = 0: distinct from $null, MUST migrate to 4 with backup.
        $global:wd_test_task = [pscustomobject]@{
            Actions = $global:wd_test_task.Actions
            Principal = $global:wd_test_task.Principal
            Settings = [pscustomobject]@{ Priority = 0 }
            State = 'Ready'
        }
        $wZero = Run-Install
        [ordered]@{
            warnings_four = $wFour
            attempts_after_four = $attemptsAfterFour
            warnings_absent = $wAbsent
            attempts_after_absent = $attemptsAfterAbsent
            exports_after_absent = $exportsAfterAbsent
            warnings_null = $wNull
            attempts_after_null = $attemptsAfterNull
            exports_after_null = $exportsAfterNull
            warnings_zero = $wZero
            attempts_after_zero = $global:wd_test_attempt
            exports_after_zero = $global:wd_test_exports
            priority_after_zero = [int]$global:wd_test_task.Settings.Priority
        } | ConvertTo-Json -Compress
    }
    'transition_to_running_before_replace' {
        Run-Install | Out-Null
        $global:wd_test_task.Settings = ScheduledTasks\New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable
        $global:wd_test_task.State = 'Ready'
        $global:wd_transition_to_running_on_export = $true
        $refused = ''
        try { Run-Install | Out-Null } catch { $refused = $_.Exception.Message }
        [ordered]@{
            refused = $refused
            attempts = $global:wd_test_attempt
            exports = $global:wd_test_exports
            final_state = [string]$global:wd_test_task.State
            final_priority = [int]$global:wd_test_task.Settings.Priority
        } | ConvertTo-Json -Compress
    }
    'new_release_update_priority' {
        Run-Install | Out-Null
        $global:wd_test_task.Settings = ScheduledTasks\New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable
        $global:wd_test_head = '2222222222222222222222222222222222222222'
        Run-Install -Update | Out-Null
        [ordered]@{
            attempts = $global:wd_test_attempt
            exports = $global:wd_test_exports
            priority = [int]$global:wd_test_task.Settings.Priority
            execution_time_limit = [string]$global:wd_test_task.Settings.ExecutionTimeLimit
        } | ConvertTo-Json -Compress
    }
}
"""


def test_short_install_root_stays_in_configured_temp_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configured_temp = tmp_path / "configured_isolated_temp_root"
    configured_temp.mkdir()
    shorter_profile = tmp_path / "p"
    (shorter_profile / "Temp").mkdir(parents=True)
    monkeypatch.setenv("TEMP", str(configured_temp))
    monkeypatch.setenv("TMP", str(configured_temp))
    monkeypatch.setenv("TMPDIR", str(configured_temp))
    monkeypatch.setenv("LOCALAPPDATA", str(shorter_profile))
    monkeypatch.setattr(tempfile, "tempdir", None)

    mkdir_calls: list[str] = []
    real_mkdir = os.mkdir

    def spy_mkdir(path: object, *args: object, **kwargs: object) -> None:
        mkdir_calls.append(os.fspath(path))
        real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", spy_mkdir)

    created: list[Path] = []
    with _short_install_root() as first, _short_install_root() as second:
        assert first != second
        assert first.parent != second.parent
        assert first.parent.parent == configured_temp
        assert second.parent.parent == configured_temp
        assert first.parent.is_dir() and second.parent.is_dir()
        assert len(first.parent.name) <= 10 and first.name == "r"
        assert list((shorter_profile / "Temp").iterdir()) == []
        first.mkdir()
        (first / "marker.txt").write_text("x", encoding="utf-8")
        # Simulate Install-WdCapacityObserver.ps1 writing a helper into Split-Path $InstallRoot -Parent.
        (first.parent / "Get-WdCapacityStatus.ps1").write_text("# helper\n", encoding="utf-8")
        created.extend([first.parent, second.parent])
    assert all(not p.exists() for p in created)
    assert list(configured_temp.iterdir()) == []
    assert list((shorter_profile / "Temp").iterdir()) == []
    assert not any(str(shorter_profile).lower() in c.lower() for c in mkdir_calls), mkdir_calls

    failed_owner: Path | None = None
    with pytest.raises(RuntimeError, match="boom"):
        with _short_install_root() as root:
            failed_owner = root.parent
            assert failed_owner.parent == configured_temp
            (root / "nested").mkdir(parents=True)
            (root / "nested" / "file.txt").write_text("y", encoding="utf-8")
            (failed_owner / "Get-WdCapacityStatus.ps1").write_text("# helper\n", encoding="utf-8")
            raise RuntimeError("boom")
    assert failed_owner is not None and not failed_owner.exists()
    assert list(configured_temp.iterdir()) == []
    assert list((shorter_profile / "Temp").iterdir()) == []


def test_remove_tree_verified_handles_owned_readonly_and_guards_links_and_other_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Read-only ordinary sentinel inside owned root is cleared on the first pass (timeout_s=0.0, no wall-time check).
    owned = tmp_path / "owned_ro"
    nested = owned / "r" / "sub"
    nested.mkdir(parents=True)
    sentinel = nested / "sentinel.txt"
    sentinel.write_text("ro", encoding="utf-8")
    os.chmod(sentinel, stat.S_IREAD)
    _remove_tree_verified(owned, timeout_s=0.0)
    assert not owned.exists()

    # 2. Unrelated PermissionError on a writable ordinary file: inject via documented shutil.rmtree
    # error callback (cross-platform; immune to CPython POSIX dir_fd basename unlink internals).
    locked = tmp_path / "owned_locked"
    locked.mkdir()
    writable = locked / "busy.txt"
    writable.write_text("busy", encoding="utf-8")
    chmod_calls: list[str] = []
    rmtree_calls = 0
    sleep_calls: list[float] = []
    real_chmod = os.chmod

    def spy_chmod(path: object, mode: int, *args: object, **kwargs: object) -> None:
        chmod_calls.append(os.fspath(path))
        real_chmod(path, mode, *args, **kwargs)

    def fake_rmtree(path: object, *args: object, onexc: Any = None, onerror: Any = None, **kwargs: object) -> None:
        nonlocal rmtree_calls
        rmtree_calls += 1
        err = PermissionError(13, "Sharing violation", str(writable))
        if onexc is not None:
            onexc(os.unlink, str(writable), err)
        elif onerror is not None:
            onerror(os.unlink, str(writable), (PermissionError, err, None))
        else:
            raise err

    clock = iter([0.0, 0.05, 0.20])
    monkeypatch.setattr(os, "chmod", spy_chmod)
    monkeypatch.setattr(shutil, "rmtree", fake_rmtree)
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", lambda seconds: sleep_calls.append(seconds))
    with pytest.raises(PermissionError, match="Sharing violation"):
        _remove_tree_verified(locked, timeout_s=0.1)
    assert chmod_calls == []
    assert rmtree_calls == 2
    assert len(sleep_calls) == 1
    monkeypatch.undo()
    _remove_tree_verified(locked, timeout_s=0.0)
    assert not locked.exists()

    # 3. Simulated POSIX read-only vs writable mode check + link/reparse/out-of-root guards (never chmodded).
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    os.chmod(outside, stat.S_IREAD)
    guard_root = tmp_path / "guard_root"
    guard_root.mkdir()
    try:
        assert _is_owned_ordinary_readonly(guard_root, str(outside)) is None

        fake_entry = guard_root / "entry.txt"
        fake_entry.write_text("x", encoding="utf-8")
        real_lstat = os.lstat

        class _FakeReparseStat:
            st_mode = stat.S_IFREG | stat.S_IREAD
            st_file_attributes = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1) | getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
            )

        monkeypatch.setattr(os, "lstat", lambda p: _FakeReparseStat() if Path(p) == fake_entry else real_lstat(p))
        assert _is_owned_ordinary_readonly(guard_root, str(fake_entry)) is None

        class _FakeSymlinkStat:
            st_mode = stat.S_IFLNK | stat.S_IREAD
            st_file_attributes = getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)

        monkeypatch.setattr(os, "lstat", lambda p: _FakeSymlinkStat() if Path(p) == fake_entry else real_lstat(p))
        assert _is_owned_ordinary_readonly(guard_root, str(fake_entry)) is None

        # Simulate POSIX platform check: read-only regular file accepted, writable regular file rejected.
        monkeypatch.setattr(sys, "platform", "linux")

        class _FakePosixReadOnly:
            st_mode = stat.S_IFREG | stat.S_IREAD

        class _FakePosixWritable:
            st_mode = stat.S_IFREG | stat.S_IREAD | stat.S_IWUSR

        monkeypatch.setattr(os, "lstat", lambda p: _FakePosixReadOnly() if Path(p) == fake_entry else real_lstat(p))
        assert _is_owned_ordinary_readonly(guard_root, str(fake_entry)) is not None

        monkeypatch.setattr(os, "lstat", lambda p: _FakePosixWritable() if Path(p) == fake_entry else real_lstat(p))
        assert _is_owned_ordinary_readonly(guard_root, str(fake_entry)) is None
    finally:
        monkeypatch.undo()
        os.chmod(outside, stat.S_IWRITE)
        outside.unlink(missing_ok=True)
        _remove_tree_verified(guard_root, timeout_s=0.0)


@pytest.mark.parametrize("host", HOSTS or [None])
@pytest.mark.parametrize(
    "case",
    [
        "fresh",
        "same_release_priority_upgrade",
        "priority_edge_values",
        "transition_to_running_before_replace",
        "new_release_update_priority",
    ],
)
def test_installer_sets_and_updates_normal_task_priority(tmp_path: Path, host: str | None, case: str) -> None:
    if not host:
        pytest.skip("Windows PowerShell required")
    if INSTALLER_PYTHON is None:
        pytest.skip("standard CPython unavailable for the Store-backed installer fixture")
    installer, launcher, pinned = _stage_fixture_repo(tmp_path)
    harness = tmp_path / "priority_harness.ps1"
    harness.write_text(PRIORITY_HARNESS, encoding="utf-8")
    with _short_install_root() as root:
        proc = subprocess.run(
            [
                host,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(harness),
                "-Installer",
                str(installer),
                "-Python",
                INSTALLER_PYTHON,
                "-Root",
                str(root),
                "-Launcher",
                str(launcher),
                "-LauncherSha",
                pinned,
                "-Case",
                case,
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert proc.returncode == 0, proc.stderr
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        data = json.loads(lines[-1])
        if case == "fresh":
            assert data["attempts"] == 1
            assert data["exports"] == 0
            assert data["starts"] == 1
            assert data["priority"] == 4
            assert data["multiple_instances"] == "IgnoreNew"
            assert data["execution_time_limit"] == "PT2M"
            assert data["start_when_available"] is True
            assert data["disallow_on_batteries"] is True
            assert data["stop_on_batteries"] is True
            assert data["run_level"] == "Limited"
            assert data["warnings"] == ""
        elif case == "same_release_priority_upgrade":
            assert data["legacy_default_priority"] == 7
            assert data["running_refused"] == "Existing observer is still running; retry after its bounded invocation ends"
            assert data["attempts_while_running"] == 1
            assert data["exports_while_running"] == 0
            assert data["after_upgrade_priority"] == 4
            assert data["attempts_after_upgrade"] == 2
            assert data["exports_after_upgrade"] == 1
            assert data["attempts_after_rerun"] == 2
            assert data["exports_after_rerun"] == 1
            assert data["pointer_preserved"] is True
            assert data["upgrade_warnings"] == ""
            assert data["rerun_warnings"] == ""
            assert any(p.name.startswith("task-before-priority-") for p in root.iterdir())
        elif case == "priority_edge_values":
            expected_warn = "Existing observer task priority could not be read; priority was not verified."
            assert data["warnings_four"] == ""
            assert data["attempts_after_four"] == 1
            assert data["warnings_absent"] == expected_warn
            assert data["attempts_after_absent"] == 1
            assert data["exports_after_absent"] == 0
            assert data["warnings_null"] == expected_warn
            assert data["attempts_after_null"] == 1
            assert data["exports_after_null"] == 0
            assert data["warnings_zero"] == ""
            assert data["attempts_after_zero"] == 2
            assert data["exports_after_zero"] == 1
            assert data["priority_after_zero"] == 4
            assert any(p.name.startswith("task-before-priority-") for p in root.iterdir())
        elif case == "transition_to_running_before_replace":
            assert (
                data["refused"]
                == "Existing observer changed or started running before replacement; retry after its bounded invocation ends"
            )
            assert data["attempts"] == 1
            assert data["exports"] == 1
            assert data["final_state"] == "Running"
            assert data["final_priority"] == 7
        elif case == "new_release_update_priority":
            assert data["attempts"] == 2
            assert data["exports"] == 1
            assert data["priority"] == 4
            assert data["execution_time_limit"] == "PT2M"
            assert any(p.name.startswith("task-before-update-") for p in root.iterdir())
    assert not root.parent.exists()
