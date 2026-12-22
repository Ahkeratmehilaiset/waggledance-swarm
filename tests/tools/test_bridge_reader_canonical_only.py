"""Exercise only the reader's dispatch prefix against private sentinels."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


READER = Path(__file__).resolve().parents[2] / ".agent-bridge/bin/Read-AgentBridge.ps1"
MODE = ("-CanonicalOnly", "-Raw", "-NoAckReceived")
STUB = r"""
function Read-BridgeEventTail {
    param($Path, $MaxLines)
    $rows = @(Get-Content -LiteralPath $Path | ForEach-Object { $_ | ConvertFrom-Json })
    $state = if ($env:CASE_STATUS) { $env:CASE_STATUS } elseif ($rows.Count) { 'OK' } else { 'IDLE' }
    [pscustomobject]@{
        status = $state
        reason = if ($rows.Count) { 'stub' } else { 'no_rows' }
        rows = @($rows | Select-Object -Last $MaxLines)
    }
}
function Read-BridgeEventSnapshot {
    param($Path, $MaxBytes)
    if ($MaxBytes -ne 268435456) { throw 'bad bound' }
    Read-BridgeEventTail -Path $Path -MaxLines 100000
}
"""


@pytest.fixture(params=["pwsh", "powershell"])
def run_prefix(tmp_path, request):
    shell = shutil.which(request.param)
    if not shell:
        pytest.skip(f"{request.param} unavailable")
    source = READER.read_text(encoding="utf-8-sig")
    prefix, boundary, _ = source.partition("function Read-BridgeEventObjects {")
    assert boundary and "Invoke-StaleClaimSweep.ps1" in prefix
    # Never include the real compact launcher or any installed helper.
    before, compact, rest = prefix.partition("if ($Compact) {")
    _, options, after = rest.partition("foreach ($compactOption in")
    assert compact and options
    script = tmp_path / "dispatch.ps1"
    script.write_text(
        before + "if ($Compact) { throw 'unexpected compact dispatch' }\n"
        + options + after + "\nAdd-Content $env:TRACE continued\n",
        encoding="utf-8-sig",
    )
    for name in ("BridgeRequestContract", "BridgeRoster", "BridgeEventClassifier"):
        (tmp_path / f"{name}.ps1").write_text("", encoding="ascii")
    (tmp_path / "BridgeIncrementalReader.ps1").write_text(STUB, encoding="ascii")
    (tmp_path / "Drain-AcceptedBridgeQueue.ps1").write_text(
        "param($BridgeRoot,[switch]$ReceiptJson,[switch]$HonorReplayBackoff)\n"
        'Add-Content $env:TRACE "drain-$HonorReplayBackoff"\n'
        """'{"schema":"waggledance.bridge.accepted-queue-drain.v1","failed":0,"pending_skipped":0}'""",
        encoding="ascii",
    )
    (tmp_path / "Invoke-StaleClaimSweep.ps1").write_text(
        "param([switch]$Quiet)\nAdd-Content $env:TRACE sweep", encoding="ascii"
    )
    (tmp_path / "Write-AgentEvent.ps1").write_text("Add-Content $env:TRACE ack", encoding="ascii")
    trace = tmp_path / "trace.txt"
    root = tmp_path / "fixture"

    def run(*args, state="", missing=False, empty=False, rows=None, real_log=None):
        if not missing:
            log = root / "shared/events.jsonl"
            log.parent.mkdir(parents=True)
            if real_log is not None:
                for name in ("BridgeIncrementalReader.ps1", "BridgeLogReader.ps1"):
                    shutil.copyfile(READER.parent / name, tmp_path / name)
                log.write_bytes(real_log)
            elif rows is None:
                rows = [] if empty else [{"agent": "aa"}, {"agent": "bb"}]
            if real_log is None:
                log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="ascii")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("AGENT_BRIDGE_", "WD_"))}
        env.update(TRACE=str(trace), AGENT_BRIDGE_RUNTIME_ROOT=str(root), CASE_STATUS=state)
        proc = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-File", str(script), *args],
            cwd=tmp_path, env=env, capture_output=True, timeout=30, check=False,
        )
        if missing:
            assert not root.exists()
        return proc, trace.read_bytes().decode("ascii").splitlines() if trace.exists() else []

    return run


@pytest.mark.parametrize(("extra", "expected"), [
    ((), [{"agent": "aa"}, {"agent": "bb"}]),
    (("-Agent", "aa", "-OtherOnly"), {"agent": "bb"}),
    (("-Tail", "1", "-NoContinuity"), {"agent": "bb"}),
    (("-Tail", "0"), [{"agent": "aa"}, {"agent": "bb"}]),
])
def test_canonical_json_and_lag(run_prefix, extra, expected):
    proc, calls = run_prefix(*MODE, *extra)
    assert proc.returncode == 0 and not calls
    assert json.loads(proc.stdout) == expected
    assert b"Freshness unknown" in proc.stderr


@pytest.mark.parametrize("data", [b"", b'{"agent":"aa"}', b'{"agent":"aa"}\n'])
def test_real_snapshot_distinguishes_empty_from_incomplete(run_prefix, data):
    proc, calls = run_prefix(*MODE, "-Tail", "0", real_log=data)
    assert not calls
    if data and not data.endswith(b"\n"):
        assert proc.returncode != 0 and b"partial_record" in proc.stderr
    else:
        assert proc.returncode == 0
        assert json.loads(proc.stdout) == ({"agent": "aa"} if data else [])


def test_empty(run_prefix):
    proc, calls = run_prefix(*MODE, empty=True)
    assert proc.returncode == 0 and not calls
    assert json.loads(proc.stdout) == [] and b"Freshness unknown" in proc.stderr


@pytest.mark.parametrize("args", [
    MODE[:2], MODE[::2], (*MODE, "-Compact"), (*MODE, "-ShowClaims"),
    (*MODE, "-ShowLiveness"), (*MODE, "-ShowScoreboard"), (*MODE, "-ContinuityTail", "1"),
    (*MODE, "-EventId", "x"), (*MODE, "-AfterEvent", "x"), (*MODE, "-PythonExecutable", "x"),
    (*MODE, "-Tail", "-1"), (*MODE, "-Tail", "100001"),
])
def test_unsafe_flags_fail_before_side_effects(run_prefix, args):
    proc, calls = run_prefix(*args)
    assert proc.returncode and not calls and not proc.stdout
    assert b"unexpected compact dispatch" not in proc.stderr


@pytest.mark.parametrize("state", ["BLOCKED", "RETRY", "UNKNOWN", "IDLE"])
def test_failed_read_cannot_publish_rows(run_prefix, state):
    proc, calls = run_prefix(*MODE, state=state)
    assert proc.returncode and not calls and not proc.stdout


def test_missing_root_is_not_created(run_prefix):
    proc, calls = run_prefix(*MODE, missing=True)
    assert proc.returncode and not calls and not proc.stdout


def test_default_still_drains_then_sweeps(run_prefix):
    proc, calls = run_prefix("-Raw", "-NoAckReceived", "-NoContinuity")
    assert proc.returncode == 0
    assert calls == ["drain-True", "sweep", "continued"]
    assert b"Freshness unknown" not in proc.stderr


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("leaf", [{"leaf": "kept"}, ["kept"], {}, []])
@pytest.mark.parametrize("overflow", [False, True])
def test_depth_boundary_is_atomic(run_prefix, batch, leaf, overflow):
    nested = leaf
    for _ in range(12 - int(batch) + int(overflow)):
        nested = {"p": nested}
    rows = [{"agent": "safe"}, nested] if batch else [nested]
    proc, calls = run_prefix(*MODE, rows=rows)
    assert not calls
    if overflow:
        assert proc.returncode and not proc.stdout
    else:
        assert proc.returncode == 0
        assert json.loads(proc.stdout) == (rows if batch else nested)
