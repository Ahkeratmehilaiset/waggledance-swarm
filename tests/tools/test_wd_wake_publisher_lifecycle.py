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
if ($env:WD_FIXTURE_MODE -eq 'corrupt_private_sqlite') {
    & $env:WD_FIXTURE_PYTHON -B $env:WD_FIXTURE_FAULT @ToolArguments
    exit $LASTEXITCODE
}
if ($env:WD_FIXTURE_MODE -in @('exit_while_building','exit_after_integrity_failure')) {
    $dir = [IO.Directory]::CreateDirectory((Join-Path $env:WD_FIXTURE_RUN 'wake-index'))
    $state = @{schema='wd.wake-index-state.v1'; state='building'; generation=$env:WD_WAKE_PUBLISHER_GENERATION
               fleet_run_id=$env:WD_WAKE_PUBLISHER_RUN_ID; publisher_pid=$PID}
    if ($env:WD_FIXTURE_MODE -ceq 'exit_after_integrity_failure') {
        $state.state = 'failed'
        $state.error = 'Previously verified prefix changed'
    }
    [IO.File]::WriteAllText((Join-Path $dir.FullName 'state.json'), ($state | ConvertTo-Json -Compress))
    exit 1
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

# Fault injection for a child that fails before it invokes the wrapper. The launcher checks the
# pinned wrapper and closes it, then asks for the next pin; at that request, and only inside
# Start-WdWakePublisher, the wrapper is changed or opened for writing, so the launcher's check
# has passed and the child's own check of the same file cannot.
$wrapperPath = Join-Path $env:WD_FIXTURE_BUNDLE 'Invoke-WdBridgePython.ps1'
$wrapperBytes = [IO.File]::ReadAllBytes($wrapperPath)
$originalPin = ${function:Get-WdWakePublisherPin}
$breakWrapper = ''
$wrapperHandle = $null
function Get-WdWakePublisherPin {
    param($Manifest, [string]$RelativePath)
    $value = & $originalPin $Manifest $RelativePath
    if ($script:breakWrapper -and $RelativePath -like '*wd_wake_waiter_lease.ps1' -and
        (Get-PSCallStack)[1].Command -ceq 'Start-WdWakePublisher') {
        if ($script:breakWrapper -ceq 'locked') { $script:wrapperHandle = [IO.File]::Open($wrapperPath, 'Open', 'ReadWrite', 'ReadWrite') }
        else { [IO.File]::AppendAllText($wrapperPath, ' ') }
        $script:breakWrapper = ''
    }
    return $value
}
function Restore-Wrapper {
    if ($null -ne $script:wrapperHandle) { $script:wrapperHandle.Dispose(); $script:wrapperHandle = $null }
    [IO.File]::WriteAllBytes($wrapperPath, $wrapperBytes)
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
    fault = base / 'synthetic-index-fault.py'
    fault.write_text(f'''import importlib.util, sys
spec = importlib.util.spec_from_file_location('fixture_publisher', {str(ROOT / 'tools/wd_wake_first_publication.py')!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
real_publish = module.publish
def corrupt(index, log, generation):
    index.write_bytes(b'not a sqlite database')
    return real_publish(index, log, generation)
module.publish = corrupt
raise SystemExit(module.main())
''', encoding='utf-8')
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
        "WD_FIXTURE_FAULT": str(fault),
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


@pytest.mark.parametrize("stage", ["exit_while_building", "exit_after_integrity_failure"])
def test_owned_publisher_exit_checks_provenance_and_stop(host, fleet, stage):
    fleet["WD_FIXTURE_MODE"] = stage
    invoke(host, fleet, r"""
$session = Start-WdWakePublisher @parameters
$run = Get-WdWakePublisherOwnedRun $session
if (!$run.Process.WaitForExit(10000)) { throw 'Fixture process did not exit' }
$result = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 0
$expected = $env:WD_FIXTURE_MODE -ceq 'exit_while_building'
if ($result.State -cne 'exited' -or $result.CanonicalEligible -ne $expected) { throw 'Exit classification differs' }
[IO.File]::WriteAllText($run.StopPath, '')
if ((Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 0).CanonicalEligible) { throw 'Stop bypassed' }
""")


def test_invalid_interior_row_can_select_canonical_without_stopping_fleet(host, fleet):
    log = Path(fleet["WD_FIXTURE_LOG"])
    log.write_bytes(b'{"type":"liveness"}\ninvalid\n{"type":"liveness"}\n')
    invoke(host, fleet, r"""
$session = Start-WdWakePublisher @parameters
$run = Get-WdWakePublisherOwnedRun $session
try {
    $result = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 10000
    if (!$result.CanonicalEligible -or $result.State -notin @('failed','exited') -or $result.Boundary) {
        throw 'Verified malformed interior row did not select canonical routing'
    }
    if (!$run.Process.WaitForExit(7000)) { throw 'Publisher stayed alive after permanent coverage failure' }
    $afterExit = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 0
    if (!$afterExit.CanonicalEligible -or $afterExit.State -cne 'exited') { throw 'Coverage reason lost on publisher exit' }
    if (Test-Path -LiteralPath $run.StopPath) { throw 'A publisher error stopped the fleet' }
} finally {
    if (!$run.Process.HasExited) { Stop-WdWakePublisher -Session $session -TimeoutMilliseconds 7000 }
}
""")


def test_private_sqlite_failure_selects_canonical_without_stopping_fleet(host, fleet):
    fleet['WD_FIXTURE_MODE'] = 'corrupt_private_sqlite'
    invoke(host, fleet, r"""
$session = Start-WdWakePublisher @parameters
$run = Get-WdWakePublisherOwnedRun $session
try {
    $result = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 10000
    if (!$result.CanonicalEligible -or $result.State -cne 'failed' -or $result.Boundary) {
        throw 'Verified private SQLite failure did not select canonical routing'
    }
    $statePath = Join-Path $run.Directory 'wake-index/state.json'
    $state = Read-WdWakePublisherJson $statePath 4096
    if ($state.failure_kind -cne 'index_store_unavailable') { throw 'Missing index-local attestation' }
    if (Test-Path -LiteralPath $run.StopPath) { throw 'An index-store error stopped the fleet' }
    $originalState = [IO.File]::ReadAllBytes($statePath)
    try {
        foreach ($field in @('fleet_run_id', 'generation', 'publisher_pid', 'failure_kind')) {
            $bad = [Text.Encoding]::UTF8.GetString($originalState) | ConvertFrom-Json
            switch ($field) {
                'fleet_run_id' { $bad.fleet_run_id = 'another-run' }
                'generation' { $bad.generation = 'a' * 32 }
                'publisher_pid' { $bad.publisher_pid = 0 }
                'failure_kind' { $bad.failure_kind = 'unknown_failure' }
            }
            [IO.File]::WriteAllText($statePath, ($bad | ConvertTo-Json -Compress -Depth 8))
            if ((Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 0).CanonicalEligible) {
                throw ('State conflict bypassed: ' + $field)
            }
        }
    } finally { [IO.File]::WriteAllBytes($statePath, $originalState) }
    $generationPath = Join-Path $run.Directory 'wake-log-generation.json'
    $original = [IO.File]::ReadAllBytes($generationPath)
    try {
        [IO.File]::WriteAllText($generationPath, '{"generation":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}')
        $conflict = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 0
        if ($conflict.CanonicalEligible) { throw 'Generation conflict bypassed by index failure' }
    } finally { [IO.File]::WriteAllBytes($generationPath, $original) }
} finally {
    if (!$run.Process.HasExited) { $stopResult = Stop-WdWakePublisher -Session $session -TimeoutMilliseconds 7000 }
}
if ($stopResult.State -cne 'stopped' -or $stopResult.CanonicalEligible) { throw 'Stop bypassed' }
""")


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
    if ($observed.State -cne 'pending' -or $observed.Boundary -or !$observed.CanonicalEligible -or !$observed.Rebuilding) { throw "Partial row reported $($observed.State)" }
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
    if ($observed.State -cne 'pending' -or !$observed.CanonicalEligible -or $observed.Rebuilding) { throw 'Valid cold timeout should permit canonical reading' }
    $generationPath = Join-Path $env:WD_FIXTURE_RUN 'wake-log-generation.json'
    $original = [IO.File]::ReadAllBytes($generationPath)
    try {
        [IO.File]::WriteAllText($generationPath, '{"generation":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}')
        $changed = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 0
        if ($changed.State -cne 'failed' -or $changed.CanonicalEligible) { throw 'Changed generation must fail closed' }
    } finally { [IO.File]::WriteAllBytes($generationPath, $original) }
    $requested = Stop-WdWakePublisher -Session $session -TimeoutMilliseconds 0
    if ($requested.State -cne 'stop_pending' -or $requested.CanonicalEligible) { throw 'Stop should still be pending in cold setup' }
    $afterStop = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 0
    if ($afterStop.CanonicalEligible) { throw 'Stop must take precedence over a readiness timeout' }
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
if ($result.State -cne 'exited' -or $result.ExitCode -ne 1 -or $result.CanonicalEligible) { throw 'Expected failed child exit' }
if ((Get-Content -LiteralPath $result.StderrPath -Raw) -notlike '*Fixture child*failed*') {
    throw 'Missing setup diagnostics'
}
# The wrapper was invoked: the exit code is all there is, and it is no word about a publisher.
$run = Get-WdWakePublisherOwnedRun $session
if ($result.Detail -or $null -ne (Get-WdWakePublisherNotInvoked $run) -or
    $null -ne (Get-WdWakePublisherBootstrapEnd $run.Directory $run.RunId $run.Generation)) { throw 'A failed wrapper left a receipt' }
Assert-Refused { Start-WdWakePublisher @parameters } 'fresh run directory'
""")
    run = Path(fleet["WD_FIXTURE_RUN"])
    assert not list(run.glob("wake-publisher.bootstrap-end*"))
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
# A receipt that is there before the start is not this child's: nothing is started over it.
$receipt = Join-Path $env:WD_FIXTURE_RUN 'wake-publisher.bootstrap-end.json'
foreach ($stale in $receipt, ($receipt + '.tmp')) {
    [IO.File]::WriteAllText($stale, '{}')
    Assert-Refused { Start-WdWakePublisher @parameters } 'fresh run directory'
    [IO.File]::Delete($stale)
}
if (Test-Path -LiteralPath (Join-Path $env:WD_FIXTURE_RUN 'wake-publisher.owner')) { throw 'Reserved over a stale receipt' }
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


@pytest.mark.parametrize("fault", ["changed", "locked"])
def test_child_that_never_reached_the_wrapper_leaves_its_own_receipt(host, fleet, fault):
    fleet["WD_FIXTURE_FAULT"] = fault
    invoke(host, fleet, r"""
$breakWrapper = $env:WD_FIXTURE_FAULT
$session = Start-WdWakePublisher @parameters
$run = Get-WdWakePublisherOwnedRun $session
if (!$run.Process.WaitForExit(20000)) { throw 'Child did not end' }
$result = Wait-WdWakePublisherReady -Session $session -TimeoutMilliseconds 0
Restore-Wrapper
$diagnostic = [IO.File]::ReadAllText($result.StderrPath).TrimEnd()
if ($env:WD_FIXTURE_FAULT -ceq 'locked') {
    if (!$diagnostic.Contains($wrapperPath)) { throw 'Missing locked wrapper path in diagnostics' }
} elseif ($diagnostic -cne 'Publisher wrapper changed before child setup') { throw 'Missing changed wrapper diagnostic' }
# Stderr retains the full error. The receipt deliberately keeps only its first 300 characters.
$expected = $diagnostic.Substring(0, [Math]::Min(300, $diagnostic.Length))
if ($result.State -cne 'exited' -or $result.ExitCode -ne 1 -or
    $result.Detail -cne ('the child ended before it invoked the wrapper: ' + $expected)) {
    throw ('Unexpected result: ' + ($result | ConvertTo-Json -Compress))
}
$end = Get-WdWakePublisherBootstrapEnd $run.Directory $run.RunId $run.Generation
if ($null -eq $end -or $end.child_pid -ne $run.Process.Id -or
    $end.child_start_ticks -cne [string]$run.Process.StartTime.ToUniversalTime().Ticks -or
    $end.fleet_run_id -cne $run.RunId -or $end.generation -cne ('d' * 32) -or $end.reason -cne $expected) { throw 'Receipt does not name this child' }
if ($null -eq (Get-WdWakePublisherNotInvoked $run)) { throw 'Launcher does not see its own child receipt' }
# The same receipt is no evidence for another run or generation.
Assert-Refused { Get-WdWakePublisherBootstrapEnd $run.Directory 'another run' $run.Generation } 'Invalid publisher bootstrap receipt'
Assert-Refused { Get-WdWakePublisherBootstrapEnd $run.Directory $run.RunId ('e' * 32) } 'Invalid publisher bootstrap receipt'
Assert-Refused { Start-WdWakePublisher @parameters } 'Cannot reuse publisher'
""")
    run = Path(fleet["WD_FIXTURE_RUN"])
    receipt = json.loads((run / "wake-publisher.bootstrap-end.json").read_text(encoding="utf-8"))
    assert sorted(receipt) == ["child_pid", "child_start_ticks", "fleet_run_id", "generation", "outcome", "reason", "schema"]
    assert receipt["schema"] == "wd.wake-publisher-bootstrap-end.v1" and receipt["outcome"] == "wrapper_not_invoked"
    # Nothing of a wrapper run exists: its output was never opened and no index was made.
    assert not (run / "wake-publisher.stdout.log").exists()
    assert not (run / "wake-index").exists()
    assert not (run / "wake-publisher.bootstrap-end.json.tmp").exists()
    assert not list(run.glob("wake-stop-*"))


def test_bootstrap_receipt_is_read_only_whole_and_for_its_run(host, fleet):
    invoke(host, fleet, r"""
$run = $env:WD_FIXTURE_RUN
$name = [IO.Path]::GetFileName($run)
$path = Join-Path $run 'wake-publisher.bootstrap-end.json'
$generation = 'd' * 32
if ($null -ne (Get-WdWakePublisherBootstrapEnd $run $name $generation)) { throw 'A receipt without a file' }
$good = [ordered]@{schema='wd.wake-publisher-bootstrap-end.v1'; fleet_run_id=$name; generation=$generation; child_pid=4321
    child_start_ticks='639000000000000000'; outcome='wrapper_not_invoked'; reason='fixture'}
$text = $good | ConvertTo-Json -Compress
[IO.File]::WriteAllText($path, $text)
$read = Get-WdWakePublisherBootstrapEnd $run $name $generation
if ($read.child_pid -ne 4321 -or $read.child_start_ticks -cne '639000000000000000') { throw 'Good receipt not read' }
$bad = [ordered]@{
    'half written' = $text.Substring(0, [int]($text.Length / 2))
    'empty' = ''
    'a list' = '[' + $text + ']'
    'too large' = $text.Replace('fixture', 'f' * 5000)
    'another schema' = { $c = [ordered]@{} + $good; $c.schema = 'wd.wake-publisher-bootstrap-end.v2'; $c }
    'another outcome' = { $c = [ordered]@{} + $good; $c.outcome = 'wrapper_failed'; $c }
    'another run' = { $c = [ordered]@{} + $good; $c.fleet_run_id = 'another run'; $c }
    'run in another case' = { $c = [ordered]@{} + $good; $c.fleet_run_id = $name.ToUpperInvariant(); $c }
    'another generation' = { $c = [ordered]@{} + $good; $c.generation = 'e' * 32; $c }
    'child number as text' = { $c = [ordered]@{} + $good; $c.child_pid = '4321'; $c }
    'child number zero' = { $c = [ordered]@{} + $good; $c.child_pid = 0; $c }
    'start time as a number' = { $c = [ordered]@{} + $good; $c.child_start_ticks = 639000000000000000; $c }
    'start time too short' = { $c = [ordered]@{} + $good; $c.child_start_ticks = '63900000000000000'; $c }
    'no reason' = { $c = [ordered]@{} + $good; $c.Remove('reason'); $c }
    'one member more' = { $c = [ordered]@{} + $good; $c.invoked = $false; $c }
    'reason as a number' = { $c = [ordered]@{} + $good; $c.reason = 1; $c }
}
foreach ($case in $bad.Keys) {
    $value = $bad[$case]
    [IO.File]::WriteAllText($path, $(if ($value -is [string]) { $value } else { (& $value) | ConvertTo-Json -Compress }))
    $refused = $false
    try { $null = Get-WdWakePublisherBootstrapEnd $run $name $generation } catch { $refused = $true }
    if (!$refused) { throw "Receipt accepted: $case" }
}
""")
