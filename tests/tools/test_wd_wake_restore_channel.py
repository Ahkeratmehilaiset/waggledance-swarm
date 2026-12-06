# SPDX-License-Identifier: Apache-2.0
"""Use real Windows processes for the Limited/elevated restore exchange."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
LIBRARY = ROOT / "ops/windows/reboot/WdWakeRestoreChannel.ps1"
RUN = "paired-run"
GENERATION = "a" * 32
NAMES = ("wake-log-generation.json", "wake-fleet.json", "wake-supervised-watchers.json")


def _records(run_directory, case):
    generation = ('{"generation":"%s"}' % GENERATION).encode("ascii")
    fleet = json.dumps({"schema": "wd.wake-fleet.v1", "fleet_run_id": RUN, "lanes": []},
                       separators=(",", ":")).encode()
    fleet_hash = hashlib.sha256(fleet).hexdigest().upper()
    context_run = "another-run" if case == "other-run" else RUN
    context = json.dumps({"schema": "wd.supervised-wake.v1", "fleet_directory": str(run_directory),
                          "fleet_run_id": context_run, "log_generation": GENERATION, "lanes": [],
                          "fleet_record_sha256": fleet_hash}, separators=(",", ":")).encode()
    if case == "oversized":
        fleet = fleet + b" " * 70000
    digest = hashlib.sha256(context).hexdigest().upper()
    if case == "tampered-digest":
        digest = "0" * 64
    return [generation, fleet, context], digest


@pytest.mark.skipif(os.name != "nt", reason="Windows paired restore")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
@pytest.mark.parametrize(("frame", "route_aware", "expected"), [
    (1, False, "legacy"), (1, True, "indexed"), (3, True, "canonical"),
    (3, False, "rejected"), (2, True, "rejected"),
])
def test_publisher_readiness_frame_gets_its_own_budget(host, frame, route_aware, expected):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    # A private same-process peer isolates the sender and its read timeout. The
    # real byte exchange and separate process identities are exercised below.
    script = r"""
$ErrorActionPreference = 'Stop'
. $env:WD_TEST_LIBRARY
$channel = New-WdWakeRestoreChannel
try {
    $connection = $channel.Pipe.WaitForConnectionAsync()
    function Read-WdWakeRestoreFrame($Pipe, $Length, $Clock, $TimeoutMilliseconds) {
        if ($Length -ne 1 -or $TimeoutMilliseconds -ne 630000) {throw 'Wrong readiness frame budget'}
        return ,([byte[]]@([byte]::Parse($env:WD_TEST_FRAME)))
    }
    try {
        $route = Send-WdWakeRestoreContext -Name $channel.Name -ParentProcessId $PID -ContextSha256 ('A'*64) `
            -LogGenerationRecord ([byte[]]@(1)) -FleetRecord ([byte[]]@(2)) -WatcherContext ([byte[]]@(3)) `
            -TimeoutMilliseconds 1000 -ReadyFrameTimeoutMilliseconds 630000 -ReturnRoute:($env:WD_TEST_ROUTE -eq 'yes')
    } catch {
        if ($_ -notlike '*invalid readiness byte*') { throw }
        $route = 'rejected'
    }
    if ($null -eq $route) { $route = 'legacy' }
    if ($route -cne $env:WD_TEST_EXPECTED) {throw "Unexpected route: $route"}
    if (!$connection.Wait(1000)) {throw 'Private context did not connect'}
} finally { $channel.Pipe.Dispose() }
"""
    result = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                            env=dict(os.environ, WD_TEST_LIBRARY=str(LIBRARY), WD_TEST_FRAME=str(frame),
                                     WD_TEST_ROUTE="yes" if route_aware else "no", WD_TEST_EXPECTED=expected),
                            capture_output=True, text=True,
                            timeout=20)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows paired restore")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
@pytest.mark.parametrize("case", ["ready", "wrong-child", "wrong-parent", "no-ready", "invalid-ready", "preflight-exit",
                                  "tampered-digest", "other-run", "oversized", "existing-different", "existing-same",
                                  "aliased-root"])
def test_restore_records_and_readiness_bind_both_processes(tmp_path, host, case):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    handshakes = tmp_path / "handshakes"
    run_directory = handshakes / RUN
    records, digest = _records(run_directory, case)
    for name, data in zip(NAMES, records):
        (tmp_path / ("sent-" + name)).write_bytes(data)
    if case in ("existing-different", "existing-same"):
        run_directory.mkdir(parents=True)
        (run_directory / NAMES[1]).write_bytes(records[1] + (b" " if case == "existing-different" else b""))
    if case == "aliased-root":
        target = tmp_path / "elsewhere"
        target.mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(handshakes), str(target)], check=True, capture_output=True)
    client = tmp_path / "child.ps1"
    client.write_text(r"""
