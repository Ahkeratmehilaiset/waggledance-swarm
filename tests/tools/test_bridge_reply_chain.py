# SPDX-License-Identifier: BUSL-1.1
"""Verified PowerShell 5.1 and 7 reply-index reads over rolling sealed segment chains.

Exercises BridgeReplyIndex.ps1 and BridgeVerifiedChain.ps1 against the exact
WD_BRIDGE_EXPECTED_HISTORY chain pin exported by BridgeCodeContext.ps1:

    wd-history-chain-v1-<sealed>-<head>|<file_identity>|<offset>|<prefix_sha256>

Every test runs on both Windows PowerShell 5.1 and PowerShell 7 (skipped only
when a host is not installed), using synthetic fixtures under pytest's temp dir
with live bridge environment variables scrubbed. Batch PowerShell runners keep
C# Add-Type compilation to one pass per host while dedicated cold -File checks
verify standalone script startup, exit codes, and stderr diagnostics.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Callable

import pytest

from test_wd_reboot_bundle import ROOT, WINDOWS_POWERSHELL
from tools import bridge_segment_chain as segment_chain
from waggledance.core import bridge_log_reader as bridge_reader

BIN = ROOT / ".agent-bridge" / "bin"
PWSH = shutil.which("pwsh")
HOSTS = [
    pytest.param(
        WINDOWS_POWERSHELL,
        id="powershell",
        marks=pytest.mark.skipif(
            WINDOWS_POWERSHELL is None,
            reason="Windows PowerShell 5.1 is not installed",
        ),
    ),
    pytest.param(
        PWSH,
        id="pwsh",
        marks=pytest.mark.skipif(
            PWSH is None,
            reason="PowerShell 7 (pwsh) is not installed",
        ),
    ),
]

PIN_ENV = "WD_BRIDGE_EXPECTED_HISTORY"
LEAD = "codex-lead-1"
WORKER = "codex-tools-1"
RID = "synthetic-chain-index-r1"
RID2 = "synthetic-chain-index-r2"
REFUSED = "cannot be inferred"

QUESTION = dict(
    ts_utc="2026-09-18T07:30:01Z",
    agent=LEAD,
    agent_uuid="lead-uuid",
    session_id="lead-session",
    run_id="lead-run",
    to=WORKER,
    type="wake_request",
    status="request",
    task_id="fixture/chain-request",
    message="chain request 1",
    request_id=RID,
    request_digest="digest-r1",
    payload=dict(
        nonce="v2",
        expected_responders={
            WORKER: dict(
                agent_uuid="tools-uuid",
                session_id="tools-session",
                run_id="tools-run",
            )
        },
    ),
)
REPLY = dict(
    ts_utc="2026-09-18T07:30:02Z",
    agent=WORKER,
    agent_uuid="tools-uuid",
    session_id="tools-session",
    run_id="tools-run",
    to=LEAD,
    type="message",
    status="answered",
    task_id="fixture/chain-request",
    payload=dict(nonce="v2", request_ts_utc=QUESTION["ts_utc"]),
    in_reply_to_request_id=RID,
    in_reply_to_request_digest="digest-r1",
    in_reply_to_requester={
        key: QUESTION[key] for key in ("agent", "agent_uuid", "session_id", "run_id")
    },
)
CORRECTION = dict(REPLY, ts_utc="2026-09-18T07:30:09Z", message="correction")
QUESTION2 = dict(
    QUESTION,
    ts_utc="2026-09-18T07:30:03Z",
    message="chain request 2",
    request_id=RID2,
    request_digest="digest-r2",
)
REPLY2 = dict(
    REPLY,
    ts_utc="2026-09-18T07:30:06Z",
    payload=dict(nonce="v2", request_ts_utc=QUESTION2["ts_utc"]),
    in_reply_to_request_id=RID2,
    in_reply_to_request_digest="digest-r2",
)
NOISE_A = dict(
    ts_utc="2026-09-18T07:30:04Z",
    type="message",
    agent="noise-a",
    status="complete",
    task_id="fixture/other-a",
)
NOISE_B = dict(
    ts_utc="2026-09-18T07:30:05Z",
    type="message",
    agent="noise-b",
    status="complete",
    task_id="fixture/other-b",
)


def row(obj: dict) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("WD_", "AGENT_BRIDGE_", "CLAUDE_CODE_", "GIT_", "PSModulePath")
        )
        and key.upper() != "PSMODULEPATH"
    }
    if extra:
        env.update(extra)
    return env


def active_file_identity(path: Path) -> str:
    with bridge_reader._open_log(path) as handle:
        return bridge_reader._file_identity(handle)


def normalize_ps_error(raw: str) -> str:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    return re.sub(r"\r?\n[ \t]*\|[ \t]*", " ", plain)


class ChainLog:
    """Synthetic runtime root supporting plain and rolling-segment chain layouts."""

    def __init__(self, root: Path, active_bytes: bytes = b"") -> None:
        self.root = root
        self.shared = root / "shared"
        self.shared.mkdir(parents=True, exist_ok=True)
        self.active = self.shared / "events.jsonl"
        self.active.write_bytes(active_bytes)
        self.pin: str | None = None
        self.segments: list[Path] = []
        self.manifest_doc: dict | None = None

    @property
    def archive_dir(self) -> Path:
        return self.shared / "archive"

    @property
    def chain_manifest_path(self) -> Path:
        return self.shared / "events.chain.json"

    @property
    def seal_intent_path(self) -> Path:
        return self.shared / "events.seal-intent.json"

    @property
    def legacy_marker_path(self) -> Path:
        return self.shared / "events.generation.json"

    def seal_chain(
        self,
        segment_payloads: list[bytes],
        active_bytes: bytes,
        *,
        pinned_active_prefix_len: int | None = None,
    ) -> "ChainLog":
        self.archive_dir.mkdir(exist_ok=True)
        self.segments = []
        for payload in segment_payloads:
            seg_path = self.archive_dir / f"{sha256_hex(payload)}.jsonl"
            seg_path.write_bytes(payload)
            self.segments.append(seg_path)
        doc = segment_chain.build_manifest(segment_payloads)
        self.manifest_doc = doc
        self.chain_manifest_path.write_bytes(segment_chain.dump_manifest(doc))
        self.active.write_bytes(active_bytes)
        identity = active_file_identity(self.active)
        sealed_bytes = b"".join(segment_payloads)
        if pinned_active_prefix_len is None:
            pinned_active_prefix_len = len(active_bytes)
        assert 0 <= pinned_active_prefix_len <= len(active_bytes)
        pinned_combined = sealed_bytes + active_bytes[:pinned_active_prefix_len]
        offset = len(pinned_combined)
        generation = f"wd-history-chain-v1-{len(sealed_bytes)}-{doc['head']}"
        self.pin = f"{generation}|{identity}|{offset}|{sha256_hex(pinned_combined)}"
        return self

    def append_active(self, data: bytes) -> None:
        with self.active.open("ab") as handle:
            handle.write(data)

    def caches(self) -> list[Path]:
        return sorted((self.shared / "cache").glob("reply-index.*.json"))

    def run_cli(
        self, host: str, script_name: str, *args: str
    ) -> subprocess.CompletedProcess[bytes]:
        extra = {"AGENT_BRIDGE_RUNTIME_ROOT": str(self.root)}
        if self.pin is not None:
            extra[PIN_ENV] = self.pin
        return subprocess.run(
            [
                host,
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(BIN / f"{script_name}.ps1"),
                *args,
            ],
            capture_output=True,
            env=scrubbed_env(extra),
            timeout=120,
        )


@pytest.mark.parametrize("host", HOSTS)
def test_reply_chain_pin_capability_function_pure_bool_and_bounds(
    tmp_path: Path, host: str
) -> None:
    h64 = "a" * 64
    p64 = "b" * 64
    win_id = "windows-v1:1234abcd:0123456789abcdef"
    posix_id = "posix-v1:fe01:1a2b3c"
    max_off = 640 * 1024 * 1024  # 671088640

    cases = [
        (f"wd-history-chain-v1-128-{h64}|{win_id}|128|{p64}", True),
        (f"wd-history-chain-v1-128-{h64}|{win_id}|512|{p64}", True),
        (f"wd-history-chain-v1-1-{h64}|{posix_id}|{max_off}|{p64}", True),
        (f"wd-history-chain-v1-{max_off}-{h64}|{win_id}|{max_off}|{p64}", True),
        ("", False),
        (f"wd-history-v1-128-512-{h64}", False),
        (f"wd-history-chain-v2-128-{h64}|{win_id}|512|{p64}", False),
        (f"wd-history-chain-v1-0-{h64}|{win_id}|512|{p64}", False),
        (f"wd-history-chain-v1-0128-{h64}|{win_id}|512|{p64}", False),
        (f"wd-history-chain-v1-512-{h64}|{win_id}|128|{p64}", False),
        (f"wd-history-chain-v1-128-{h64}|{win_id}|{max_off + 1}|{p64}", False),
        (f"wd-history-chain-v1-128-{h64.upper()}|{win_id}|512|{p64}", False),
        (f"wd-history-chain-v1-128-{h64}|{win_id}|512|{p64.upper()}", False),
        (f"wd-history-chain-v1-128-{h64}|windows-v1:1234ABCD:0123456789abcdef|512|{p64}", False),
        (f"wd-history-chain-v1-128-{h64}|windows-v1:1234:0123456789abcdef|512|{p64}", False),
        (f"wd-history-chain-v1-128-{h64}|{win_id}|512|{p64}|extra", False),
        (f" wd-history-chain-v1-128-{h64}|{win_id}|512|{p64}", False),
    ]
    cases_path = tmp_path / "pin_cases.json"
    cases_path.write_text(
        json.dumps([{"pin": pin, "expected": exp} for pin, exp in cases]),
        encoding="utf-8",
    )
    probe = tmp_path / "probe_pin.ps1"
    work_dir = tmp_path / "empty_cwd"
    work_dir.mkdir()
    probe.write_text(
        r"""param([string]$BinDir, [string]$CasesPath)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $BinDir 'BridgeReplyIndex.ps1')
