# SPDX-License-Identifier: BUSL-1.1
"""The native worker readers use synthetic process ancestry and provider metadata only."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest

from test_wd_capacity_packaging import HOSTS
from test_wd_startup_recovery import load, q
from test_wd_reboot_bundle import _run_powershell
from tools import wd_capacity_lane_view as projection, wd_grok_capacity


ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)
START = NOW - timedelta(hours=1)
ID = "9ac5c749-650b-48ce-94af-e919f65e977a"
WORKTREE = r"C:\Python\waggledance-agent-worktrees\grok-build-1"
MODEL = "grok-4.7-build"


def usage(stamp=NOW):
    turn = dict(turnNumber=1, endedAt=stamp.isoformat(), primaryModelId=MODEL, modelUsage={MODEL: {"modelCalls": 1}})
    return dict(sessionId=ID, updatedAt=NOW.isoformat(), session={"primaryModelId": "old-aggregate"},
                turns=[turn])


def workfile(home):
    return home / "sessions" / quote(WORKTREE, safe="") / ID / "usage.json"


@pytest.mark.parametrize("damage", ["none", "wrong_id", "ambiguous_turn", "mixed_models", "prelaunch",
                                    "future", "no_turn", "bad_time", "missing", "oversize", "partial", "duplicate_field", "no_model_call"])
def test_bounded_native_grok_usage_requires_exact_finished_turn(tmp_path, damage):
    file = workfile(tmp_path)
    file.parent.mkdir(parents=True)
    data = usage(NOW - timedelta(minutes=10) if damage == "none" else NOW)
    if damage == "wrong_id":
        data["sessionId"] = "9ac5c749-650b-48ce-94af-e919f65e977b"
    elif damage == "ambiguous_turn":
        data["turns"].append(data["turns"][0])
    elif damage == "mixed_models":
        data["turns"][0]["modelUsage"]["other"] = {}
    elif damage in ("prelaunch", "future"):
        data["turns"][0]["endedAt"] = (START - timedelta(seconds=1) if damage == "prelaunch" else
                                        NOW + timedelta(seconds=1)).isoformat()
    elif damage == "bad_time":
        data["turns"][0]["endedAt"] = "unknown"
    elif damage == "no_model_call":
        data["turns"][0]["modelUsage"][MODEL]["modelCalls"] = 0
    elif damage == "no_turn":
        data["turns"] = []
    if damage != "missing":
        raw = json.dumps(data).encode()
        if damage == "duplicate_field":
            raw = b'{"sessionId":"other",' + raw[1:]
        file.write_bytes(raw + b" " * (2 * 1024 * 1024) if damage == "oversize" else
                         raw[:-1] if damage == "partial" else raw)
    result = wd_grok_capacity.read_session_model(tmp_path, WORKTREE, ID, START.isoformat(), NOW)
    evidence, reason = wd_grok_capacity.read_session_model_evidence(tmp_path, WORKTREE, ID, START.isoformat(), NOW)
    assert evidence == result
    assert reason == DAMAGE_REASONS[damage]
    if damage == "none":
        assert result == {"observed_model": MODEL, "profile_observed_at": data["turns"][0]["endedAt"]}
    else:
        assert result == {}
        assert reason in wd_grok_capacity.SESSION_MODEL_REASONS


DAMAGE_REASONS = {
    "none": None,
    "wrong_id": "evidence_invalid",
    "ambiguous_turn": "evidence_invalid",
    "mixed_models": "model_ambiguous",
    "prelaunch": "completed_turn_absent",
    "future": "evidence_invalid",
    "no_turn": "completed_turn_absent",
    "bad_time": "evidence_invalid",
    "missing": "session_usage_absent",
    "oversize": "evidence_invalid",
    "partial": "evidence_invalid",
    "duplicate_field": "evidence_invalid",
    "no_model_call": "completed_turn_absent",
}


@pytest.mark.parametrize("change,reason", [
    ("turn_in_progress", "completed_turn_absent"),
    ("turns_not_list", "evidence_invalid"),
    ("model_not_in_usage", "evidence_invalid"),
    ("negative_calls", "evidence_invalid"),
    ("updated_missing", "evidence_invalid"),
    ("session_folder_missing", "session_usage_absent"),
    ("not_a_file", "evidence_invalid"),
])
def test_session_model_reason_separates_absent_ambiguous_and_invalid(tmp_path, change, reason):
    file = workfile(tmp_path)
    file.parent.mkdir(parents=True)
    data = usage(NOW - timedelta(minutes=10))
    turn = data["turns"][0]
    if change == "turn_in_progress":
        del turn["endedAt"]
    elif change == "turns_not_list":
        data["turns"] = {"1": turn}
    elif change == "model_not_in_usage":
        turn["modelUsage"] = {"other": {"modelCalls": 1}}
    elif change == "negative_calls":
        turn["modelUsage"][MODEL]["modelCalls"] = -1
    elif change == "updated_missing":
        del data["updatedAt"]
    if change == "session_folder_missing":
        file.parent.rmdir()
    elif change == "not_a_file":
        file.mkdir()
    else:
        file.write_text(json.dumps(data), encoding="utf-8")
    assert wd_grok_capacity.read_session_model_evidence(
        tmp_path, WORKTREE, ID, START.isoformat(), NOW) == ({}, reason)
    assert wd_grok_capacity.read_session_model(tmp_path, WORKTREE, ID, START.isoformat(), NOW) == {}


@pytest.mark.parametrize("session_id,worktree,started", [
    (None, WORKTREE, START.isoformat()),
    ("not-a-uuid", WORKTREE, START.isoformat()),
    ("00000000-0000-0000-0000-000000000000", WORKTREE, START.isoformat()),
    (ID.upper(), WORKTREE, START.isoformat()),
    (ID, "relative\\grok-build-1", START.isoformat()),
    (ID, WORKTREE, None),
    (ID, WORKTREE, "unknown"),
    (ID, WORKTREE, (NOW + timedelta(seconds=1)).isoformat()),
])
def test_session_model_reason_reports_an_absent_binding_before_any_read(tmp_path, session_id, worktree, started):
    # No sessions folder exists: a binding failure must be reported before any file access.
    assert wd_grok_capacity.read_session_model_evidence(
        tmp_path, worktree, session_id, started, NOW) == ({}, "session_binding_absent")
    assert not (tmp_path / "sessions").exists()


def test_nil_native_id_cannot_identify_a_worker_session(tmp_path):
    nil = "00000000-0000-0000-0000-000000000000"
    file = tmp_path / "sessions" / quote(WORKTREE, safe="") / nil / "usage.json"
    file.parent.mkdir(parents=True)
    file.write_text(json.dumps(dict(usage(), sessionId=nil)), encoding="utf-8")
    assert wd_grok_capacity.read_session_model(tmp_path, WORKTREE, nil, START.isoformat(), NOW) == {}


def test_projector_preserves_worker_evidence_type_and_freshness(tmp_path, monkeypatch):
    from tools import wd_agy_capacity
    home = tmp_path / ".grok"
    file = workfile(home)
    file.parent.mkdir(parents=True)
    file.write_text(json.dumps(usage()), encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    gem = dict(provider="gemini", source="agy:selected_model_override", native_pid=42,
               model="observed-override", effort=None, observed_at=NOW.isoformat())
    monkeypatch.setattr(wd_agy_capacity, "read_native_profile", lambda pid, start: gem)
    roster = {p+"-build-1": (p, {"worktree": WORKTREE}) for p in ("grok", "gemini")}
    status = dict(schema="wd.capacity-status.v1", observed_at=NOW.isoformat(), execution_allowed=False)
    def render():
        rows = [dict(agent=lane, provider=p, identity_state="observed_process_ancestry", native_pid=42,
                     native_process_start_utc=START.isoformat(), native_thread_id=ID if p=="grok" else None)
                for lane, (p, _) in roster.items()]
        data = dict(status=status, summaries=rows)
        projection.read_worker_profiles(data, roster, None)
        return projection.project(data, roster, {"pools": []})["lanes"]
    grok, gemini = render()
    assert grok["effective"]["model"] == MODEL and grok["effective"]["effort"] is None
    assert gemini["requested"]["model"] == "observed-override" and gemini["requested"]["effort"] is None
    assert gemini["effective"]["model"] is None and gemini["read_back"]["model"] is None
    file.write_text(json.dumps(usage(NOW - timedelta(minutes=10))), encoding="utf-8")
    gem["native_pid"] = 43
    grok, gemini = render()
    assert grok["read_back"]["freshness"] == "stale" and grok["effective"]["model"] is None
    assert gemini["requested"]["model"] is None


@pytest.mark.parametrize("launch_id,log_id,has_model", [
    (None, ID, True), (ID, ID, True), (ID, None, True), (None, None, False),
    ("9ac5c749-650b-48ce-94af-e919f65e977b", ID, False),
])
def test_legacy_or_explicit_id_requires_exact_worker_usage(tmp_path, monkeypatch, launch_id, log_id, has_model):
    from tools import wd_grok_billing_log
    file = workfile(tmp_path / ".grok")
    file.parent.mkdir(parents=True)
    file.write_text(json.dumps(usage()), encoding="utf-8")
    calls = []
    def native(path, pid, started_at, now, *, worktree):
        calls.append((path, pid, started_at, now, worktree))
        return {}, log_id
    monkeypatch.setattr(wd_grok_billing_log, "read_worker_evidence", native)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    row = dict(agent="grok-build-1", provider="grok", identity_state="observed_process_ancestry",
               native_pid=88, native_process_start_utc=START.isoformat(), native_thread_id=launch_id,
               billing_reader_verified=True)
    data = {"status": {"observed_at": NOW.isoformat()}, "summaries": [row]}
    projection.read_worker_profiles(data, {"grok-build-1": ("grok", {"worktree": WORKTREE})}, "grok-build-1")
    assert calls == [(tmp_path / ".grok/logs/unified.jsonl", 88, START.isoformat(), NOW, Path(WORKTREE))]
    assert row["native_thread_id"] == (ID if has_model else None)
    assert row.get("observed_model") == (MODEL if has_model else None)
    assert row.get("observed_effort") is None


@pytest.mark.parametrize("host", HOSTS)
def test_windows_pinned_process_binding_and_legacy_pid_only(tmp_path, host):
    bundle_root = tmp_path / "bundles"
    bundle = bundle_root / ("a" * 40)
    bundle.mkdir(parents=True)
    entry = bundle / "start-wd-worker-lane.ps1"
    entry.write_bytes(b"# harmless fixture")
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest().upper()
    manifest = bundle / "deployment-manifest.json"
    manifest.write_text(json.dumps({"files": {entry.name: digest(entry)}}), encoding="utf-8")
    exe = tmp_path / "grok.exe"
    exe.write_bytes(b"fixture never executed")
    reader = ROOT / "ops/windows/reboot/Get-WdCapacityStatus.ps1"
    script = "".join(load(reader, name) for name in (
        "Get-CapacityField", "Get-CapacityReadHash", "Assert-CapacityReadPath", "Get-CapacityWorkerSummary"))
    script += f"""
