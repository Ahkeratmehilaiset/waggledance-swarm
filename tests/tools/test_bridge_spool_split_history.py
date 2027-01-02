# SPDX-License-Identifier: BUSL-1.1
"""Exercise replay only against synthetic files and private fixture mutexes."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import uuid

import pytest

BIN = Path(__file__).resolve().parents[2] / ".agent-bridge" / "bin"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows queue replay")
FIRST = b'{"type":"message","agent":"fixture","task_id":"a","status":"complete"}\n'
TAIL = FIRST.replace(b'"a"', b'"b"')
NEW = FIRST.replace(b'"a"', b'"c"')
DIGEST = hashlib.sha256(FIRST + TAIL).hexdigest()
TOKEN = f"wd-history-v1-{len(FIRST)}-{len(FIRST + TAIL)}-{DIGEST}"


@pytest.fixture(params=["powershell", "pwsh"])
def replay(request, tmp_path):
    shell = shutil.which(request.param)
    if not shell:
        pytest.skip(f"{request.param} unavailable")
    code = tmp_path / "bin"
    code.mkdir()
    prefix = "Local\\Replay-" + uuid.uuid4().hex
    for name in ("Restore-BridgeSpool", "BridgeNamedMutex", "BridgeLogReader"):
        script = BIN / f"{name}.ps1"
        text = script.read_text(encoding="utf-8-sig")
        (code / script.name).write_text(
            text.replace(r"Global\WaggleDanceBridge", prefix), encoding="utf-8-sig"
        )
    root = tmp_path / "runtime"
    shared = root / "shared"
    (shared / "archive").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("WD_", "AGENT_BRIDGE_"))}
    env["AGENT_BRIDGE_RUNTIME_ROOT"] = str(root)

    def run(row, *, bulk=False, dry=False, during_scan=None, commit=False, retry=False):
        spool = root / "spool"
        ready = spool if bulk else spool / "accepted-v1" / "ready"
        ready.mkdir(parents=True, exist_ok=True)
        leaf = "failed-append-test.jsonl" if bulk else "bridge-wal-v1-" + "c" * 32 + ".jsonl"
        wal = ready / leaf
        if not retry:
            wal.write_bytes(row)
        args = ["-LegacyBulk"] if bulk else [
            "-AcceptedWalLeaf", wal.name, "-ExpectedWalSha256", hashlib.sha256(row).hexdigest()
        ]
        if dry:
            args.append("-DryRun")

        def snapshot():
            return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}

        before = snapshot()
        command = [
            shell, "-NoProfile", "-NonInteractive", "-File", str(code / "Restore-BridgeSpool.ps1"),
            "-BridgeRoot", str(root), *args,
        ]
        hook = tmp_path / "scanning"
        if during_scan:
            env["AGENT_BRIDGE_TEST_CANONICAL_SCAN_READY"] = str(hook)
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                if during_scan:
                    deadline = time.monotonic() + 30
                    while not hook.exists() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    assert hook.exists()
                    changed = during_scan()
                    before[changed] = changed.read_bytes()
                    hook.with_suffix(".release").touch()
                stdout, stderr = proc.communicate(timeout=45)
            finally:
                if proc.poll() is None:
                    proc.kill()
        result = subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
        if commit:
            assert result.returncode == 0, result.stderr
            assert not wal.exists()
            assert (ready.parent / "replayed" / leaf).read_bytes() == row
        else:
            assert snapshot() == before, result
        return result

    return shared, env, run


@pytest.mark.parametrize("row,expected", [(FIRST, "exact duplicate"), (NEW, "would replay")],
                         ids=["duplicate", "new"])
def test_plain_then_split(replay, row, expected):
    shared, env, run = replay
    events = shared / "events.jsonl"
    events.write_bytes(FIRST + TAIL)
    plain = run(row, dry=True)
    assert plain.returncode == 0 and expected in plain.stdout, plain
    (shared / "archive" / f"{DIGEST}.jsonl").write_bytes(FIRST)
    (shared / "events.generation.json").write_text(json.dumps({"generation": TOKEN}))
    events.write_bytes(TAIL)
    env["WD_BRIDGE_EXPECTED_HISTORY"] = TOKEN
    split = run(row, dry=True)
    assert split.returncode == 0 and expected in split.stdout, split.stderr


@pytest.mark.parametrize("case", [
    "missing-pin", "missing-archive", "corrupt", "mismatch", "archive-only", "invalid", "pin-only",
])
def test_refuse_before_mutation(replay, case):
    shared, env, run = replay
    (shared / "events.jsonl").write_bytes(TAIL + NEW[:20] if case == "missing-pin" else TAIL)
    if case not in {"missing-archive", "pin-only", "invalid"}:
        (shared / "archive" / f"{DIGEST.upper()}.jsonl").write_bytes(
            NEW if case == "corrupt" else FIRST
        )
    if case not in {"archive-only", "pin-only"}:
        marker = "legacy" if case == "mismatch" else TOKEN
        (shared / "events.generation.json").write_text(
            "{" if case == "invalid" else json.dumps({"generation": marker})
        )
    if case not in {"missing-pin", "archive-only", "invalid"}:
        env["WD_BRIDGE_EXPECTED_HISTORY"] = TOKEN
    result = run(NEW, bulk=case == "archive-only")
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result


def test_legacy_generation_and_empty_archive(replay):
    shared, _, run = replay
    (shared / "events.jsonl").write_bytes(TAIL)
    (shared / "events.generation.json").write_text('{"generation":"legacy-1"}')
    result = run(NEW, dry=True)
    assert result.returncode == 0 and "would replay" in result.stdout, result


def test_split_marker_appearing_while_scan_unlocked(replay):
    shared, _, run = replay
    (shared / "events.jsonl").write_bytes(TAIL)

    def add_marker():
        marker = shared / "events.generation.json"
        marker.write_text(json.dumps({"generation": TOKEN}))
        return marker

    result = run(NEW, during_scan=add_marker)
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result


def test_multiply_linked_marker_is_unknown(replay):
    shared, _, run = replay
    (shared / "events.jsonl").write_bytes(TAIL)
    marker = shared / "events.generation.json"
    marker.write_text('{"generation":"legacy-1"}')
    os.link(marker, shared / "alias")
    result = run(NEW)
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result


def _seal(shared, env, prefix=FIRST, retained=TAIL):
    digest = hashlib.sha256(prefix + retained).hexdigest()
    pin = f"wd-history-v1-{len(prefix)}-{len(prefix + retained)}-{digest}"
    env["WD_BRIDGE_EXPECTED_HISTORY"] = pin
    (shared / "events.generation.json").write_text(json.dumps({"generation": pin}))
    (shared / "events.jsonl").write_bytes(retained)
    archive = shared / "archive" / f"{digest}.jsonl"
    archive.write_bytes(prefix)
    return archive


@pytest.mark.parametrize("row", [FIRST, TAIL, NEW], ids=["archive", "retained", "new"])
def test_split_commit_and_retry(replay, row):
    shared, env, run = replay
    archive = _seal(shared, env)
    run(row, commit=True)
    assert archive.read_bytes() == FIRST
    assert (shared / "events.jsonl").read_bytes() == TAIL + (NEW if row == NEW else b"")
    retry = run(row, retry=True)
    assert retry.returncode == 0 and "already delivered" in retry.stdout, retry.stderr


def test_append_delta_and_immutable_inputs(replay):
    shared, env, run = replay
    archive = _seal(shared, env)
    events = shared / "events.jsonl"

    def append():
        for path in (archive, shared / "events.generation.json"):
            with pytest.raises(PermissionError):
                path.open("ab").close()
        with events.open("ab") as stream:
            stream.write(NEW)
        return events

    run(NEW, during_scan=append, commit=True)
    assert events.read_bytes() == TAIL + NEW


def test_active_rewrite_outside_tail_anchor(replay):
    shared, env, run = replay
    _seal(shared, env, retained=TAIL * 100)
    events = shared / "events.jsonl"

    def replace_start():
        with events.open("r+b") as stream:
            stream.write(FIRST)
        return events

    result = run(NEW, during_scan=replace_start)
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result


@pytest.mark.parametrize("case", [
    "cut", "size", "retained", "truncated", "torn", "missing-active", "bulk", "archive-link",
])
def test_bad_split_never_repairs_or_archives(replay, case):
    shared, env, run = replay
    prefix = FIRST[:-1] if case == "cut" else FIRST
    retained = TAIL[:-1] if case == "size" else TAIL
    archive = _seal(shared, env, prefix, retained)
    events = shared / "events.jsonl"
    if case == "size":
        events.write_bytes(TAIL)
    elif case == "retained":
        events.write_bytes(FIRST)
    elif case == "truncated":
        archive.write_bytes(FIRST[:-2])
    elif case == "torn":
        events.write_bytes(TAIL + NEW[:20])
    elif case == "missing-active":
        events.unlink()
    elif case == "archive-link":
        os.link(archive, shared / "alias")
    result = run(NEW, bulk=case == "bulk")
    assert result.returncode != 0, result


def test_after_seal_rows_are_keys_but_not_part_of_digest(replay):
    shared, env, run = replay
    _seal(shared, env)
    events = shared / "events.jsonl"
    events.write_bytes(TAIL + NEW)
    run(NEW, commit=True)
    assert events.read_bytes() == TAIL + NEW


def test_retry_cannot_claim_delivery_without_canonical_key(replay):
    shared, env, run = replay
    _seal(shared, env)
    run(NEW, commit=True)
    (shared / "events.jsonl").write_bytes(TAIL)
    result = run(NEW, retry=True)
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result


def test_targeted_native_setup_precedes_publication(replay, tmp_path):
    """Check a fresh process at the boundary, before either publication wait."""
    script = tmp_path / "bin" / "Restore-BridgeSpool.ps1"
    text = script.read_text(encoding="utf-8-sig")
    wait = "try { $publicationAcquired = $publicationMutex.WaitOne(10000) }"
    assert text.count(wait) == 2
    guard = """
    if (-not ('WaggleDance.BridgeTargetedReplayNative' -as [type]) -or
        -not ('WaggleDance.BridgeAppendV1Native' -as [type])) {
        throw 'cold native setup still inside publication fence'
    }
    """
    script.write_text(text.replace(wait, guard + wait, 1), encoding="utf-8-sig")
    shared, env, run = replay
    _seal(shared, env)
    run(NEW, commit=True)
    assert (shared / "events.jsonl").read_bytes() == TAIL + NEW


def _pause_after_split_scan(tmp_path):
    script = tmp_path / "bin" / "Restore-BridgeSpool.ps1"
    text = script.read_text(encoding="utf-8-sig")
    hook = "    Invoke-BridgeCanonicalScanTestHook"
    scan = "    $existingKeys = Get-BridgeCanonicalKeys -Snapshot $canonicalSnapshot -History $history"
    assert text.count(hook + "\n" + scan) == 1
    # Move the existing private fixture barrier past the initial prefix read.
    guard = """
    if ($publicationAcquired -or $appendAcquired -or -not $replayAcquired) {
        throw 'wrong ownership during split history scan'
    }
    """
    script.write_text(text.replace(hook + "\n" + scan, guard + scan + "\n" + hook),
                      encoding="utf-8-sig")
    return text


def test_split_rewrite_after_unlocked_scan(replay, tmp_path):
    """A same-size rewrite after key collection must block WAL retirement."""
    shared, env, run = replay
    events = shared / "events.jsonl"
    original = TAIL * 100
    _seal(shared, env, retained=original)
    _pause_after_split_scan(tmp_path)

    def rewrite():
        assert len(FIRST) == len(TAIL) and len(original) - len(TAIL) > 4096
        with events.open("r+b") as stream:
            stream.write(FIRST)
        return events

    result = run(NEW, during_scan=rewrite)
    assert result.returncode != 0
    assert "active history changed during scan" in result.stderr
    assert events.read_bytes() == FIRST + original[len(TAIL):]


@pytest.mark.parametrize("shell_name", ["powershell", "pwsh"])
def test_wal_byte_equality(shell_name, tmp_path):
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} unavailable")
    probe = tmp_path / "compare.ps1"
    probe.write_text(
        r"""