$nullCheck = Test-BridgeReplyChainPin -Pin $null
if (-not ($nullCheck -is [bool]) -or $nullCheck -ne $false) {
    throw "Null check did not return bool false"
}
$omitCheck = Test-BridgeReplyChainPin
if (-not ($omitCheck -is [bool]) -or $omitCheck -ne $false) {
    throw "Omitted parameter check did not return bool false"
}
$cases = Get-Content -LiteralPath $CasesPath -Raw | ConvertFrom-Json
foreach ($case in $cases) {
    $actual = Test-BridgeReplyChainPin -Pin ([string]$case.pin)
    if (-not ($actual -is [bool])) {
        throw "Non-bool return for pin: $($case.pin)"
    }
    if ($actual -ne [bool]$case.expected) {
        throw "Mismatch for pin '$($case.pin)': expected $($case.expected), got $actual"
    }
}
Write-Output 'PIN_CAPABILITY_OK'
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            host,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(probe),
            str(BIN),
            str(cases_path),
        ],
        cwd=str(work_dir),
        capture_output=True,
        env=scrubbed_env(),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert proc.stdout.decode("utf-8").strip() == "PIN_CAPABILITY_OK"
    assert list(work_dir.iterdir()) == []


@pytest.mark.parametrize("host", HOSTS)
def test_cold_process_cli_and_multi_segment_functional_scenarios(
    tmp_path: Path, host: str
) -> None:
    # 1. Standalone cold -File CLI invocations (positive & negative exit codes).
    cold_ok = ChainLog(tmp_path / "cold_cli_ok").seal_chain(
        [row(QUESTION), row(NOISE_A)], row(REPLY)
    )
    inv_proc = cold_ok.run_cli(host, "Get-BridgeRequestInventory", "-Agent", LEAD)
    assert inv_proc.returncode == 0, inv_proc.stderr.decode(errors="replace")
    assert json.loads(inv_proc.stdout)["request_count"] == 1
    snap_proc = cold_ok.run_cli(
        host, "Get-BridgeReplySnapshot", "-Requester", LEAD, "-RequestId", RID
    )
    assert snap_proc.returncode == 0, snap_proc.stderr.decode(errors="replace")
    assert json.loads(snap_proc.stdout)["results"][0]["state"] == "answered"

    # Corrupt segment after warm cache -> standalone cold CLI process must exit non-zero.
    bad_seg = bytearray(cold_ok.segments[0].read_bytes())
    bad_seg[4] ^= 0x01
    cold_ok.segments[0].write_bytes(bytes(bad_seg))
    snap_fail = cold_ok.run_cli(
        host, "Get-BridgeReplySnapshot", "-Requester", LEAD, "-RequestId", RID
    )
    assert snap_fail.returncode != 0
    err_msg = normalize_ps_error(snap_fail.stderr.decode(errors="replace"))
    assert REFUSED in err_msg and "Exact request is absent" not in err_msg

    # 2. Comprehensive multi-segment, zero-byte reset tail, post-pin append/correction,
    # pre-chain cache isolation, no-partial-cache, and unsplit orphan refusal in one host pass.
    seg_pool = [
        row(QUESTION) + row(NOISE_A),
        row(QUESTION2) + row(REPLY),
        row(NOISE_B),
    ]
    roots_info = {}
    for seg_count in (1, 2, 3):
        sealed_parts = seg_pool[:seg_count]
        active_bytes = b"".join(seg_pool[seg_count:] + [row(REPLY2)])
        full_log = ChainLog(tmp_path / f"full_{seg_count}", b"".join(sealed_parts) + active_bytes)
        chain_log = ChainLog(tmp_path / f"chain_{seg_count}").seal_chain(sealed_parts, active_bytes)
        roots_info[f"seg_{seg_count}"] = {
            "full_root": str(full_log.root),
            "chain_root": str(chain_log.root),
            "pin": chain_log.pin,
        }

    zero_tail_full = ChainLog(tmp_path / "zero_full", row(QUESTION) + row(NOISE_A))
    zero_tail_chain = ChainLog(tmp_path / "zero_chain").seal_chain(
        [row(QUESTION), row(NOISE_A)], b""
    )
    precache_log = ChainLog(
        tmp_path / "precache", row(QUESTION) + row(NOISE_A) + row(REPLY)
    )
    partial_log = ChainLog(tmp_path / "partial").seal_chain(
        [row(QUESTION), row(NOISE_A)], row(REPLY)
    )
    partial_log.append_active(b'{"ts_utc":"2026-09-18T07:31:00Z","agent":"partial"')

    unsplit_roots = {}
    for kind in ("seal_intent", "chain_manifest", "part_file"):
        ulog = ChainLog(tmp_path / f"unsplit_{kind}", row(QUESTION) + row(REPLY))
        unsplit_roots[kind] = str(ulog.root)

    spec_file = tmp_path / "functional_spec.json"
    spec_file.write_text(
        json.dumps(
            {
                "bin": str(BIN),
                "lead": LEAD,
                "rid1": RID,
                "rid2": RID2,
                "segments": roots_info,
                "zero_full": str(zero_tail_full.root),
                "zero_chain": str(zero_tail_chain.root),
                "zero_pin": zero_tail_chain.pin,
                "reply_line": row(REPLY).decode("utf-8"),
                "correction_lines": (row(NOISE_B) + row(CORRECTION)).decode("utf-8"),
                "precache_root": str(precache_log.root),
                "partial_root": str(partial_log.root),
                "partial_pin": partial_log.pin,
                "partial_completion": ',"type":"message","status":"ok","task_id":"t"}\n',
                "unsplit_roots": unsplit_roots,
            }
        ),
        encoding="utf-8",
    )

    harness = tmp_path / "functional_harness.ps1"
    harness.write_text(
        r"""param([string]$SpecPath)
$ErrorActionPreference = 'Stop'
$spec = Get-Content -LiteralPath $SpecPath -Raw | ConvertFrom-Json
$invScript = Join-Path $spec.bin 'Get-BridgeRequestInventory.ps1'
$snapScript = Join-Path $spec.bin 'Get-BridgeReplySnapshot.ps1'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Set-RootEnv([string]$Root, $Pin) {
    $env:AGENT_BRIDGE_RUNTIME_ROOT = $Root
    if ([string]::IsNullOrEmpty([string]$Pin)) {
        Remove-Item Env:WD_BRIDGE_EXPECTED_HISTORY -ErrorAction SilentlyContinue
    } else {
        $env:WD_BRIDGE_EXPECTED_HISTORY = [string]$Pin
    }
}

function Get-View([string]$Root, $Pin, [string[]]$ReqIds, [switch]$NoCache) {
    Set-RootEnv -Root $Root -Pin $Pin
    $inv = (& $invScript -Agent $spec.lead -NoCache:$NoCache) | ConvertFrom-Json
    $snaps = foreach ($id in $ReqIds) {
        $s = (& $snapScript -Requester $spec.lead -RequestId $id -NoCache:$NoCache) | ConvertFrom-Json
        [pscustomobject]@{
            id           = $id
            state        = $s.results[0].state
            cache_status = $s.cache_status
            answer_count = @($s.results[0].answers).Count
            last_msg     = if (@($s.results[0].answers).Count) { [string]$s.results[0].answers[-1].message } else { '' }
        }
    }
    return [pscustomobject]@{ count = $inv.request_count; snaps = @($snaps) }
}

function Assert-ViewsEqual($Left, $Right, [string]$Label) {
    if ($Left.count -ne $Right.count -or $Left.snaps.Count -ne $Right.snaps.Count) {
        throw "View count mismatch on $Label"
    }
    for ($i = 0; $i -lt $Left.snaps.Count; $i++) {
        $a = $Left.snaps[$i]
        $b = $Right.snaps[$i]
        if ($a.id -cne $b.id -or $a.state -cne $b.state -or $a.answer_count -ne $b.answer_count -or $a.last_msg -cne $b.last_msg) {
            throw "View detail mismatch on ${Label}: $($a | ConvertTo-Json -Compress) vs $($b | ConvertTo-Json -Compress)"
        }
    }
}

# A. 1, 2, and 3 sealed segments: -NoCache, cold, warm incremental, and damaged cache rebuild.
foreach ($prop in $spec.segments.PSObject.Properties) {
    $label = $prop.Name
    $info = $prop.Value
    $ids = @([string]$spec.rid1, [string]$spec.rid2)
    $expected = Get-View -Root $info.full_root -Pin $null -ReqIds $ids
    if ($expected.count -ne 2) { throw "Expected 2 requests on $label" }

    $noCacheView = Get-View -Root $info.chain_root -Pin $info.pin -ReqIds $ids -NoCache
    Assert-ViewsEqual $expected $noCacheView "$label-nocache"
    $cacheDir = Join-Path $info.chain_root 'shared\cache'
    if ((Test-Path -LiteralPath $cacheDir) -and @(Get-ChildItem -LiteralPath $cacheDir -Filter 'reply-index.*.json').Count -ne 0) {
        throw "NoCache wrote cache files on $label"
    }

    $coldView = Get-View -Root $info.chain_root -Pin $info.pin -ReqIds $ids
    Assert-ViewsEqual $expected $coldView "$label-cold"
    $cacheFiles = @(Get-ChildItem -LiteralPath $cacheDir -Filter 'reply-index.*.json')
    if ($cacheFiles.Count -ne 1) { throw "Expected 1 cache file on $label" }

    $warmView = Get-View -Root $info.chain_root -Pin $info.pin -ReqIds $ids
    Assert-ViewsEqual $expected $warmView "$label-warm"
    if ($warmView.snaps[0].cache_status -cne 'incremental') {
        throw "Expected incremental cache_status on $label, got $($warmView.snaps[0].cache_status)"
    }

    [IO.File]::WriteAllText($cacheFiles[0].FullName, '{"schema":"damaged"}', $utf8NoBom)
    $rebuiltView = Get-View -Root $info.chain_root -Pin $info.pin -ReqIds $ids
    Assert-ViewsEqual $expected $rebuiltView "$label-rebuilt"
}

# B. 0-byte reset active tail (offset == sealed), followed by post-pin late reply & correction.
$singleId = @([string]$spec.rid1)
$pendingExpected = Get-View -Root $spec.zero_full -Pin $null -ReqIds $singleId
if ($pendingExpected.snaps[0].state -cne 'pending_at_snapshot') { throw 'Expected pending_at_snapshot' }
Assert-ViewsEqual $pendingExpected (Get-View -Root $spec.zero_chain -Pin $spec.zero_pin -ReqIds $singleId -NoCache) 'zero-nocache'
Assert-ViewsEqual $pendingExpected (Get-View -Root $spec.zero_chain -Pin $spec.zero_pin -ReqIds $singleId) 'zero-cold'

foreach ($deltaText in @([string]$spec.reply_line, [string]$spec.correction_lines)) {
    $deltaBytes = $utf8NoBom.GetBytes($deltaText)
    foreach ($rootPath in @([string]$spec.zero_full, [string]$spec.zero_chain)) {
        $evPath = Join-Path $rootPath 'shared\events.jsonl'
        $fs = [IO.File]::Open($evPath, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::Read)
        try { $fs.Write($deltaBytes, 0, $deltaBytes.Length) } finally { $fs.Dispose() }
    }
    $afterExpected = Get-View -Root $spec.zero_full -Pin $null -ReqIds $singleId
    Assert-ViewsEqual $afterExpected (Get-View -Root $spec.zero_chain -Pin $spec.zero_pin -ReqIds $singleId) 'zero-delta-warm'
    Assert-ViewsEqual $afterExpected (Get-View -Root $spec.zero_chain -Pin $spec.zero_pin -ReqIds $singleId -NoCache) 'zero-delta-nocache'
}

# C. Pre-chain warm cache exists before sealing (verified in Python phase 2).
$preView = Get-View -Root $spec.precache_root -Pin $null -ReqIds $singleId
if ($preView.snaps[0].state -cne 'answered') { throw 'Expected precache answered' }

# D. Partial trailing active append refuses and writes ZERO cache files, then recovers on completion.
Set-RootEnv -Root $spec.partial_root -Pin $spec.partial_pin
$partialFailed = $false
$partialErr = ''
try {
    $null = & $invScript -Agent $spec.lead
} catch {
    $partialFailed = $true
    $partialErr = $_.Exception.Message
}
if (-not $partialFailed -or $partialErr -notmatch 'cannot be inferred') {
    throw "Partial append did not fail closed: failed=$partialFailed err=$partialErr"
}
$partialCacheDir = Join-Path $spec.partial_root 'shared\cache'
if ((Test-Path -LiteralPath $partialCacheDir) -and @(Get-ChildItem -LiteralPath $partialCacheDir -Filter 'reply-index.*.json').Count -ne 0) {
    throw 'Partial append wrote a derived cache file!'
}
$compBytes = $utf8NoBom.GetBytes([string]$spec.partial_completion)
$pFs = [IO.File]::Open((Join-Path $spec.partial_root 'shared\events.jsonl'), [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::Read)
try { $pFs.Write($compBytes, 0, $compBytes.Length) } finally { $pFs.Dispose() }
$recoveredView = Get-View -Root $spec.partial_root -Pin $spec.partial_pin -ReqIds $singleId
if ($recoveredView.snaps[0].state -cne 'answered') { throw 'Expected partial recovery answered' }

# E. Unsplit log warm cache + refusal when orphan chain artifacts appear.
foreach ($prop in $spec.unsplit_roots.PSObject.Properties) {
    $uKind = $prop.Name
    $uRoot = [string]$prop.Value
    $uView = Get-View -Root $uRoot -Pin $null -ReqIds $singleId
    if ($uView.count -ne 1) { throw "Unsplit warm failed for $uKind" }
    $uShared = Join-Path $uRoot 'shared'
    if ($uKind -ceq 'seal_intent') {
        [IO.File]::WriteAllText((Join-Path $uShared 'events.seal-intent.json'), '{}', $utf8NoBom)
    } elseif ($uKind -ceq 'chain_manifest') {
        [IO.File]::WriteAllText((Join-Path $uShared 'events.chain.json'), '{}', $utf8NoBom)
    } else {
        $uArch = Join-Path $uShared 'archive'
        [void][IO.Directory]::CreateDirectory($uArch)
        [IO.File]::WriteAllText((Join-Path $uArch (('a' * 64) + '.jsonl.part')), '{}', $utf8NoBom)
    }
    foreach ($nc in @($false, $true)) {
        Set-RootEnv -Root $uRoot -Pin $null
        $uFailed = $false
        $uErr = ''
        try {
            $null = & $snapScript -Requester $spec.lead -RequestId $spec.rid1 -NoCache:$nc
        } catch {
            $uFailed = $true
            $uErr = $_.Exception.Message
        }
        if (-not $uFailed -or $uErr -notmatch 'cannot be inferred') {
            throw "Unsplit orphan $uKind (NoCache=$nc) did not refuse: $uErr"
        }
    }
}
Write-Output 'FUNCTIONAL_SCENARIOS_OK'
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-File", str(harness), str(spec_file)],
        capture_output=True,
        env=scrubbed_env(),
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert proc.stdout.decode("utf-8").strip() == "FUNCTIONAL_SCENARIOS_OK"

    # Finish check C: seal precache_log into 2 segments and verify a distinct 2nd cache file is created.
    assert len(precache_log.caches()) == 1
    precache_log.seal_chain([row(QUESTION), row(NOISE_A)], row(REPLY))
    post_seal = precache_log.run_cli(
        host, "Get-BridgeReplySnapshot", "-Requester", LEAD, "-RequestId", RID
    )
    assert post_seal.returncode == 0, post_seal.stderr.decode(errors="replace")
    assert json.loads(post_seal.stdout)["results"][0]["state"] == "answered"
    assert len(precache_log.caches()) == 2


def _fault_pin_missing(log: ChainLog) -> None:
    log.pin = None


def _fault_pin_bad_grammar(log: ChainLog) -> None:
    assert log.pin is not None
    log.pin = log.pin.replace("wd-history-chain-v1-", "wd-history-chain-v2-")


def _fault_pin_sealed_bytes_mismatch(log: ChainLog) -> None:
    assert log.pin is not None
    gen, ident, off, digest = log.pin.split("|")
    head = gen[-64:]
    log.pin = f"wd-history-chain-v1-1-{head}|{ident}|{off}|{digest}"


def _fault_pin_head_digest_mismatch(log: ChainLog) -> None:
    assert log.pin is not None
    gen, ident, off, digest = log.pin.split("|")
    head = gen[-64:]
    flipped = ("0" if head[0] != "0" else "1") + head[1:]
    log.pin = f"{gen[:-64]}{flipped}|{ident}|{off}|{digest}"


def _fault_pin_file_identity_mismatch(log: ChainLog) -> None:
    assert log.pin is not None
    gen, ident, off, digest = log.pin.split("|")
    flipped_id = ident[:-1] + ("0" if ident[-1] != "0" else "1")
    log.pin = f"{gen}|{flipped_id}|{off}|{digest}"


def _fault_pin_offset_exceeds_active(log: ChainLog) -> None:
    assert log.pin is not None
    gen, ident, off, digest = log.pin.split("|")
    log.pin = f"{gen}|{ident}|{int(off) + 16}|{digest}"


def _fault_pin_prefix_sha_mismatch(log: ChainLog) -> None:
    assert log.pin is not None
    log.pin = log.pin[:-1] + ("0" if log.pin[-1] != "0" else "1")


def _fault_manifest_missing(log: ChainLog) -> None:
    log.chain_manifest_path.unlink()


def _fault_manifest_non_canonical_whitespace(log: ChainLog) -> None:
    parsed = json.loads(log.chain_manifest_path.read_text(encoding="ascii"))
    log.chain_manifest_path.write_bytes(
        (json.dumps(parsed, indent=2, sort_keys=True) + "\n").encode("ascii")
    )


def _fault_manifest_rotated_new_segment_without_rebind(log: ChainLog) -> None:
    seg0 = log.segments[0].read_bytes()
    seg1 = log.segments[1].read_bytes()
    seg2 = row(CORRECTION)
    (log.archive_dir / f"{sha256_hex(seg2)}.jsonl").write_bytes(seg2)
    doc = segment_chain.build_manifest([seg0, seg1, seg2])
    log.chain_manifest_path.write_bytes(segment_chain.dump_manifest(doc))


def _fault_active_rotated_same_bytes_new_identity(log: ChainLog) -> None:
    original = log.active.read_bytes()
    rotated = log.active.with_suffix(".rotated")
    log.active.rename(rotated)
    log.active.write_bytes(original)


def _fault_segment_missing(log: ChainLog) -> None:
    log.segments[0].unlink()


def _fault_segment_byte_corrupted(log: ChainLog) -> None:
    raw = bytearray(log.segments[1].read_bytes())
    raw[4] ^= 0x01
    log.segments[1].write_bytes(bytes(raw))


def _fault_segment_truncated(log: ChainLog) -> None:
    log.segments[1].write_bytes(log.segments[1].read_bytes()[:-1])


def _fault_archive_orphan_segment(log: ChainLog) -> None:
    orphan = row(dict(NOISE_B, message="orphan"))
    (log.archive_dir / f"{sha256_hex(orphan)}.jsonl").write_bytes(orphan)


def _fault_archive_part_file(log: ChainLog) -> None:
    part = row(dict(NOISE_B, message="part"))
    (log.archive_dir / f"{sha256_hex(part)}.jsonl.part").write_bytes(part)


def _fault_seal_intent_present(log: ChainLog) -> None:
    log.seal_intent_path.write_bytes(b'{"schema":"wd.bridge-seal-intent.v1"}\n')


def _fault_legacy_generation_marker_present(log: ChainLog) -> None:
    log.legacy_marker_path.write_text(
        json.dumps({"generation": "wd-history-v1-10-20-" + "a" * 64}),
        encoding="utf-8",
    )


def _fault_active_prefix_mutated(log: ChainLog) -> None:
    raw = bytearray(log.active.read_bytes())
    raw[6] ^= 0x01
    log.active.write_bytes(bytes(raw))


def _fault_unreset_active_duplicates_newest_segment(log: ChainLog) -> None:
    seg0 = log.segments[0].read_bytes()
    seg1 = log.segments[1].read_bytes()
    duplicated_active = seg1 + row(REPLY)
    log.active.write_bytes(duplicated_active)
    ident = active_file_identity(log.active)
    assert log.manifest_doc is not None
    sealed = seg0 + seg1
    combined = sealed + duplicated_active
    gen = f"wd-history-chain-v1-{len(sealed)}-{log.manifest_doc['head']}"
    log.pin = f"{gen}|{ident}|{len(combined)}|{sha256_hex(combined)}"


CHAIN_FAULTS: list[Callable[[ChainLog], None]] = [
    _fault_pin_missing,
    _fault_pin_bad_grammar,
    _fault_pin_sealed_bytes_mismatch,
    _fault_pin_head_digest_mismatch,
    _fault_pin_file_identity_mismatch,
    _fault_pin_offset_exceeds_active,
    _fault_pin_prefix_sha_mismatch,
    _fault_manifest_missing,
    _fault_manifest_non_canonical_whitespace,
    _fault_manifest_rotated_new_segment_without_rebind,
    _fault_active_rotated_same_bytes_new_identity,
    _fault_segment_missing,
    _fault_segment_byte_corrupted,
    _fault_segment_truncated,
    _fault_archive_orphan_segment,
    _fault_archive_part_file,
    _fault_seal_intent_present,
    _fault_legacy_generation_marker_present,
    _fault_active_prefix_mutated,
    _fault_unreset_active_duplicates_newest_segment,
]


@pytest.mark.parametrize("host", HOSTS)
def test_chain_fault_matrix_refuses_with_warm_cache_and_nocache(
    tmp_path: Path, host: str
) -> None:
    seg0 = row(QUESTION)
    seg1 = row(NOISE_A)
    tail = row(REPLY)

    case_specs = []
    for idx, fault_fn in enumerate(CHAIN_FAULTS):
        name = fault_fn.__name__.lstrip("_")
        case_root = tmp_path / f"case_{idx:02d}_{name}"
        log = ChainLog(case_root).seal_chain([seg0, seg1], tail)
        case_specs.append((name, log, fault_fn))

    warm_manifest = tmp_path / "warm_roots.json"
    warm_manifest.write_text(
        json.dumps(
            [{"name": name, "root": str(log.root), "pin": log.pin} for name, log, _ in case_specs]
        ),
        encoding="utf-8",
    )

    runner = tmp_path / "batch_runner.ps1"
    runner.write_text(
        r"""param([string]$Mode, [string]$BinDir, [string]$SpecPath, [string]$Lead, [string]$RequestId)
$ErrorActionPreference = 'Stop'
$invScript = Join-Path $BinDir 'Get-BridgeRequestInventory.ps1'
$snapScript = Join-Path $BinDir 'Get-BridgeReplySnapshot.ps1'
$specs = Get-Content -LiteralPath $SpecPath -Raw | ConvertFrom-Json
$results = foreach ($item in $specs) {
    $env:AGENT_BRIDGE_RUNTIME_ROOT = [string]$item.root
    if ($null -eq $item.pin -or [string]$item.pin -ceq '__UNSET__') {
        Remove-Item Env:WD_BRIDGE_EXPECTED_HISTORY -ErrorAction SilentlyContinue
    } else {
        $env:WD_BRIDGE_EXPECTED_HISTORY = [string]$item.pin
    }
    if ($Mode -ceq 'warm') {
        $invOut = & $invScript -Agent $Lead | ConvertFrom-Json
        $snapOut = & $snapScript -Requester $Lead -RequestId $RequestId | ConvertFrom-Json
        [pscustomobject]@{
            name  = $item.name
            count = $invOut.request_count
            state = $snapOut.results[0].state
        }
    } else {
        $checks = @{}
        foreach ($variant in @('cached', 'nocache')) {
            $errText = ''
            $failed = $false
            try {
                if ($variant -ceq 'nocache') {
                    $null = & $invScript -Agent $Lead -NoCache
                } else {
                    $null = & $invScript -Agent $Lead
                }
            } catch {
                $failed = $true
                $errText = $_.Exception.Message
            }
            $snapFailed = $false
            $snapErr = ''
            try {
                if ($variant -ceq 'nocache') {
                    $null = & $snapScript -Requester $Lead -RequestId $RequestId -NoCache
                } else {
                    $null = & $snapScript -Requester $Lead -RequestId $RequestId
                }
            } catch {
                $snapFailed = $true
                $snapErr = $_.Exception.Message
            }
            $checks[$variant] = [pscustomobject]@{
                inv_failed  = $failed
                inv_error   = $errText
                snap_failed = $snapFailed
                snap_error  = $snapErr
            }
        }
        [pscustomobject]@{
            name    = $item.name
            cached  = $checks['cached']
            nocache = $checks['nocache']
        }
    }
}
$results | ConvertTo-Json -Depth 10 -Compress
""",
        encoding="utf-8",
    )

    warm_run = subprocess.run(
        [
            host,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(runner),
            "warm",
            str(BIN),
            str(warm_manifest),
            LEAD,
            RID,
        ],
        capture_output=True,
        env=scrubbed_env(),
        timeout=120,
    )
    assert warm_run.returncode == 0, warm_run.stderr.decode(errors="replace")
    warm_items = json.loads(warm_run.stdout)
    assert len(warm_items) == len(CHAIN_FAULTS)
    for item, (_, log, _) in zip(warm_items, case_specs):
        assert item["count"] == 1 and item["state"] == "answered", item
        assert len(log.caches()) == 1

    fault_specs = []
    for name, log, fault_fn in case_specs:
        fault_fn(log)
        fault_specs.append(
            {
                "name": name,
                "root": str(log.root),
                "pin": "__UNSET__" if log.pin is None else log.pin,
            }
        )
    fault_manifest = tmp_path / "fault_roots.json"
    fault_manifest.write_text(json.dumps(fault_specs), encoding="utf-8")

    fault_run = subprocess.run(
        [
            host,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(runner),
            "verify_refused",
            str(BIN),
            str(fault_manifest),
            LEAD,
            RID,
        ],
        capture_output=True,
        env=scrubbed_env(),
        timeout=120,
    )
    assert fault_run.returncode == 0, fault_run.stderr.decode(errors="replace")
    verdicts = json.loads(fault_run.stdout)
    for entry in verdicts:
        for variant in ("cached", "nocache"):
            detail = entry[variant]
            assert detail["inv_failed"], f"{entry['name']} ({variant}) inventory did not fail"
            assert detail["snap_failed"], f"{entry['name']} ({variant}) snapshot did not fail"
            assert REFUSED in detail["inv_error"], (entry["name"], variant, detail)
            assert REFUSED in detail["snap_error"], (entry["name"], variant, detail)
            assert "Exact request is absent" not in detail["snap_error"], (
                entry["name"],
                variant,
                detail,
            )


@pytest.mark.parametrize("host", HOSTS)
def test_mid_read_mutation_between_open_and_final_assert_refuses_without_caching(
    tmp_path: Path, host: str
) -> None:
    seg0 = row(QUESTION)
    seg1 = row(NOISE_A)
    tail = row(REPLY)

    replacement = tmp_path / "replacement_active.jsonl"
    replacement.write_bytes(row(dict(REPLY, status="modified")))

    cases = []
    logs: list[ChainLog] = []
    for mutation_kind in ("active_bytes", "seal_intent"):
        for no_cache in (False, True):
            log = ChainLog(
                tmp_path / f"toctou_{mutation_kind}_{int(no_cache)}"
            ).seal_chain([seg0, seg1], tail)
            assert replacement.stat().st_size == log.active.stat().st_size
            logs.append(log)
            cases.append(
                {
                    "root": str(log.root),
                    "pin": log.pin,
                    "mutation_kind": mutation_kind,
                    "no_cache": no_cache,
                }
            )

    cases_path = tmp_path / "toctou_cases.json"
    cases_path.write_text(json.dumps(cases), encoding="utf-8")

    probe = tmp_path / "probe_toctou.ps1"
    probe.write_text(
        r"""param([string]$BinDir, [string]$CasesPath, [string]$ReplacementPath)
$ErrorActionPreference = 'Stop'
. (Join-Path $BinDir 'BridgeReplyIndex.ps1')
$originalOpen = ${function:Open-BridgeVerifiedChainSession}
$cases = Get-Content -LiteralPath $CasesPath -Raw | ConvertFrom-Json

foreach ($case in $cases) {
    $script:injected = $false
    $script:currentKind = [string]$case.mutation_kind
    function Open-BridgeVerifiedChainSession {
        param(
            [Parameter(Mandatory)] [string] $EventsPath,
            [Parameter(Mandatory)] [string] $Pin,
            [int64] $RequiredActiveLength = -1L,
            [string] $ExpectedActivePrefixSha256 = ''
        )
        $session = & $originalOpen -EventsPath $EventsPath -Pin $Pin `
            -RequiredActiveLength $RequiredActiveLength `
            -ExpectedActivePrefixSha256 $ExpectedActivePrefixSha256
        if (-not $script:injected) {
            $script:injected = $true
            if ($script:currentKind -ceq 'active_bytes') {
                [IO.File]::Copy($ReplacementPath, $EventsPath, $true)
            } else {
                $intent = Join-Path (Split-Path -Parent $EventsPath) 'events.seal-intent.json'
                [IO.File]::WriteAllText($intent, '{"schema":"wd.bridge-seal-intent.v1"}')
            }
        }
        return $session
    }
    $env:AGENT_BRIDGE_RUNTIME_ROOT = [string]$case.root
    $env:WD_BRIDGE_EXPECTED_HISTORY = [string]$case.pin
    $shared = Join-Path $case.root 'shared'
    $failed = $false
    $errMsg = ''
    try {
        $null = Read-BridgeReplyIndex -Path (Join-Path $shared 'events.jsonl') `
            -CachePath (Join-Path $shared 'cache/reply-index.json') -NoCache:([bool]$case.no_cache)
    } catch {
        $failed = $true
        $errMsg = $_.Exception.Message
    }
    if (-not $failed -or $errMsg -notmatch 'cannot be inferred') {
        throw "TOCTOU case $($case.mutation_kind) NoCache=$($case.no_cache) did not fail closed: $errMsg"
    }
}
Write-Output 'TOCTOU_ALL_REFUSED_OK'
""",
        encoding="utf-8",
    )

    run = subprocess.run(
        [
            host,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(probe),
            str(BIN),
            str(cases_path),
            str(replacement),
        ],
        capture_output=True,
        env=scrubbed_env(),
        timeout=120,
    )
    assert run.returncode == 0, run.stderr.decode(errors="replace")
    assert run.stdout.decode("utf-8").strip() == "TOCTOU_ALL_REFUSED_OK"
    for log in logs:
        assert log.caches() == []


PAIR_SHA256 = "53f863ac93dd977504346feddc382ccd65bafceb4aeaad2bba1765712190a0d3"
PAIR_PROBE = r"""param([string]$BinDir, [string]$Segment)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $BinDir 'BridgeReplyIndex.ps1')
$page = Read-BridgeEventDelta -Path $Segment -SealedReplyHistory
$kinds = @($page.rows | ForEach-Object { [string]$_.type + '/' + [string]$_.status })
[pscustomobject]@{
    status = $page.status; events = @($page.rows).Count
    physical = $page.physical_rows; kinds = $kinds
} | ConvertTo-Json -Compress
"""


def known_pair() -> bytes:
    """The exact historical row without its line end."""
    source = (BIN / "Test-BridgeSpoolReplaySmoke.ps1").read_text(encoding="utf-8-sig")
    block = source.split("$bareCrPhysicalBase64 = @'", 1)[1].split("'@", 1)[0]
    pair = base64.b64decode(block).rstrip(b"\r\n")
    assert hashlib.sha256(pair).hexdigest() == PAIR_SHA256
    assert pair.count(b"\r") == 1 and b"\n" not in pair
    return pair


def sealed_with_pair(root: Path) -> ChainLog:
    segment = row(QUESTION) + known_pair() + b"\r\n" + row(NOISE_A)
    assert segment.count(b"\n") == 3
    log = ChainLog(root).seal_chain([segment], row(REPLY))
    assert log.manifest_doc["entries"][0]["rows"] == 3
    return log


@pytest.mark.parametrize("host", HOSTS)
def test_sealed_pair_is_one_manifest_row_for_the_index(tmp_path: Path, host: str) -> None:
    log = sealed_with_pair(tmp_path / "chain")
    for extra in (("-NoCache",), (), ()):  # no cache, cold cache, warm cache
        inventory = log.run_cli(host, "Get-BridgeRequestInventory", "-Agent", LEAD, *extra)
        assert inventory.returncode == 0, inventory.stderr.decode(errors="replace")
        report = json.loads(inventory.stdout)
        assert report["request_count"] == 1
        if extra:
            # 3 sealed LF rows plus 1 active row; the pair is counted once.
            assert report["parsed_rows"] == 4
        snapshot = log.run_cli(
            host, "Get-BridgeReplySnapshot", "-Requester", LEAD, "-RequestId", RID, *extra)
        assert snapshot.returncode == 0, snapshot.stderr.decode(errors="replace")
        assert json.loads(snapshot.stdout)["results"][0]["state"] == "answered"


@pytest.mark.parametrize("host", HOSTS)
def test_sealed_pair_reads_as_two_events(tmp_path: Path, host: str) -> None:
    log = sealed_with_pair(tmp_path / "chain")
    probe = tmp_path / "probe_pair.ps1"
    probe.write_text(PAIR_PROBE, encoding="utf-8")
    proc = subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-File", str(probe), str(BIN), str(log.segments[0])],
        capture_output=True, env=scrubbed_env(), timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    assert json.loads(proc.stdout) == {
        "status": "OK", "events": 4, "physical": 3,
        "kinds": ["wake_request/request", "test/attention",
                  "message/bridge_log_repair_note", "message/complete"],
    }


def pair_answered(log: ChainLog, host: str, *extra: str) -> bool:
    proc = log.run_cli(host, "Get-BridgeReplySnapshot", "-Requester", LEAD, "-RequestId", RID, *extra)
    return proc.returncode == 0 and json.loads(proc.stdout)["results"][0]["state"] == "answered"


def pair_refuses(log: ChainLog, host: str) -> None:
    """Both entry points refuse, with and without the cache, and never say absent."""
    for extra in ((), ("-NoCache",)):
        for args in (("Get-BridgeRequestInventory", "-Agent", LEAD),
                     ("Get-BridgeReplySnapshot", "-Requester", LEAD, "-RequestId", RID)):
            proc = log.run_cli(host, *args, *extra)
            assert proc.returncode != 0, proc.stdout.decode(errors="replace")
            message = normalize_ps_error(proc.stderr.decode(errors="replace"))
            assert REFUSED in message and "Exact request is absent" not in message


@pytest.mark.parametrize("host", HOSTS)
def test_old_pin_refuses_after_a_segment_with_the_pair_is_sealed(tmp_path: Path, host: str) -> None:
    first = row(QUESTION) + row(NOISE_A)
    log = ChainLog(tmp_path / "chain").seal_chain([first], row(REPLY))
    old_pin = log.pin
    assert pair_answered(log, host)  # warm cache under the old pin
    second = row(NOISE_A) + known_pair() + b"\r\n" + row(NOISE_B)
    log.seal_chain([first, second], row(REPLY))
    assert log.pin != old_pin
    assert pair_answered(log, host)  # the new pin reads both segments
    log.pin = old_pin
    pair_refuses(log, host)


@pytest.mark.parametrize("host", HOSTS)
def test_changed_pair_refuses_with_a_matching_chain_pin(tmp_path: Path, host: str) -> None:
    changed = known_pair().replace(b"attention", b"attentioN", 1)
    assert changed != known_pair()
    segment = row(QUESTION) + changed + b"\n" + row(NOISE_A)
    pair_refuses(ChainLog(tmp_path / "chain").seal_chain([segment], row(REPLY)), host)


@pytest.mark.parametrize("host", HOSTS)
def test_other_bare_cr_row_refuses(tmp_path: Path, host: str) -> None:
    joined = row(NOISE_A).rstrip(b"\n") + b"\r" + row(NOISE_B)
    segment = row(QUESTION) + joined + row(NOISE_A)
    pair_refuses(ChainLog(tmp_path / "chain").seal_chain([segment], row(REPLY)), host)


@pytest.mark.parametrize("host", HOSTS)
def test_pair_in_the_active_file_refuses(tmp_path: Path, host: str) -> None:
    active = known_pair() + b"\r\n" + row(REPLY)
    pair_refuses(ChainLog(tmp_path / "chain").seal_chain([row(QUESTION) + row(NOISE_A)], active), host)


@pytest.mark.parametrize("host", HOSTS)
def test_cr_whitespace_preserved_in_chain(tmp_path: Path, host: str) -> None:
    segment = row(QUESTION) + b'{"n":\r1}\n' + known_pair() + b"\n" + row(NOISE_A)
    log = ChainLog(tmp_path / "chain").seal_chain([segment], row(REPLY))
    for extra in ((), (), ("-NoCache",)):
        assert pair_answered(log, host, *extra)
