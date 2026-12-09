# SPDX-License-Identifier: BUSL-1.1
"""Observer update handover: stage-only, and a gate rechecked immediately before the first update write.

Task cmdlets, the next-trigger time and the process list are mocked in the PowerShell harness;
no task is registered, no provider runs and no live process or task is read.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOSTS = [x for x in ("powershell", "pwsh") if sys.platform == "win32" and shutil.which(x)]
INSTALLER_PYTHON = str(Path(sys.base_prefix) / "python.exe") if sys.prefix != sys.base_prefix else sys.executable
if sys.platform == "win32" and "windowsapps" in [part.lower() for part in Path(INSTALLER_PYTHON).parts]:
    INSTALLER_PYTHON = None
    version = f"{sys.version_info.major}{sys.version_info.minor}"
    candidate = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / f"Python{version}"
    if all((candidate / name).is_file() for name in ("python.exe", f"python{version}.dll", "Lib/sqlite3/dbapi2.py")):
        INSTALLER_PYTHON = str(candidate / "python.exe")

SOURCES = ("tools/bridge_capacity_advisor.py", "tools/bridge_capacity_collector.py",
           "tools/bridge_capacity_attribution.py", "tools/bridge_model_qualification.py",
           "tools/bridge_capacity_recovery.py", "ops/windows/reboot/Invoke-WdCapacityObserver.ps1",
           "ops/windows/reboot/Get-WdCapacityStatus.ps1", "tools/wd_capacity_lane_view.py",
           "tools/wd_capacity_pool_map.py", "tools/wd_capacity_pacing.py", "tools/lane_profile_catalog.py",
           "tools/wd_agy_capacity.py", "tools/wd_grok_capacity.py", "tools/wd_grok_billing_log.py",
           "ops/windows/reboot/wd-fleet.json", "ops/windows/reboot/wd-worker-lanes.json",
           "ops/windows/reboot/wd-capacity-pools.json")

HARNESS = r'''
param($Installer,$Python,$Root,$Case)
$ErrorActionPreference='Stop'
$fixtureRuntimePlans=@{}
$global:wd_test_attempt=0; $global:wd_test_starts=0; $global:wd_test_exports=0
$global:wd_test_task=$null; $global:wd_test_gets=0; $global:wd_test_running_on_get=0
$global:wd_test_next=55; $global:wd_test_info_error=$false; $global:wd_test_cim_error=$false
$global:wd_test_processes=@()
$global:wd_test_head='1111111111111111111111111111111111111111'
function git { $global:LASTEXITCODE=0; if($args -contains 'rev-parse') { $global:wd_test_head } }
function New-ScheduledTaskAction { param($Execute,$Argument,$WorkingDirectory) [pscustomobject]@{Execute=$Execute;Arguments=$Argument;WorkingDirectory=$WorkingDirectory} }
function New-ScheduledTaskTrigger { param([switch]$AtLogOn,$User,[switch]$Once,$At,$RepetitionInterval) [pscustomobject]@{} }
function New-ScheduledTaskSettingsSet { param($MultipleInstances,$ExecutionTimeLimit,[switch]$StartWhenAvailable) [pscustomobject]@{} }
function New-ScheduledTaskPrincipal { param($UserId,$LogonType,$RunLevel) [pscustomobject]@{UserId=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value;LogonType=$LogonType;RunLevel=$RunLevel} }
function Get-ScheduledTask { param($TaskName,$ErrorAction)
  # A trigger that fires between the installer's first task read and its gate shows up as Running.
  $global:wd_test_gets++
  if($global:wd_test_task -and $global:wd_test_running_on_get -eq $global:wd_test_gets){ $global:wd_test_task.State='Running' }
  $global:wd_test_task }
function Get-ScheduledTaskInfo { param($TaskName,$ErrorAction)
  if($global:wd_test_info_error){throw 'info unavailable'}
  [pscustomobject]@{NextRunTime=$(if($null -eq $global:wd_test_next){$null}else{(Get-Date).AddSeconds($global:wd_test_next)})} }
function Get-CimInstance { param($ClassName,$ErrorAction) if($global:wd_test_cim_error){throw 'cim unavailable'}; $global:wd_test_processes }
function Export-ScheduledTask { param($TaskName) $global:wd_test_exports++; '<Task>previous fixture</Task>' }
function Register-ScheduledTask { param($TaskName,$Action,$Trigger,$Settings,$Principal,[switch]$Force)
  $global:wd_test_attempt++
  $global:wd_test_task=[pscustomobject]@{Actions=@($Action);Principal=$Principal;State='Ready'} }
function Start-ScheduledTask { param($TaskName) $global:wd_test_starts++ }
function Install([switch]$Update,[switch]$StageOnly) {
  $global:wd_test_gets=0
  if($StageOnly){ & $Installer -PythonExecutable $Python -CodexExecutable $Python -InstallRoot $Root -StageOnly -SilentLauncher 'C:\absent\wd_silent_launch.exe' }
  else { & $Installer -PythonExecutable $Python -CodexExecutable $Python -InstallRoot $Root -Apply -Update:$Update -SilentLauncher 'C:\absent\wd_silent_launch.exe' }
}
function Snapshot { [pscustomobject]@{attempt=$global:wd_test_attempt;starts=$global:wd_test_starts;exports=$global:wd_test_exports
  pointer=(Get-Content (Join-Path $Root 'current.json') -Raw);action=$global:wd_test_task.Actions[0].Arguments;
  backups=@(Get-ChildItem $Root -Filter 'task-before-update-*').Count;store=(Get-FileHash (Join-Path $Root 'observations.sqlite')).Hash} }
function Expect-Deferred([string]$Reason,[scriptblock]$Body) {
  $before=Snapshot
  try { & $Body; throw 'deferral expected' } catch { if($_.Exception.Message -ne ('Observer handover deferred: '+$Reason)){throw} }
  $after=Snapshot
  foreach($field in 'attempt','starts','exports','pointer','action','backups','store'){ if($before.$field -cne $after.$field){throw "deferral changed $field"} }
  if($global:wd_test_task.State -eq 'Running'){$global:wd_test_task.State='Ready'}
  "deferred=$Reason"
}
function Release-Of([string]$Pointer) { Split-Path (($Pointer|ConvertFrom-Json).manifest) -Parent }
Install | Out-Null
# The live store holds the last good readings; nothing in an update may touch it.
[IO.File]::WriteAllBytes((Join-Path $Root 'observations.sqlite'),[Text.Encoding]::ASCII.GetBytes('last good readings'))
$old=Release-Of (Get-Content (Join-Path $Root 'current.json') -Raw)
$global:wd_test_head='2222222222222222222222222222222222222222'
$staged=Install -StageOnly | ConvertFrom-Json
if($staged.state -cne 'staged' -or $global:wd_test_attempt -ne 1 -or $global:wd_test_starts -ne 1 -or $global:wd_test_exports -ne 0 -or
   (Release-Of (Get-Content (Join-Path $Root 'current.json') -Raw)) -ne $old){throw 'stage-only wrote task or pointer'}
$new=Split-Path $staged.manifest -Parent
$stagedAt=(Get-Item $new).CreationTimeUtc
"staged-only"
switch ($Case) {
  'defer' {
    $global:wd_test_next=10; Expect-Deferred 'next trigger too close' { Install -Update }
    $global:wd_test_next=$null; Expect-Deferred 'next trigger unknown' { Install -Update }
    $global:wd_test_next=55; $global:wd_test_info_error=$true; Expect-Deferred 'task state unavailable' { Install -Update }
    $global:wd_test_info_error=$false; $global:wd_test_cim_error=$true; Expect-Deferred 'process list unavailable' { Install -Update }
    $global:wd_test_cim_error=$false
    $global:wd_test_processes=@([pscustomobject]@{Name='powershell.exe';ExecutablePath=$null;CommandLine=$null})
    Expect-Deferred 'observer-shaped process unobservable' { Install -Update }
    $global:wd_test_processes=@()
  }
  'intervening_trigger' {
    # The task fires after the installer's first read: the gate's own read sees it running.
    $global:wd_test_running_on_get=2; Expect-Deferred 'task running' { Install -Update }
    $global:wd_test_running_on_get=0
    # The launcher was ended by the two-minute limit, the task reads Ready, the old host still runs.
    $global:wd_test_processes=@([pscustomobject]@{Name='powershell.exe';ExecutablePath='C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe';
      CommandLine=('powershell.exe -File "'+(Join-Path $old 'ops\windows\reboot\Invoke-WdCapacityObserver.ps1')+'"')})
    Expect-Deferred 'outgoing observer process alive' { Install -Update }
    # A provider child seen only by its executable path inside the outgoing release.
    $global:wd_test_processes=@([pscustomobject]@{Name='agy.exe';CommandLine=$null;ExecutablePath=(Join-Path $old 'provider-tools\agy.exe')})
    Expect-Deferred 'outgoing observer process alive' { Install -Update }
    $global:wd_test_processes=@()
  }
}
# Handover in a quiet window: one registration, one start, one backup, pointer to the staged release.
Install -Update | Out-Null
$after=Snapshot
if($after.attempt -ne 2 -or $after.starts -ne 2 -or $after.exports -ne 1 -or $after.backups -ne 1 -or (Release-Of $after.pointer) -ne $new){throw 'handover not applied exactly once'}
if((Get-Item $new).CreationTimeUtc -ne $stagedAt){throw 'staged release was rebuilt'}
if($after.action -notlike ('*'+$new+'*')){throw 'task does not name the new release'}
# Rollback is the same gated update toward the old release; a live new host defers it.
$global:wd_test_head='1111111111111111111111111111111111111111'
$global:wd_test_processes=@([pscustomobject]@{Name='python.exe';CommandLine=$null;ExecutablePath=(Join-Path $new 'python\python.exe')})
Expect-Deferred 'outgoing observer process alive' { Install -Update }
$global:wd_test_processes=@()
Install -Update | Out-Null
$back=Snapshot
if($back.attempt -ne 3 -or $back.starts -ne 3 -or (Release-Of $back.pointer) -ne $old -or $back.store -cne $after.store){throw 'rollback not applied exactly once'}
"handover-and-rollback"
'''


def _repo(tmp_path):
    repo = tmp_path / "repo"
    source = repo / "ops/windows/reboot"
    source.mkdir(parents=True)
    installer = source / "Install-WdCapacityObserver.ps1"
    shutil.copyfile(ROOT / "ops/windows/reboot/Install-WdCapacityObserver.ps1", installer)
    for helper in ("Get-WdInstalledCapacity.ps1", "WdCapacityPythonRuntime.ps1"):
        shutil.copyfile(ROOT / "ops/windows/reboot" / helper, source / helper)
    with (source / "WdCapacityPythonRuntime.ps1").open("a", encoding="utf-8") as runtime_helper:
        runtime_helper.write(r"""
