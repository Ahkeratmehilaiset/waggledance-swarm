# SPDX-License-Identifier: BUSL-1.1
"""Focused regression tests for WD-CapacityObserver scheduled-task priority."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "ops/windows/reboot/Install-WdCapacityObserver.ps1"
RUNTIME_HELPER = ROOT / "ops/windows/reboot/WdCapacityPythonRuntime.ps1"
HOSTS = [h for h in ("powershell", "pwsh") if sys.platform == "win32" and shutil.which(h)]


def _standard_python() -> str:
    candidate = sys.executable
    if "WindowsApps" not in candidate and Path(candidate).is_file():
        return candidate
    for minor in ("313", "312", "311"):
        local = Path(os.environ.get("LOCALAPPDATA", "")) / f"Programs/Python/Python{minor}/python.exe"
        if local.is_file():
            return str(local)
    return candidate


INSTALLER_PYTHON = _standard_python()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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

function git { $global:LASTEXITCODE = 0; if ($args -contains 'rev-parse') { $global:wd_test_head } }
function New-ScheduledTaskAction { param($Execute, $Argument, $WorkingDirectory) [pscustomobject]@{Execute=$Execute; Arguments=$Argument; WorkingDirectory=$WorkingDirectory} }
function New-ScheduledTaskTrigger { param([switch]$AtLogOn, $User, [switch]$Once, $At, $RepetitionInterval) [pscustomobject]@{} }
# Keep real ScheduledTasks\New-ScheduledTaskSettingsSet so Priority, ExecutionTimeLimit,
# MultipleInstances, and idle/power defaults are validated against the real Windows cmdlet.
function New-ScheduledTaskPrincipal { param($UserId, $LogonType, $RunLevel) [pscustomobject]@{UserId=$UserId; LogonType=$LogonType; RunLevel=$RunLevel} }
function Get-ScheduledTask { param($TaskName, $ErrorAction) $global:wd_test_task }
function Export-ScheduledTask { param($TaskName) $global:wd_test_exports++; '<Task><Settings><Priority>7</Priority></Settings></Task>' }
function Register-ScheduledTask { param($TaskName, $Action, $Trigger, $Settings, $Principal, [switch]$Force)
    $global:wd_test_attempt++
    $global:wd_last_settings = $Settings
    $global:wd_test_task = [pscustomobject]@{Actions=@($Action); Principal=$Principal; Settings=$Settings; State='Ready'}
}
function Start-ScheduledTask { param($TaskName) $global:wd_test_starts++ }

function Run-Install([string]$LauncherPath = $Launcher, [switch]$Update) {
    & $Installer -PythonExecutable $Python -CodexExecutable $Python -InstallRoot $Root -Apply -Update:$Update -SilentLauncher $LauncherPath -SilentLauncherSha256 $LauncherSha | Out-Null
}

switch ($Case) {
    'fresh' {
        Run-Install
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
        } | ConvertTo-Json -Compress
    }
    'same_release_priority_upgrade' {
        # Start with an existing same-release task at Windows default Priority 7 (BelowNormal).
        Run-Install
        $priorPointer = Get-Content -LiteralPath (Join-Path $Root 'current.json') -Raw
        $legacySettings = ScheduledTasks\New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable
        $legacyPriority = [int]$legacySettings.Priority
        $global:wd_test_task.Settings = $legacySettings

        # While Running, same-release priority update must refuse with zero side effects.
        $global:wd_test_task.State = 'Running'
        $runningRefused = ''
        try { Run-Install } catch { $runningRefused = $_.Exception.Message }
        $attemptsWhileRunning = $global:wd_test_attempt
        $exportsWhileRunning = $global:wd_test_exports

        # Once Ready, same-release -Apply (without -Update) backs up and upgrades priority to 4.
        $global:wd_test_task.State = 'Ready'
        Run-Install
        $afterUpgradePriority = [int]$global:wd_test_task.Settings.Priority
        $attemptsAfterUpgrade = $global:wd_test_attempt
        $exportsAfterUpgrade = $global:wd_test_exports
        $pointerAfterUpgrade = Get-Content -LiteralPath (Join-Path $Root 'current.json') -Raw

        # Re-running again on same release with Priority 4 must be an idempotent no-op.
        Run-Install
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
        } | ConvertTo-Json -Compress
    }
    'new_release_update_priority' {
        Run-Install
        $global:wd_test_task.Settings = ScheduledTasks\New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable
        $global:wd_test_head = '2222222222222222222222222222222222222222'
        Run-Install -Update
        [ordered]@{
            attempts = $global:wd_test_attempt
            exports = $global:wd_test_exports
            priority = [int]$global:wd_test_task.Settings.Priority
            execution_time_limit = [string]$global:wd_test_task.Settings.ExecutionTimeLimit
        } | ConvertTo-Json -Compress
    }
}
"""


@pytest.mark.parametrize("host", HOSTS or [None])
@pytest.mark.parametrize("case", ["fresh", "same_release_priority_upgrade", "new_release_update_priority"])
def test_installer_sets_and_updates_normal_task_priority(tmp_path: Path, host: str | None, case: str) -> None:
    if not host:
        pytest.skip("Windows PowerShell required")
    installer, launcher, pinned = _stage_fixture_repo(tmp_path)
    harness = tmp_path / "priority_harness.ps1"
    harness.write_text(PRIORITY_HARNESS, encoding="utf-8")
    root = tmp_path / "installed"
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
        assert any(p.name.startswith("task-before-priority-") for p in root.iterdir())
    elif case == "new_release_update_priority":
        assert data["attempts"] == 2
        assert data["exports"] == 1
        assert data["priority"] == 4
        assert data["execution_time_limit"] == "PT2M"
        assert any(p.name.startswith("task-before-update-") for p in root.iterdir())