param([string] $Source)
$ErrorActionPreference = 'Stop'
$tokens = $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Source, [ref]$tokens, [ref]$errors)
if ($errors) { throw $errors[0] }
$batch = @($ast.FindAll({
    param($n)
    $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-ReplayBatch'
}, $true))
if ($batch.Count -ne 1) { throw 'expected one replay entry point' }
$ast = $batch[0].Body
$definition = $ast.EndBlock.Statements | Where-Object {
    $_ -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $_.Name -eq 'Test-BridgeBytesEqual'
}
. ([scriptblock]::Create($definition.Extent.Text))
foreach ($invalid in @($null, [byte[]]::new(0))) {
    foreach ($side in @('Left', 'Right')) {
        $pair = @{Left = [byte[]]@(1); Right = [byte[]]@(1)}
        $pair[$side] = $invalid
        $refused = $false
        try { Test-BridgeBytesEqual @pair } catch { $refused = $true }
        if (-not $refused) { throw "invalid $side accepted" }
    }
}
foreach ($length in @(1, 71, 65537)) {
    $left = [byte[]]::new($length)
    [Random]::new(2324).NextBytes($left)
    $right = $left.Clone()
    if ((Test-BridgeBytesEqual $left $right) -isnot [bool]) { throw 'not boolean' }
    if (-not (Test-BridgeBytesEqual $left $right)) { throw 'equal bytes rejected' }
    foreach ($index in @(0, ($length -shr 1), ($length - 1))) {
        $right[$index] = $left[$index] -bxor 1
        if (Test-BridgeBytesEqual $left $right) { throw "missed mismatch at $index" }
        $right[$index] = $left[$index]
    }
    $longer = [byte[]]::new($length + 1)
    $left.CopyTo($longer, 0)
    if (Test-BridgeBytesEqual $left $longer) { throw 'prefix accepted' }
}
""",
        encoding="utf-8-sig",
    )
    subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(probe),
         str(BIN / "Restore-BridgeSpool.ps1")],
        check=True, timeout=45,
    )


@pytest.mark.parametrize("shell_name", ["powershell", "pwsh"])
def test_wal_buffer_contract(shell_name, tmp_path):
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} unavailable")
    probe = tmp_path / "buffers.ps1"
    probe.write_text(
        r"""
