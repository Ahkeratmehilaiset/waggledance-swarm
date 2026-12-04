# SPDX-License-Identifier: Apache-2.0
"""Use real Windows processes for the Limited/elevated restore exchange."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
LIBRARY = ROOT / "ops/windows/reboot/WdWakeRestoreChannel.ps1"
DIGEST = "AE" * 32


@pytest.mark.skipif(os.name != "nt", reason="Windows paired restore")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
@pytest.mark.parametrize("case", ["ready", "wrong-child", "wrong-parent", "no-ready", "invalid-ready", "preflight-exit"])
def test_restore_digest_and_readiness_bind_both_processes(tmp_path, host, case):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    client = tmp_path / "child.ps1"
    client.write_text(r"""
$ErrorActionPreference = 'Stop'
try {
    if ($env:WD_TEST_CASE -eq 'preflight-exit') { exit 7 }
    . $env:WD_TEST_LIBRARY
    Send-WdWakeRestoreContext -Name $env:WD_TEST_NAME -ParentProcessId ([int]$env:WD_TEST_PARENT) `
        -ContextSha256 $env:WD_TEST_DIGEST -TimeoutMilliseconds ([int]$env:WD_TEST_TIMEOUT)
    exit 0
} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }
""", encoding="utf-8-sig")
    server = r"""
$ErrorActionPreference = 'Stop'
. $env:WD_TEST_LIBRARY
$channel = New-WdWakeRestoreChannel
try {
    $env:WD_TEST_NAME = $channel.Name
    $env:WD_TEST_PARENT = if ($env:WD_TEST_CASE -eq 'wrong-parent') { 0x7fffffff } else { $PID }
    $proc = Start-Process $env:WD_TEST_HOST -ArgumentList @('-NoProfile','-NonInteractive','-File',('"' + $env:WD_TEST_CHILD + '"')) `
        -WindowStyle Hidden -PassThru -RedirectStandardError $env:WD_TEST_ERRORS
    try {
        $null = $proc.Handle
        $childId = if ($env:WD_TEST_CASE -eq 'wrong-child') { $PID } else { $proc.Id }
        try {
            $digest = if ($env:WD_TEST_CASE -eq 'wrong-child') {
                Receive-WdWakeRestoreContext -Channel $channel -ChildProcessId $childId -TimeoutMilliseconds 15000
            } else {
                Receive-WdWakeRestoreChildContext -Channel $channel -Child $proc -TimeoutMilliseconds 15000
            }
            if ($env:WD_TEST_CASE -eq 'preflight-exit') {
                if ($digest -or $channel.Received -or $proc.ExitCode -ne 7) {throw 'Expected early preflight exit'}
            } elseif ($digest -cne $env:WD_TEST_DIGEST) { throw 'Wrong digest' }
            if ($env:WD_TEST_CASE -eq 'ready') { Confirm-WdWakeRestoreReady -Channel $channel }
            if ($env:WD_TEST_CASE -eq 'invalid-ready') { $channel.Pipe.WriteByte(2); $channel.Pipe.Flush() }
            if ($env:WD_TEST_CASE -like 'wrong-*') { throw 'Unexpected successful exchange' }
        } catch {
            if ($env:WD_TEST_CASE -eq 'wrong-child' -and $_ -like '*unexpected client process*') { $channel.Pipe.Dispose() }
            elseif ($env:WD_TEST_CASE -eq 'wrong-parent' -and $_ -like '*closed*') {}
            else {throw}
        }
        if (!$proc.WaitForExit(10000)) {throw 'Restore child did not reach a bounded result'}
        $proc.Refresh()
        if ($null -eq $proc.ExitCode -or (($proc.ExitCode -eq 0) -ne ($env:WD_TEST_CASE -eq 'ready'))) {
            throw "Unexpected child exit $($proc.ExitCode)"
        }
    } finally { $proc.Dispose() }
} finally { $channel.Pipe.Dispose() }
"""
    errors = tmp_path / "child-errors.txt"
    env = dict(os.environ, WD_TEST_LIBRARY=str(LIBRARY), WD_TEST_CHILD=str(client),
               WD_TEST_DIGEST=DIGEST, WD_TEST_CASE=case, WD_TEST_HOST=executable, WD_TEST_ERRORS=str(errors),
               WD_TEST_TIMEOUT="3000" if case == "no-ready" else "15000")
    result = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", server],
                            env=env, text=True, capture_output=True, timeout=30)
    child_error = errors.read_bytes().decode("utf-8-sig", errors="replace") if errors.exists() else ""
    assert result.returncode == 0, (result.stderr, child_error)
    if case == "wrong-parent":
        assert "unexpected server process" in child_error
    if case == "no-ready":
        assert "timed out" in child_error
    if case == "invalid-ready":
        assert "invalid readiness byte" in child_error
