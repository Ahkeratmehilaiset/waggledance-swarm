# SPDX-License-Identifier: Apache-2.0
"""Exercise the launcher against private runs on both Windows PowerShell hosts."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "ops/windows/reboot/WdWakePublisherLifecycle.ps1"

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows publisher lifecycle")

WRAPPER = r"""
param([string]$Tool, [switch]$VerifyPackage, [string[]]$ToolArguments)
$expected = @('--run-directory', $env:WD_FIXTURE_RUN, '--log', $env:WD_FIXTURE_LOG, '--follow')
if ($Tool -cne 'tools/wd_wake_first_publication.py' -or !$VerifyPackage -or
    ($ToolArguments -join '|') -cne ($expected -join '|') -or
    $env:WD_REBOOT_EXPECTED_MANIFEST_HASH -cne $env:WD_FIXTURE_ANCHOR -or
    $env:AGENT_BRIDGE_AGENT -or $env:WD_BRIDGE_PYTHON_WRAPPER) {
    throw 'Fixture wrapper received the wrong invocation'
}
if ($env:WD_FIXTURE_MODE -eq 'setup_failure') { throw 'Fixture child setup failed' }
if ($env:WD_FIXTURE_MODE -eq 'partial_failure') {
    [void][IO.Directory]::CreateDirectory((Join-Path $env:WD_FIXTURE_RUN 'wake-index'))
    throw 'Fixture child failed after partial startup'
}
if ($env:WD_FIXTURE_MODE -eq 'cold') {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while (!(Test-Path -LiteralPath (Join-Path $env:WD_FIXTURE_RUN 'release-test-gate'))) {
        if ($clock.ElapsedMilliseconds -gt 12000) { throw 'Fixture gate timed out' }
        Start-Sleep -Milliseconds 50
    }
}
& $env:WD_FIXTURE_PYTHON -B $env:WD_FIXTURE_PUBLISHER @ToolArguments
"""

PRELUDE = r"""
$ErrorActionPreference = 'Stop'
. $env:WD_FIXTURE_HELPER
$parameters = @{
    BundleRoot = $env:WD_FIXTURE_BUNDLE
    ExpectedManifestHash = $env:WD_FIXTURE_ANCHOR
    FleetDirectory = $env:WD_FIXTURE_RUN
    LogPath = $env:WD_FIXTURE_LOG
}
function Assert-Refused([scriptblock]$Action, [string]$Reason) {
    try { $null = & $Action }
    catch {
        if ($_.Exception.Message -like ('*' + $Reason + '*')) { return }
        throw
    }
    throw "Expected refusal: $Reason"
}
"""


@pytest.fixture(params=["powershell.exe", "pwsh.exe"])
def host(request):
    executable = shutil.which(request.param)
    if not executable:
        pytest.skip(f"{request.param} unavailable")
    return executable


@pytest.fixture
def fleet(tmp_path):
    base = tmp_path / "space's"
    bundle, run = base / ("1" * 40), base / "fleet's run"
    run.mkdir(parents=True)
    package = bundle / "tools-bootstrap/tools"
    package.mkdir(parents=True)
    (bundle / "Invoke-WdBridgePython.ps1").write_text(WRAPPER, encoding="ascii")
    for name in ("wd_wake_waiter_lease.ps1", "wd_wake_guard.ps1"):
        shutil.copyfile(ROOT / "tools" / name, package / name)
    files = {
        file.relative_to(bundle).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
        for file in bundle.rglob("*")
        if file.is_file()
    }
    manifest = json.dumps({"schema_version": 1, "source_commit": bundle.name, "files": files})
    (bundle / "deployment-manifest.json").write_text(manifest, encoding="ascii")
    (run / "wake-fleet.json").write_text(json.dumps({
        "schema": "wd.wake-fleet.v1", "fleet_run_id": run.name,
    }), encoding="utf-8")
    (run / "wake-log-generation.json").write_text(json.dumps({"generation": "d" * 32}), encoding="utf-8")
    log = base / "operator's log.jsonl"
    log.write_bytes(b'{"type":"fixture"}\n')
    return {
        **os.environ,
        "AGENT_BRIDGE_AGENT": "unrelated-fixture-lane",
        "WD_BRIDGE_PYTHON_WRAPPER": "unrelated-fixture-wrapper",
        "WD_FIXTURE_RUN": str(run),
        "WD_FIXTURE_LOG": str(log),
        "WD_FIXTURE_BUNDLE": str(bundle),
        "WD_FIXTURE_ANCHOR": hashlib.sha256(manifest.encode("ascii")).hexdigest(),
        "WD_FIXTURE_PYTHON": sys.executable,
        "WD_FIXTURE_PUBLISHER": str(ROOT / "tools/wd_wake_first_publication.py"),
        "WD_FIXTURE_HELPER": str(HELPER),
        "WD_FIXTURE_MODE": "",
    }


def invoke(host, fleet, script):
    result = subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-Command", PRELUDE + script],
        cwd=ROOT, env=fleet, capture_output=True, text=True, timeout=30,
    )
    run = Path(fleet["WD_FIXTURE_RUN"])
    error_log = run / "wake-publisher.stderr.log"
    # Preserve bootstrap diagnostics in a failed assertion without reading live logs.
    diagnostic = error_log.read_bytes() if error_log.exists() else b""
    assert result.returncode == 0, (result.stdout, result.stderr, diagnostic)


def test_publish_and_stop(host, fleet):
    invoke(host, fleet, r"""