param([string] $Source)
$ErrorActionPreference = 'Stop'
$tokens = $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Source, [ref]$tokens, [ref]$errors)
if ($errors) { throw $errors[0] }
$batch = @($ast.FindAll({
    param($n)
    $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-ReplayBatch'
}, $true))
if ($batch.Count -ne 1) { throw 'expected one replay entry point' }
$ast = $batch[0].Body
$names = @('Read-BridgeWalFile', 'Assert-BridgeEventObjectShape',
           'Get-BridgeSha256Hex', 'Invoke-BridgeTransactionalAppend')
foreach ($node in $ast.EndBlock.Statements) {
    if ($node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -in $names) {
        . ([scriptblock]::Create($node.Extent.Text))
    }
}
$knownEventTypes = @('message')
$file = [IO.FileInfo](Join-Path $PSScriptRoot 'absent.jsonl')
$line = '{"type":"message","agent":"fixture","task_id":"a","status":"complete"}'
$bytes = [Text.Encoding]::UTF8.GetBytes($line + [char]10)
& { . (Join-Path (Split-Path -Parent $Source) 'BridgeLogReader.ps1') }
$wal = Read-BridgeWalFile -File $file -AuditedBytes $bytes
if (![object]::ReferenceEquals($bytes, $wal.Bytes)) { throw 'audited WAL buffer copied' }
if ((Get-BridgeSha256Hex -Bytes ([byte[]]::new(0))) -cne
    'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855') { throw 'empty hash' }