$ErrorActionPreference = 'Stop'
try {
    if ($env:WD_TEST_CASE -eq 'preflight-exit') { exit 7 }
    . $env:WD_TEST_LIBRARY
    if ($env:WD_TEST_CASE -eq 'oversized') {
        # A child that skips its own length check: the parent must still refuse the frame.
        function Get-WdWakeRestoreRecordLimits { return @(4096, 1048576, 65536) }
    }
    $sent = Join-Path $env:WD_TEST_ROOT 'sent-'
    Send-WdWakeRestoreContext -Name $env:WD_TEST_NAME -ParentProcessId ([int]$env:WD_TEST_PARENT) `
        -ContextSha256 $env:WD_TEST_DIGEST -TimeoutMilliseconds ([int]$env:WD_TEST_TIMEOUT) `
        -LogGenerationRecord ([IO.File]::ReadAllBytes($sent + 'wake-log-generation.json')) `
        -FleetRecord ([IO.File]::ReadAllBytes($sent + 'wake-fleet.json')) `
        -WatcherContext ([IO.File]::ReadAllBytes($sent + 'wake-supervised-watchers.json'))
    exit 0
} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }
""", encoding="utf-8-sig")
    server = r"""
$ErrorActionPreference = 'Stop'
. $env:WD_TEST_LIBRARY
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
try {
    [IO.File]::WriteAllText((Join-Path $env:WD_TEST_ROOT 'parent.json'), (@{pid=$PID; user=$identity.User.Value
        administrator=[Security.Principal.WindowsPrincipal]::new($identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)} | ConvertTo-Json -Compress))
} finally { $identity.Dispose() }
$channel = New-WdWakeRestoreChannel
$refusal = ''
try {
    $env:WD_TEST_NAME = $channel.Name
    $env:WD_TEST_PARENT = if ($env:WD_TEST_CASE -eq 'wrong-parent') { 0x7fffffff } else { $PID }
    $proc = Start-Process $env:WD_TEST_HOST -ArgumentList @('-NoProfile','-NonInteractive','-File',('"' + $env:WD_TEST_CHILD + '"')) `
        -WindowStyle Hidden -PassThru -RedirectStandardError $env:WD_TEST_ERRORS
    try {
        $null = $proc.Handle
        $childId = if ($env:WD_TEST_CASE -eq 'wrong-child') { $PID } else { $proc.Id }
        $destination = @{FleetDirectory=$env:WD_TEST_RUN_DIRECTORY; FleetRunId=$env:WD_TEST_RUN}
        try {
            $digest = if ($env:WD_TEST_CASE -eq 'wrong-child') {
                Receive-WdWakeRestoreContext -Channel $channel -ChildProcessId $childId -TimeoutMilliseconds 15000 @destination
            } else {
                Receive-WdWakeRestoreChildContext -Channel $channel -Child $proc -TimeoutMilliseconds 15000 @destination
            }
            if ($env:WD_TEST_CASE -eq 'preflight-exit') {
                if ($digest -or $channel.Received -or $proc.ExitCode -ne 7) {throw 'Expected early preflight exit'}
            } elseif ($digest -cne $env:WD_TEST_DIGEST) { throw 'Wrong digest' }
            if ($env:WD_TEST_CASE -in 'ready','existing-same') { Confirm-WdWakeRestoreReady -Channel $channel }
            if ($env:WD_TEST_CASE -eq 'invalid-ready') { $channel.Pipe.WriteByte(2); $channel.Pipe.Flush() }
            if ($env:WD_TEST_CASE -like 'wrong-*') { throw 'Unexpected successful exchange' }
        } catch {
            if ($env:WD_TEST_CASE -eq 'wrong-child' -and $_ -like '*unexpected client process*') { $channel.Pipe.Dispose() }
            elseif ($env:WD_TEST_CASE -eq 'wrong-parent' -and $_ -like '*closed*') {}
            elseif ($env:WD_TEST_CASE -in 'tampered-digest','other-run','oversized','existing-different','aliased-root') {
                $refusal = $_.Exception.Message
                $channel.Pipe.Dispose()
            }
            else {throw}
        }
        if (!$proc.WaitForExit(10000)) {throw 'Restore child did not reach a bounded result'}
        $proc.Refresh()
        if ($null -eq $proc.ExitCode -or (($proc.ExitCode -eq 0) -ne ($env:WD_TEST_CASE -in 'ready','existing-same'))) {
            throw "Unexpected child exit $($proc.ExitCode)"
        }
    } finally { $proc.Dispose() }
} finally { $channel.Pipe.Dispose() }
[IO.File]::WriteAllText((Join-Path $env:WD_TEST_ROOT 'refusal.txt'), $refusal)
"""
    errors = tmp_path / "child-errors.txt"
    env = dict(os.environ, WD_TEST_LIBRARY=str(LIBRARY), WD_TEST_CHILD=str(client), WD_TEST_ROOT=str(tmp_path),
               WD_TEST_DIGEST=digest, WD_TEST_CASE=case, WD_TEST_HOST=executable, WD_TEST_ERRORS=str(errors),
               WD_TEST_RUN=RUN, WD_TEST_RUN_DIRECTORY=str(run_directory),
               WD_TEST_TIMEOUT="3000" if case == "no-ready" else "15000")
    result = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", server],
                            env=env, text=True, capture_output=True, timeout=30)
    child_error = errors.read_bytes().decode("utf-8-sig", errors="replace") if errors.exists() else ""
    assert result.returncode == 0, (result.stderr, child_error)
    parent = json.loads((tmp_path / "parent.json").read_text(encoding="utf-8-sig"))
    assert parent["administrator"] is False
    refusal = (tmp_path / "refusal.txt").read_text(encoding="utf-8-sig")
    expected_refusal = {
        "tampered-digest": "does not match the external anchor",
        "other-run": "does not match the selected fleet run",
        "oversized": "invalid record length",
        "existing-different": "already has a different wake-fleet.json",
        "aliased-root": "is aliased",
    }.get(case)
    if expected_refusal:
        assert expected_refusal in refusal
    else:
        assert refusal == ""
    written = [run_directory / name for name in NAMES]
    if case in ("ready", "existing-same", "invalid-ready", "no-ready"):
        # Written by this Limited parent before readiness, byte for byte as sent.
        assert [path.read_bytes() for path in written] == records
        assert not [p for p in run_directory.iterdir() if p.name not in NAMES]
    elif case == "existing-different":
        assert not written[2].exists() and written[1].read_bytes() == records[1] + b" "
    elif case == "aliased-root":
        assert not any((tmp_path / "elsewhere").iterdir())
    else:
        assert not run_directory.exists()
    if case == "wrong-parent":
        assert "unexpected server process" in child_error
    if case == "no-ready":
        assert "timed out" in child_error
    if case == "invalid-ready":
        assert "invalid readiness byte" in child_error
