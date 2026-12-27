# SPDX-License-Identifier: BUSL-1.1
"""Tests for the opt-in single drain owner lease in Drain-AcceptedBridgeQueue.ps1.

Extracts the REAL Enter-BridgeSingleDrainOwnerLease and Exit-BridgeSingleDrainOwnerLease
PowerShell functions via AST from .agent-bridge/bin/Drain-AcceptedBridgeQueue.ps1 and
substitutes ONLY the mutex name with a per-test random Local\\ mutex inside the test.
Never touches Global\\ mutexes and never executes a live drain.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[2]
DRAIN_PS1 = ROOT / ".agent-bridge" / "bin" / "Drain-AcceptedBridgeQueue.ps1"
MUTEX_PS1 = ROOT / ".agent-bridge" / "bin" / "BridgeNamedMutex.ps1"
PS_EXE = shutil.which("pwsh") or shutil.which("powershell.exe")
HARDCODED_OWNER_MUTEX = r"Global\WaggleDanceBridgeSingleDrainOwnerV1"


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _extract_loader_snippet(local_mutex_name: str) -> str:
    """Build PowerShell snippet loading the REAL AST-extracted helpers with a private Local\\ stub."""
    assert local_mutex_name.startswith("Local\\")
    drain_q = _ps_quote(str(DRAIN_PS1))
    mutex_q = _ps_quote(str(MUTEX_PS1))
    old_q = _ps_quote(HARDCODED_OWNER_MUTEX)
    new_q = _ps_quote(local_mutex_name)
    return f"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. {mutex_q}
$tokens = $null; $errs = $null
$ast = [Management.Automation.Language.Parser]::ParseFile({drain_q}, [ref]$tokens, [ref]$errs)
if ($errs.Count -gt 0) {{ throw 'parse error in Drain-AcceptedBridgeQueue.ps1' }}
$loaded = 0
foreach ($fn in $ast.FindAll({{ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] }}, $false)) {{
    if ($fn.Name -in @('Enter-BridgeSingleDrainOwnerLease', 'Exit-BridgeSingleDrainOwnerLease')) {{
        $body = $fn.Extent.Text.Replace({old_q}, {new_q})
        if ($body -match 'Global\\\\') {{ throw 'Global mutex leaked into test stub' }}
        . ([scriptblock]::Create($body))
        $loaded++
    }}
}}
if ($loaded -ne 2) {{ throw "expected 2 extracted functions, got $loaded" }}
"""