foreach ($params in @(@{}, @{Bytes=$null}, @{Bytes=[byte[]]::new(0)})) {
    try {
        Invoke-BridgeTransactionalAppend -Path $file.FullName -AppendMutexOwned $true @params
        throw 'invalid append accepted'
    } catch { if ($_.Exception.Message -ne 'replay append requires nonempty bytes') { throw } }
    if ($null -eq $params.Bytes) {
        try { Get-BridgeSha256Hex @params; throw 'null hash accepted' }
        catch { if ($_.Exception.Message -ne 'hash input bytes are required') { throw } }
    }
}
if (Test-Path $file.FullName) { throw 'unexpected mutation' }
""",
        encoding="utf-8-sig",
    )
    subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(probe),
         str(BIN / "Restore-BridgeSpool.ps1")],
        check=True, timeout=45,
    )


@pytest.mark.parametrize("shell_name", ["powershell", "pwsh"])
def test_split_prefix_hash_bounds(shell_name, tmp_path):
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} unavailable")
    probe = tmp_path / "prefix.ps1"
    probe.write_text(
        r"""
param([string] $Source)
$ErrorActionPreference = 'Stop'
$tokens = $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Source, [ref]$tokens, [ref]$errors)
if ($errors) { throw $errors[0] }
$batch = @($ast.FindAll({
    param($n)
    $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-ReplayBatch'
}, $true))
if ($batch.Count -ne 1) { throw 'expected one replay entry point' }
$ast = $batch[0].Body
$definition = $ast.EndBlock.Statements | Where-Object {
    $_ -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $_.Name -eq 'Get-BridgeReplayPrefixHash'
}
. ([scriptblock]::Create($definition.Extent.Text))

