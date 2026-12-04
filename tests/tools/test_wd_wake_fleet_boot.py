# SPDX-License-Identifier: Apache-2.0
"""Exercise the fleet launcher's generation publication with an isolated bundle."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "ops/windows/reboot/start-wd-all.ps1"


def test_fleet_generation_precedes_consumers_and_follows_dry_run():
    source = LAUNCHER.read_text(encoding="utf-8")
    publish = source.index("  Initialize-WdFleetWakeGeneration -BundleRoot")
    assert source.index("DRY RUN: no updates") < source.index("$mutexAcquired = Enter-WdFleetRebootMutex") < publish
    assert publish < source.index("$conversationProcess = Start-WdBridgeConversationWindow")
    assert publish < source.index("foreach ($state in $laneStates)", publish)


@pytest.mark.skipif(os.name != "nt", reason="Windows fleet launcher")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_fleet_publishes_only_from_pinned_bundle(host, tmp_path):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    tools = tmp_path / "bundle/tools-bootstrap/tools"
    tools.mkdir(parents=True)
    env = {**os.environ, "WD_FIXTURE": str(tmp_path), "WD_LAUNCHER": str(LAUNCHER)}
    for label, name in (("GUARD", "wd_wake_guard.ps1"), ("LEASE", "wd_wake_waiter_lease.ps1")):
        data = (ROOT / "tools" / name).read_bytes()
        (tools / name).write_bytes(data)
        env["WD_" + label] = hashlib.sha256(data).hexdigest().upper()
    (tmp_path / "log").mkdir()
    script = r"""
$ErrorActionPreference = 'Stop'
$tree = [Management.Automation.Language.Parser]::ParseFile($env:WD_LAUNCHER,[ref]$null,[ref]$null)
foreach ($name in 'Assert-WdFleetPathWithoutReparse','Initialize-WdFleetWakeGeneration') {
    $fn = $tree.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq $name},$true)
    if (!$fn) {throw "missing $name"}
    . ([scriptblock]::Create($fn.Extent.Text))
}
$bundle = Join-Path $env:WD_FIXTURE 'bundle'
$guard = 'tools-bootstrap/tools/wd_wake_guard.ps1'
$lease = 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
$pins = [pscustomobject]@{$guard=$env:WD_GUARD; $lease=$env:WD_LEASE}
$boot = @{BundleRoot=$bundle; FilePins=$pins; HandshakeDirectory=(Join-Path $env:WD_FIXTURE 'run-one'); LogDirectory=(Join-Path $env:WD_FIXTURE 'log')}
Initialize-WdFleetWakeGeneration @boot
$file = Join-Path $boot.HandshakeDirectory 'wake-log-generation.json'
$record = [IO.File]::ReadAllText($file) | ConvertFrom-Json
if ($record.generation -cnotmatch '^[0-9a-f]{32}$') {throw 'bad generation'}
$failed = $false
try { Initialize-WdFleetWakeGeneration @boot } catch { $failed = $true }
if (!$failed -or ([IO.File]::ReadAllText($file)|ConvertFrom-Json).generation -cne $record.generation) {throw 'replaced an existing run'}
foreach ($name in $guard,$lease) {
    $boot.HandshakeDirectory = Join-Path $env:WD_FIXTURE 'bad-run'
    $pin = $pins.$name
    $pins.$name = '0' * 64
    $failed = $false
    try { Initialize-WdFleetWakeGeneration @boot } catch { $failed = $true }
    if (!$failed -or (Test-Path -LiteralPath $boot.HandshakeDirectory)) {throw 'unverified input accepted or left state'}
    $pins.$name = $pin
}
"""
    proc = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                          env=env, capture_output=True, text=True, timeout=40)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert list((tmp_path / "log").iterdir()) == []