def _run_ps(script: str, *, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    assert PS_EXE is not None
    return subprocess.run(
        [PS_EXE, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_source_invariants_hardcoded_owner_no_bypass_nested_finally() -> None:
    text = DRAIN_PS1.read_text(encoding="utf-8-sig")
    # Opt-in switch only; no external mutex name parameter and no recovery bypass.
    assert "[switch] $SingleDrainOwner" in text
    assert "$SingleDrainOwnerMutexName" not in text
    assert "$RecoverAbandonedSingleDrainOwner" not in text
    assert "$SingleDrainOwnerWaitMs" not in text
    assert HARDCODED_OWNER_MUTEX in text
    # DryRun never acquires the single drain owner lease.
    assert "if (-not $DryRun -and $SingleDrainOwner) {" in text
    # Acquired strictly before publication mutex; released in outer nested finally.
    idx_enter = text.index("$singleDrainOwnerLease = Enter-BridgeSingleDrainOwnerLease")
    idx_pub = text.index("$publicationMutex = New-BridgeNamedMutex")
    assert idx_enter < idx_pub, "lock order inversion"
    assert text.rstrip().endswith(
        "} finally {\n    Exit-BridgeSingleDrainOwnerLease -Lease $singleDrainOwnerLease\n}"
    ) or text.rstrip().endswith(
        "} finally {\r\n    Exit-BridgeSingleDrainOwnerLease -Lease $singleDrainOwnerLease\r\n}"
    )


@contextmanager
def _local_mutex(name: str, *, owned: bool):
    """Use a parent handle so no test waits on an unbounded pipe handshake."""
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    k.ReleaseMutex.argtypes = [wintypes.HANDLE]
    k.ReleaseMutex.restype = wintypes.BOOL
    assert name.startswith("Local\\WdSingleDrain")
    ctypes.set_last_error(0)
    keeper = k.CreateMutexW(None, owned, name)
    error = ctypes.get_last_error()
    if not keeper:
        raise ctypes.WinError(error)
    try:
        if error == 183:
            raise RuntimeError("private mutex name collision")
        try:
            yield
        finally:
            if owned and not k.ReleaseMutex(keeper):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if not k.CloseHandle(keeper):
            raise ctypes.WinError(ctypes.get_last_error())


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_multiprocess_busy_refusal_on_real_extracted_lease() -> None:
    local_name = f"Local\\WdSingleDrainBusy_{uuid.uuid4().hex}"
    with _local_mutex(local_name, owned=True):
        contender = _run_ps(
            _extract_loader_snippet(local_name)
            + """
$lease = $null
try {
    $lease = Enter-BridgeSingleDrainOwnerLease
    Write-Output 'UNEXPECTED_ACQUIRE'
    exit 0
} catch {
    Write-Output ('REFUSED:' + $_.Exception.Message)
    exit 3
} finally {
    Exit-BridgeSingleDrainOwnerLease -Lease $lease
}
"""
        )
        assert contender.returncode == 3, contender.stdout + contender.stderr
        assert "single drain owner lease is busy" in contender.stdout


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_multiprocess_abandoned_refusal_and_clean_release_on_real_extracted_lease() -> None:
    local_name = f"Local\\WdSingleDrainAband_{uuid.uuid4().hex}"
    # Keep one non-owning handle open across holder exit. Otherwise the object
    # disappears and a new, uncontested mutex may be created by the observer.
    with _local_mutex(local_name, owned=False):
        holder = _run_ps(f"""
$ErrorActionPreference = 'Stop'
$m = [System.Threading.Mutex]::OpenExisting({_ps_quote(local_name)})
if (-not $m.WaitOne(0)) {{ throw 'unexpected contention' }}
[Console]::WriteLine('HELD')
[Environment]::Exit(0)
""")
        assert holder.returncode == 0 and holder.stdout.strip() == "HELD", holder.stderr
        observer = _run_ps(_extract_loader_snippet(local_name) + """
$lease = $null
try {
    $lease = Enter-BridgeSingleDrainOwnerLease
    throw 'unexpected acquire'
} catch {
    if ($_.Exception.Message -notlike '*single drain owner lease was abandoned*') { throw }
    Write-Output 'REFUSED_ABANDONED'
} finally {
    Exit-BridgeSingleDrainOwnerLease -Lease $lease
}
""")
        assert observer.returncode == 0, observer.stdout + observer.stderr
        assert observer.stdout.strip() == "REFUSED_ABANDONED"
        # A distinct process must now see clean ownership, without recursion.
        clean = _run_ps(_extract_loader_snippet(local_name) + """
$lease = Enter-BridgeSingleDrainOwnerLease
try { Write-Output 'CLEAN' } finally { Exit-BridgeSingleDrainOwnerLease -Lease $lease }
""")
        assert clean.returncode == 0 and clean.stdout.strip() == "CLEAN", clean.stderr


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_exit_helper_disposes_even_when_release_throws() -> None:
    local_name = f"Local\\WdSingleDrainDisp_{uuid.uuid4().hex}"
    res = _run_ps(
        _extract_loader_snippet(local_name)
        + """
$disposed = $false
$fake = [pscustomobject]@{}
$fake | Add-Member -MemberType ScriptMethod -Name ReleaseMutex -Value { throw 'boom_release' }
$fake | Add-Member -MemberType ScriptMethod -Name Dispose -Value { $script:disposed = $true }
Exit-BridgeSingleDrainOwnerLease -Lease ([pscustomobject]@{ Mutex = $fake; Acquired = $true }) 3>$null
if (-not $script:disposed) { throw 'dispose_not_called' }
Write-Output 'DISPOSED_OK'
"""
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "DISPOSED_OK" in res.stdout


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
@pytest.mark.parametrize("history", [False, True])
def test_non_opted_split_guard_while_publication_is_free(history: bool) -> None:
    """Hold only a private replay mutex as during the publication gap."""
    text = DRAIN_PS1.read_text(encoding="utf-8-sig")
    start = text.index("    if (-not $DryRun -and $null -ne [Environment]::GetEnvironmentVariable('WD_BRIDGE_EXPECTED_HISTORY'))")
    end = text.index("    if (-not (Test-Path -LiteralPath $replayScript", start)
    assert text.index("$splitGuardHeld = $splitGuard.WaitOne(0)") < text.index(
        "$publicationMutex.ReleaseMutex()"
    ) < text.index("& $replayCommand -BridgeRoot") < text.index("$splitGuard.ReleaseMutex()")
    local = f"Local\\WdSingleDrainSplit_{uuid.uuid4().hex}"
    guard = text[start:end].replace(r"Global\WaggleDanceBridgeSpoolReplayV1", local)
    assert local in guard and "Global\\" not in guard
    guard = guard.replace("WD_BRIDGE_EXPECTED_HISTORY", "WD_TEST_SPLIT_HISTORY")
    setup = (
        "$env:WD_TEST_SPLIT_HISTORY = 'private-fixture'"
        if history else "Remove-Item Env:WD_TEST_SPLIT_HISTORY -ErrorAction SilentlyContinue"
    )
    script = f"""
$ErrorActionPreference = 'Stop'
. {_ps_quote(str(MUTEX_PS1))}
{setup}
$DryRun = $false
$SingleDrainOwner = $false
$splitGuard = $null
$splitGuardHeld = $false
try {{
{guard}
    if ($splitGuardHeld) {{ throw 'unexpected second owner' }}
    'NO_SPLIT_GUARD'
}} catch {{
    if ($_.Exception.Message -cne 'split drain deferred: spool replay mutex is busy') {{ throw }}
    'DEFERRED'
}} finally {{
    if ($splitGuardHeld) {{ $splitGuard.ReleaseMutex() }}
    if ($null -ne $splitGuard) {{ $splitGuard.Dispose() }}
}}
"""
    with _local_mutex(local, owned=True):
        proc = _run_ps(script)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ("DEFERRED" if history else "NO_SPLIT_GUARD")