$bytes = [byte[]]::new(2MB + 17)
[Random]::new(2324).NextBytes($bytes)
$stream = [IO.MemoryStream]::new($bytes, $false)
$sha = [Security.Cryptography.SHA256]::Create()
try {
    foreach ($n in @(0, 1, (1MB - 1), 1MB, (1MB + 1), 2MB, $bytes.Length)) {
        $stream.Position = 13
        $expected = [BitConverter]::ToString($sha.ComputeHash($bytes, 0, $n))
        $actual = Get-BridgeReplayPrefixHash -Stream $stream -Length $n
        if ($actual -cne $expected -or $stream.Position -ne $n) { throw "bad prefix $n" }
    }
    # The final read returns 17 bytes when 18 are still required.
    try {
        Get-BridgeReplayPrefixHash -Stream $stream -Length ($bytes.Length + 1)
        throw 'short prefix accepted'
    } catch {
        if ($_.Exception.Message -notlike '*ended before its captured length*') { throw }
    }
} finally {
    $stream.Dispose()
    $sha.Dispose()
}
""",
        encoding="utf-8-sig",
    )
    subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(probe),
         str(BIN / "Restore-BridgeSpool.ps1")],
        check=True, timeout=45,
    )


@pytest.mark.parametrize("outcome", ["abandoned", "busy"])
def test_split_publication_reacquire_failure(replay, tmp_path, outcome):
    """Refuse a dirty or busy publication fence without retiring the WAL."""
    import ctypes
    from ctypes import wintypes

    shared, env, run = replay
    _seal(shared, env)
    text = _pause_after_split_scan(tmp_path)
    match = re.search(r"'(Local\\Replay-[a-f0-9]{32}AcceptedQueuePublicationV1)'", text)
    assert match and "Global\\WaggleDanceBridge" not in text
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k.OpenMutexW.restype = wintypes.HANDLE
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.ReleaseMutex.argtypes = k.CloseHandle.argtypes = [wintypes.HANDLE]
    ready, finish = threading.Event(), threading.Event()
    errors = []

    def own_publication():
        # SYNCHRONIZE and MUTEX_MODIFY_STATE on the private fixture only.
        handle = k.OpenMutexW(0x100001, False, match.group(1))
        if not handle:
            errors.append(ctypes.WinError(ctypes.get_last_error()))
            ready.set()
            return
        try:
            rc = k.WaitForSingleObject(handle, 1000)
            if rc != 0:
                errors.append(rc)
            ready.set()
            if rc == 0 and outcome == "busy":
                if not finish.wait(60):
                    errors.append("release timeout")
                if not k.ReleaseMutex(handle):
                    errors.append("release failed")
            # Exiting as owner abandons the mutex. Replay still has its own handle.
        finally:
            k.CloseHandle(handle)

    thread = threading.Thread(target=own_publication)

    def occupy():
        thread.start()
        assert ready.wait(8) and not errors, errors
        if outcome == "abandoned":
            thread.join(8)
            assert not thread.is_alive()
        assert (shared / "events.jsonl").read_bytes() == TAIL
        return shared / "events.jsonl"

    try:
        result = run(NEW, during_scan=occupy)
    finally:
        finish.set()
        if thread.ident is not None:
            thread.join(8)
    assert not thread.is_alive() and not errors, errors
    assert result.returncode != 0
    assert f"publication {outcome} after scan" in result.stderr, result.stderr
    assert (shared / "events.jsonl").read_bytes() == TAIL
    # Retry the same untouched WAL only after the refusal.
    env.pop("AGENT_BRIDGE_TEST_CANONICAL_SCAN_READY", None)
    run(NEW, commit=True, retry=True)
    assert (shared / "events.jsonl").read_bytes() == TAIL + NEW


def _pause_with_shared_prefix_lock(tmp_path):
    """Model the proposed early verification only in the private script copy.

    Keep the real commit check. A shared lock blocks ordinary prefix writes
    but cannot certify the bytes through the gap (notably mapped views).
    """
    _pause_after_split_scan(tmp_path)
    script = tmp_path / "bin" / "Restore-BridgeSpool.ps1"
    text = script.read_text(encoding="utf-8-sig")
    hook = "    Invoke-BridgeCanonicalScanTestHook"
    check = "    if ($split) {\n        Assert-BridgeReplayHistoryStable -History"
    assert text.count(hook) == text.count(check) == 1
    acquire = r"""
    Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