$session = Start-WdWakePublisher @parameters
try {
    $same = Start-WdWakePublisher @parameters
    if (![object]::ReferenceEquals($session, $same)) { throw 'Repeat launch allocated a new owner' }
    Assert-Refused { Stop-WdWakePublisher -Session ([pscustomobject]@{}) -TimeoutMilliseconds 0 } 'not owned'
    $ready = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 10000
    if ($ready.State -cne 'ready' -or $ready.Boundary.snapshot_id -ne 1 -or $ready.Boundary.log.offset -le 0) {
        throw ('Expected first boundary, received ' + ($ready | ConvertTo-Json -Compress))
    }
    $script = {
        $ErrorActionPreference = 'Stop'
        . $env:WD_FIXTURE_HELPER
        try {
            Start-WdWakePublisher -BundleRoot $env:WD_FIXTURE_BUNDLE -ExpectedManifestHash $env:WD_FIXTURE_ANCHOR -FleetDirectory $env:WD_FIXTURE_RUN -LogPath $env:WD_FIXTURE_LOG
        } catch {
            if ($_.Exception.Message -like '*fresh run directory*') { exit 0 }
            throw
        }
        exit 1
    }.ToString()
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($script))
    & ([Diagnostics.Process]::GetCurrentProcess().MainModule.FileName) -NoProfile -NonInteractive -EncodedCommand $encoded
    if ($LASTEXITCODE -ne 0) { throw 'A second launcher adopted the run' }
    Add-Content -LiteralPath $env:WD_FIXTURE_LOG -Value '{"type":"next"}' -Encoding ascii
    $timer = [Diagnostics.Stopwatch]::StartNew()
    do {
        $updated = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 150
        if ($updated.Boundary.snapshot_id -gt 1) { break }
        Start-Sleep -Milliseconds 50
    } while ($timer.ElapsedMilliseconds -lt 6000)
    if ($updated.Boundary.snapshot_id -le 1) { throw 'Follow did not publish the append' }
} finally {
    $stopped = Stop-WdWakePublisher -Session $session -TimeoutMilliseconds 7000
}
if ($stopped.State -cne 'stopped' -or $stopped.ExitCode -ne 0) { throw 'Child did not cooperate' }
Assert-Refused { Start-WdWakePublisher @parameters } 'fresh run directory'
""")
    run = Path(fleet["WD_FIXTURE_RUN"])
    expected = hashlib.sha256(run.name.encode()).hexdigest().upper()
    assert [item.name for item in run.glob("wake-stop-*")] == [f"wake-stop-{expected}"]
    assert json.loads((run / "wake-index/state.json").read_text())["state"] == "stopped"


def test_partial_row_stays_pending_until_completed(host, fleet):
    log = Path(fleet["WD_FIXTURE_LOG"])
    log.write_bytes(b'{"type":"fixture"')
    invoke(host, fleet, r"""
$session = Start-WdWakePublisher @parameters
try {
    $path = Join-Path $env:WD_FIXTURE_RUN 'wake-index/state.json'
    $clock = [Diagnostics.Stopwatch]::StartNew()
    do {
        Start-Sleep -Milliseconds 50
        if ($clock.ElapsedMilliseconds -gt 10000) { throw 'No partial-row observation' }
    } until ((Test-Path -LiteralPath $path) -and (Read-WdWakePublisherJson $path 4096).state -ceq 'awaiting_append')
    $observed = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 100
    if ($observed.State -cne 'pending' -or $observed.Boundary) { throw "Partial row reported $($observed.State)" }
    [IO.File]::AppendAllText($env:WD_FIXTURE_LOG, "}`n")
    $complete = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 10000
    if ($complete.State -cne 'ready' -or $complete.Boundary.log.offset -ne (Get-Item $env:WD_FIXTURE_LOG).Length) {
        throw 'Completed row did not produce the covering boundary'
    }
} finally { Stop-WdWakePublisher -Session $session -TimeoutMilliseconds 7000 }
""")


def test_can_request_stop_during_cold_setup(host, fleet):
    fleet["WD_FIXTURE_MODE"] = "cold"
    invoke(host, fleet, r"""
$session = Start-WdWakePublisher @parameters
try {
    $observed = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 20
    if ($observed.State -cne 'pending') { throw 'Cold setup should report pending' }
    $requested = Stop-WdWakePublisher -Session $session -TimeoutMilliseconds 0
    if ($requested.State -cne 'stop_pending') { throw 'Stop should still be pending in cold setup' }
} finally {
    [IO.File]::WriteAllText((Join-Path $env:WD_FIXTURE_RUN 'release-test-gate'), '')
    $stopped = Stop-WdWakePublisher -Session $session -TimeoutMilliseconds 10000
}
if ($stopped.State -cne 'stopped' -or $stopped.ExitCode -ne 0) { throw 'Cold child did not cooperate' }
""")


@pytest.mark.parametrize("stage", ["setup_failure", "partial_failure"])
def test_failed_child_is_observable_and_not_reused(host, fleet, stage):
    fleet["WD_FIXTURE_MODE"] = stage
    invoke(host, fleet, r"""
