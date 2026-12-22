# SPDX-License-Identifier: BUSL-1.1
r"""Private synthetic directory tests for Monitor-AgentBridge.ps1 backlog visibility.

Extracts Get-BridgeAcceptedQueueBacklogSnapshot via PowerShell AST and tests ONLY
private tmp_path directories: valid OBSERVED backlog, missing dirs, inaccessible
dirs, reparse points/junctions, and invalid leaves (zero false-healthy status).
Never touches Global\ mutexes, never opens WAL contents, never runs live monitor.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
MONITOR_PS1 = ROOT / ".agent-bridge" / "bin" / "Monitor-AgentBridge.ps1"
PS_EXE = shutil.which("pwsh") or shutil.which("powershell.exe")


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _invoke_snapshot(bridge_root: Path, *, extra_pre: str = "") -> dict:
    assert PS_EXE is not None
    script = f"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$tokens = $null; $errs = $null
$ast = [Management.Automation.Language.Parser]::ParseFile({_ps_quote(str(MONITOR_PS1))}, [ref]$tokens, [ref]$errs)
if ($errs.Count -gt 0) {{ throw 'parse error' }}
$fn = $ast.FindAll({{ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'Get-BridgeAcceptedQueueBacklogSnapshot' }}, $false) | Select-Object -First 1
if ($null -eq $fn) {{ throw 'helper not found' }}
. ([scriptblock]::Create($fn.Extent.Text))
{extra_pre}
$snap = Get-BridgeAcceptedQueueBacklogSnapshot -BridgeRootPath {_ps_quote(str(bridge_root))}
$snap | ConvertTo-Json -Depth 4 -Compress
"""
    res = subprocess.run(
        [PS_EXE, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    return json.loads(res.stdout.strip())


def _make_queue_dirs(root: Path) -> tuple[Path, Path]:
    ready = root / "spool" / "accepted-v1" / "ready"
    pending = root / "spool" / "accepted-v1" / "pending"
    ready.mkdir(parents=True)
    pending.mkdir(parents=True)
    return ready, pending


def test_source_invariants_opt_in_stderr_only_no_global_mutex_no_wal_reads() -> None:
    text = MONITOR_PS1.read_text(encoding="utf-8-sig")
    assert "[switch] $EmitBacklogStatusStderr," in text
    assert "[Console]::Error.WriteLine(($backlogSnap | ConvertTo-Json -Depth 4 -Compress))" in text
    fn_start = text.index("function Get-BridgeAcceptedQueueBacklogSnapshot {")
    fn_end = text.index("function Write-MonitorEvent {")
    fn_body = text[fn_start:fn_end]
    assert "Global\\" not in fn_body
    assert "Get-Content" not in fn_body
    assert "OpenRead" not in fn_body
    assert "ReadAllBytes" not in fn_body


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_observed_backlog_counts_strict_wal_leaves_without_opening_wal(tmp_path: Path) -> None:
    root = tmp_path / "bridge"
    ready, pending = _make_queue_dirs(root)
    (ready / ("bridge-wal-v1-" + "a" * 32 + ".jsonl")).write_bytes(b"")
    (pending / ("bridge-wal-v1-" + "b" * 32 + ".jsonl")).write_bytes(b"")
    snap = _invoke_snapshot(root)
    assert snap["schema"] == "wd.bridge.backlog-visibility.v1"
    assert snap["status"] == "OBSERVED"
    assert snap["ready_count"] == 1
    assert snap["pending_count"] == 1
    assert snap["invalid_leaf_count"] == 0
    assert isinstance(snap["oldest_ready_age_s"], int) and snap["oldest_ready_age_s"] >= 0


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_missing_directory_returns_unknown_never_zero(tmp_path: Path) -> None:
    root = tmp_path / "missing_bridge"
    root.mkdir()
    snap = _invoke_snapshot(root)
    assert snap["status"] == "UNKNOWN"
    assert snap["reason"] == "missing_queue_directory"
    assert snap["ready_marker_count"] is None
    assert snap["ready_count"] is None
    assert snap["pending_count"] is None


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_invalid_leaves_never_report_clean_observed(tmp_path: Path) -> None:
    root = tmp_path / "invalid_bridge"
    ready, pending = _make_queue_dirs(root)
    (ready / "not-a-wal.txt").write_bytes(b"")
    (pending / "unexpected_subdir").mkdir()
    snap = _invoke_snapshot(root)
    assert snap["status"] == "OBSERVED_WITH_INVALID_LEAVES"
    assert snap["invalid_leaf_count"] == 2
    assert snap["ready_count"] == 0
    assert snap["pending_count"] == 0


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_reparse_directory_returns_unknown_never_healthy(tmp_path: Path) -> None:
    root = tmp_path / "reparse_bridge"
    accepted = root / "spool" / "accepted-v1"
    accepted.mkdir(parents=True)
    (accepted / "pending").mkdir()
    target = tmp_path / "real_target"
    target.mkdir()
    ready = accepted / "ready"
    mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(ready), str(target)], capture_output=True, text=True)
    if mk.returncode != 0:
        pytest.skip("junction creation unavailable")
    snap = _invoke_snapshot(root)
    assert snap["status"] == "UNKNOWN"
    assert snap["reason"] == "reparse_point"
    assert snap["ready_count"] is None


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_inaccessible_directory_returns_unknown_never_healthy(tmp_path: Path) -> None:
    # Simulate an unreadable/inaccessible ready path by replacing ready with a plain file
    # (Directory.Exists returns False -> UNKNOWN) and verify non-existent/inaccessible root -> UNKNOWN.
    root = tmp_path / "inaccessible_bridge"
    accepted = root / "spool" / "accepted-v1"
    accepted.mkdir(parents=True)
    (accepted / "pending").mkdir()
    (accepted / "ready").write_bytes(b"not_a_dir")
    snap = _invoke_snapshot(root)
    assert snap["status"] == "UNKNOWN"
    assert snap["ready_count"] is None


@pytest.mark.skipif(sys.platform != "win32" or PS_EXE is None, reason="Windows PowerShell required")
def test_ready_marker_is_metadata_not_a_second_message_or_bad_leaf(tmp_path: Path) -> None:
    root = tmp_path / "bridge"
    ready, pending = _make_queue_dirs(root)
    leaf = "bridge-wal-v1-" + "c" * 32 + ".jsonl"
    marker = "." + leaf + ".pending-recovery-blocked"
    (ready / leaf).touch()
    (ready / marker).touch()
    snap = _invoke_snapshot(root)
    assert snap["status"] == "OBSERVED"
    assert snap["invalid_leaf_count"] == 0
    assert snap["ready_count"] == snap["ready_marker_count"] == 1
    (ready / leaf).unlink()
    (pending / marker).touch()
    (ready / (marker + ".tmp")).touch()
    snap = _invoke_snapshot(root)
    assert snap["status"] == "OBSERVED_WITH_INVALID_LEAVES"
    assert snap["invalid_leaf_count"] == 2
    assert snap["ready_marker_count"] == 1
    assert snap["ready_count"] == snap["pending_count"] == 0