$buildRuntimePlan = ${function:Get-WdCapacityPythonRuntimePlan}
function Get-WdCapacityPythonRuntimePlan {
  param([string]$PythonExecutable)
  if (-not $fixtureRuntimePlans.ContainsKey($PythonExecutable)) {
    $fixtureRuntimePlans[$PythonExecutable] = & $buildRuntimePlan -PythonExecutable $PythonExecutable
  }
  $fixtureRuntimePlans[$PythonExecutable]
}
function Test-WdPythonBootstrap([string]$Directory) {}
""")
    for relative in SOURCES:
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("fixture source " + relative)
    return installer


@pytest.mark.parametrize("host", HOSTS or [None])
@pytest.mark.parametrize("case", ["defer", "intervening_trigger"])
def test_update_stages_first_and_defers_without_any_write_until_a_quiet_window(tmp_path, host, case):
    if host is None:
        pytest.skip("Windows PowerShell unavailable")
    if INSTALLER_PYTHON is None:
        pytest.skip("standard CPython unavailable for the installer fixture")
    installer = _repo(tmp_path)
    harness = tmp_path / "handover.ps1"
    harness.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run([host, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness),
                           "-Installer", str(installer), "-Python", INSTALLER_PYTHON,
                           "-Root", str(tmp_path / "installed"), "-Case", case],
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = proc.stdout.splitlines()
    assert "staged-only" in lines and "handover-and-rollback" in lines
    deferred = [line for line in lines if line.startswith("deferred=")]
    expected = {
        "defer": ["next trigger too close", "next trigger unknown", "task state unavailable",
                  "process list unavailable", "observer-shaped process unobservable"],
        "intervening_trigger": ["task running", "outgoing observer process alive", "outgoing observer process alive"],
    }[case] + ["outgoing observer process alive"]
    assert deferred == ["deferred=" + reason for reason in expected]