$hostExe=Join-Path ([Environment]::GetFolderPath('System')) 'WindowsPowerShell\\v1.0\\powershell.exe'
$start=[datetime]::UtcNow
$exe={q(exe)}
$entry={q(entry)}
$parentLine='"'+$hostExe+'" -NoProfile -ExecutionPolicy Bypass -File "'+$entry+'" -Agent grok-build-1 -ExpectedManifestHash {digest(manifest)}'
$prefix='"'+$exe+'" '
$base='--no-auto-update --always-approve --no-plan --rules "fixture"'
$childLine=$prefix+'--session-id {ID} '+$base
$parent=[pscustomobject]@{{ProcessId=7;Name='powershell.exe';ExecutablePath=$hostExe;CreationDate=$start.AddSeconds(-1);CommandLine=$parentLine}}
$child=[pscustomobject]@{{ProcessId=9;ParentProcessId=7;Name='grok.exe';ExecutablePath=$exe;CreationDate=$start;CommandLine=$childLine}}
$manifest=[pscustomobject]@{{grok=$exe;grok_sha256='{digest(exe)}';files=[pscustomobject]@{{'tools\\wd_grok_capacity.py'='{'a' * 64}'}}}}
function Check($rows) {{ @(Get-CapacityWorkerSummary $rows $manifest grok {q(bundle_root)}) }}
$out=@{{}}
$out.good=(Check @($parent,$child)).native_thread_id
$child.CommandLine=$prefix+$base
$out.legacy=(Check @($parent,$child)).native_pid
$out.legacySession=(Check @($parent,$child)).native_thread_id
$child.CommandLine=$childLine+' --session-id {ID}'
$out.duplicateFlag=@(Check @($parent,$child)).Count
$child.CommandLine=$childLine
$out.duplicate=@(Check @($parent,$child,$child)).Count
$child.CommandLine=$prefix+'usage {ID}'
$out.wrongArgv=@(Check @($parent,$child)).Count
$child.CommandLine=$childLine
$parent.CommandLine=$parentLine.Replace('-Agent grok-build-1','-Agent gemini-build-1')
$out.foreignParent=@(Check @($parent,$child)).Count
$parent.CommandLine=$parentLine
$parent.CreationDate=$start.AddSeconds(1)
$out.reusedParent=@(Check @($parent,$child)).Count
$parent.CreationDate=$start.AddSeconds(-1)
$manifest.grok_sha256='0'*64
$out.badPin=@(Check @($parent,$child)).Count
$manifest|Add-Member NoteProperty worker_signers ([pscustomobject]@{{grok='a'*40}})
$script:thumb='b'*40
$script:trust='Valid'
function Get-AuthenticodeSignature {{param($LiteralPath) [pscustomobject]@{{Status=$script:trust;SignerCertificate=[pscustomobject]@{{Thumbprint=$script:thumb}}}}}}
$out.wrongSigner=@(Check @($parent,$child)).Count
$script:thumb='a'*40
$script:trust='HashMismatch'
$out.invalidSignature=@(Check @($parent,$child)).Count
$script:trust='Valid'
$out.signedUpdate=(Check @($parent,$child)).native_thread_id
$manifest.grok_sha256='{digest(exe)}'
[IO.File]::AppendAllText($entry,'changed')
$out.badLauncher=@(Check @($parent,$child)).Count
$out|ConvertTo-Json -Compress
"""
    run = _run_powershell(script, executable=host)
    assert json.loads(run.stdout) == dict(good=ID, legacy=9, legacySession=None, duplicateFlag=0, duplicate=0,
                                         wrongArgv=0, foreignParent=0, reusedParent=0, badPin=0, badLauncher=0,
                                         wrongSigner=0, invalidSignature=0, signedUpdate=ID)


def test_native_billing_preserves_newer_failures_and_healthy_plan_and_conflict():
    billing = dict(provider="grok", lane="grok-build-1", source="grok:billing_log", observed_at=NOW.isoformat(),
                   windows=[{"freshness": "fresh", "remaining_percent": 99}], reason=None)
    plan = dict(provider="grok", lane="grok-build-1", source="grok-usage-probe",
                observed_at=(NOW-timedelta(seconds=10)).isoformat(),
                windows=[{"freshness": "fresh", "remaining_percent": 88}], reason=None)
    def combine(row):
        status = {"worker_observations": [row]}
        projection.apply_grok_billing(status, billing, START, NOW)
        return status["worker_observations"][0]
    assert combine(plan) == plan
    assert combine(dict(plan, windows=[], reason="conflicting_observations"))["reason"] == "conflicting_observations"
    failed = dict(plan, windows=[], reason="plan_read_failed", last_attempt=(NOW + timedelta(seconds=5)).isoformat())
    assert combine(failed) == dict(billing, reason="plan_read_failed")
    failed["last_attempt"] = (NOW-timedelta(seconds=15)).isoformat()
    assert combine(failed) == billing