$session = Start-WdWakePublisher @parameters
$result = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 10000
if ($result.State -cne 'exited' -or $result.ExitCode -ne 1) { throw 'Expected failed child exit' }
if ((Get-Content -LiteralPath $result.StderrPath -Raw) -notlike '*Fixture child*failed*') {
    throw 'Missing setup diagnostics'
}
Assert-Refused { Start-WdWakePublisher @parameters } 'fresh run directory'
""")
    run = Path(fleet["WD_FIXTURE_RUN"])
    assert (run / "wake-index").is_dir() == (stage == "partial_failure")
    assert (run / "wake-publisher.owner").is_file()
    assert not list(run.glob("wake-stop-*"))


def test_rejects_bad_pin_and_stale_reservation_before_start(host, fleet):
    invoke(host, fleet, r"""
$good = $parameters.ExpectedManifestHash
$parameters.ExpectedManifestHash = '0' * 64
Assert-Refused { Start-WdWakePublisher @parameters } 'external anchor'
$parameters.ExpectedManifestHash = $good
$wrapper = Join-Path $env:WD_FIXTURE_BUNDLE 'Invoke-WdBridgePython.ps1'
[IO.File]::AppendAllText($wrapper, ' ')
Assert-Refused { Start-WdWakePublisher @parameters } 'pin mismatch'
$updated = [IO.File]::ReadAllText($wrapper).TrimEnd(' ')
[IO.File]::WriteAllText($wrapper, $updated)
$owner = Join-Path $env:WD_FIXTURE_RUN 'wake-publisher.owner'
[IO.File]::WriteAllText($owner, 'previous owner')
Assert-Refused { Start-WdWakePublisher @parameters } 'Cannot reserve publisher'
if ([IO.File]::ReadAllText($owner) -cne 'previous owner') { throw 'Reservation overwritten' }
""")
    run = Path(fleet["WD_FIXTURE_RUN"])
    assert not (run / "wake-index").exists()
    assert not (run / "wake-publisher.stderr.log").exists()



def test_packaged_wrapper_preserves_anchor_and_arguments(host, fleet, tmp_path):
    from test_wd_bridge_code_context import HAS_BRIDGE_PYTHON, PWSH, _stage_fake_bundle

    if not PWSH or not HAS_BRIDGE_PYTHON:
        pytest.skip("pinned bridge Python fixture unavailable")
    entrypoint = "tools/wd_wake_first_publication.py"
    bundle = _stage_fake_bundle(
        tmp_path / "pinned's bundle",
        real_files=(entrypoint,),
        real_entrypoints={"wake_first_publication": entrypoint},
    )
    manifest_path = bundle / "deployment-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    probe = bundle / "tools-bootstrap" / entrypoint
    probe.write_text(
        "import json, os, sys\n"
        "print(json.dumps({'args': sys.argv[1:], "
        "'anchor': os.environ['WD_REBOOT_EXPECTED_MANIFEST_HASH']}))\n"
        "sys.exit(17)\n",
        encoding="ascii",
    )
    manifest["files"][f"tools-bootstrap/{entrypoint}"] = hashlib.sha256(probe.read_bytes()).hexdigest()
    for name in ("wd_wake_waiter_lease.ps1", "wd_wake_guard.ps1"):
        relative = f"tools-bootstrap/tools/{name}"
        shutil.copyfile(ROOT / "tools" / name, bundle / relative)
        manifest["files"][relative] = hashlib.sha256((bundle / relative).read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    fleet["WD_FIXTURE_BUNDLE"] = str(bundle)
    fleet["WD_FIXTURE_ANCHOR"] = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    fleet["WD_BRIDGE_BUNDLE_ROOT"] = str(bundle)
    fleet["WD_REBOOT_EXPECTED_MANIFEST_HASH"] = "0" * 64
    fleet["WD_BRIDGE_PYTHON"] = str(tmp_path / "unrelated.exe")
    fleet["WD_BRIDGE_PYTHON_SHA256"] = "0" * 64

    invoke(host, fleet, r"""
$session = Start-WdWakePublisher @parameters
$exited = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 14000
if ($exited.State -cne 'exited' -or $exited.ExitCode -ne 17) { throw 'Pinned wrapper did not forward the exit code' }
$output = Get-Content -LiteralPath $exited.StdoutPath -Raw | ConvertFrom-Json
$expected = @('--run-directory', $env:WD_FIXTURE_RUN, '--log', $env:WD_FIXTURE_LOG, '--follow')
if (($output.args -join '|') -cne ($expected -join '|') -or $output.anchor -cne $env:WD_FIXTURE_ANCHOR) {
    throw 'Pinned interpreter received different paths or manifest anchor'
}
""")