using System.Threading;
using Microsoft.Win32.SafeHandles;
public static class TestPrefixLease {
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool LockFileEx(SafeFileHandle h, uint flags, uint reserved,
        uint lo, uint hi, ref NativeOverlapped offset);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool UnlockFileEx(SafeFileHandle h, uint reserved,
        uint lo, uint hi, ref NativeOverlapped offset);
}
"@
    $ov = [Threading.NativeOverlapped]::new()
    $fh = $targetedCanonicalLease.Stream.SafeFileHandle
    $n = [uint32]$canonicalSnapshot.Length
    # Shared, fail immediately. A failed lock must never signal readiness.
    if (-not [TestPrefixLease]::LockFileEx($fh, 1, 0, $n, 0, [ref]$ov)) {
        throw 'shared prefix lock unavailable'
    }
    Assert-BridgeReplayHistoryStable -History $history -Snapshot $canonicalSnapshot `
        -ActiveLease $targetedCanonicalLease
    if ($appendAcquired -or $publicationAcquired -or -not $replayAcquired) {
        throw 'wrong ownership during early verification'
    }
"""
    release = r"""
        if (-not $publicationAcquired -or -not $appendAcquired) { throw 'missing commit locks' }
        if (-not [TestPrefixLease]::UnlockFileEx($fh, 0, $n, 0, [ref]$ov)) {
            throw 'shared prefix unlock failed'
        }
        Write-Output 'prefix lease spanned reacquisition'
"""
    text = text.replace(check, check.replace("{\n", "{" + release))
    script.write_text(text.replace(hook, acquire + hook), encoding="utf-8-sig")


@pytest.mark.parametrize("operation", ["append", "mapped", "truncate"])
def test_split_prefix_lease_gap(replay, tmp_path, operation):
    """Only an append is a valid delta. Refuse changes even after a successful early hash."""
    import mmap

    shared, env, run = replay
    events = shared / "events.jsonl"
    original = TAIL * 100
    assert len(original) - len(FIRST) > 4096
    _seal(shared, env, retained=original)
    _pause_with_shared_prefix_lock(tmp_path)

    def during_gap():
        if operation == "append":
            # The range protects ordinary prefix writes, the no-delete handle
            # prevents replacement, and an independent writer can still append.
            with events.open("r+b", buffering=0) as stream:
                with pytest.raises(PermissionError):
                    stream.write(FIRST)
            alternate = tmp_path / "alternate"
            alternate.write_bytes(FIRST)
            with pytest.raises(PermissionError):
                os.replace(alternate, events)
            with events.open("ab", buffering=0) as stream:
                assert stream.write(NEW) == len(NEW)
        elif operation == "mapped":
            with events.open("r+b") as stream:
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_WRITE) as view:
                    view[:len(FIRST)] = FIRST
                    view.flush()
            assert events.read_bytes() == FIRST + original[len(FIRST):]
        else:
            with events.open("r+b") as stream:
                stream.truncate(len(original) - len(TAIL))
            assert events.read_bytes() == original[:-len(TAIL)]
        return events

    result = run(NEW, during_scan=during_gap, commit=operation == "append")
    assert "prefix lease spanned reacquisition" in result.stdout, result.stderr
    if operation == "append":
        assert "deduped=1" in result.stdout
        assert events.read_bytes() == original + NEW
    else:
        assert result.returncode != 0
        expected = (
            "active history changed during scan" if operation == "mapped"
            else "ended before its captured length"
        )
        assert expected in result.stderr, result.stderr
