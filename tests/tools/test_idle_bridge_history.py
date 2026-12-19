# SPDX-License-Identifier: BUSL-1.1
"""Idle decisions and post-merge review requests span a sealed history cut."""

from datetime import datetime, timezone
import hashlib
import json

import pytest

from tools import close_bridge_rco_request as close
from tools import idle_check as idle
from tools import idle_consensus_artifact as artifact


PIN = "WD_BRIDGE_EXPECTED_HISTORY"
NOW = datetime(2026, 5, 21, 6, tzinfo=timezone.utc)
OPEN = {
    "task_id": "task-1", "type": "handoff", "status": "rco_requested",
    "agent": "claude", "to": "codex", "ts_utc": "2026-05-20T19:00:00Z",
    "message": "Please RCO PR #999 task task-1",
}
OTHER = dict(OPEN, type="message", task_id="other", status="note", message="note")


def row(event):
    return json.dumps(event).encode() + b"\n"


def split(root, monkeypatch, prefix=row(OPEN), tail=row(OTHER)):
    digest = hashlib.sha256(prefix + tail).hexdigest()
    pin = f"wd-history-v1-{len(prefix)}-{len(prefix + tail)}-{digest}"
    monkeypatch.setenv(PIN, pin)
    shared = root / "shared"
    (shared / "archive").mkdir(parents=True)
    (shared / "archive" / f"{digest}.jsonl").write_bytes(prefix)
    (shared / "events.generation.json").write_text(json.dumps({"generation": pin}), encoding="utf-8")
    active = shared / "events.jsonl"
    active.write_bytes(tail)
    return active


def test_archived_review_prevents_false_idle(tmp_path, monkeypatch):
    active = split(tmp_path, monkeypatch)
    claims = tmp_path / "claims"
    claims.mkdir()
    report = idle.evaluate_idle_state(
        events_path=active, claims_dir=claims, now_utc=NOW, idle_minutes=60,
        pending_ci_count=0, open_request_max_age_hours=12, waived_line_sha256={},
    )
    assert report["idle"] is False
    assert report["blockers"] == ["open_rco_requests"]
    assert report["criteria"]["open_rco_requests"]["task_ids"] == ["task-1"]


def test_archived_review_closed_once_in_tail(tmp_path, monkeypatch):
    active = split(tmp_path, monkeypatch)
    args = dict(task_id="task-1", pr_number=999, from_agent="claude",
                bridge_root=tmp_path, now_utc=NOW, emit=False)
    report = close.close_bridge_rco_request(**args)
    assert report["decision"] == "ready" and not report["emitted"]
    assert active.read_bytes() == row(OTHER)
    with active.open("ab") as stream:
        stream.write(row(report["proposed_event"]))
    with pytest.raises(close.CloseRcoError) as exc:
        close.close_bridge_rco_request(**args)
    assert exc.value.decision == "no_open_rco"


def test_idle_waivers_use_global_line_numbers(tmp_path, monkeypatch):
    active = split(tmp_path, monkeypatch, tail=b"broken\n" + row(OTHER))
    waiver = idle._line_sha256("broken")
    events, errors = idle._read_events(active, waived_line_sha256={2: waiver})
    assert errors == 0
    assert [event["_line_no"] for event in events] == [1, 3]
    assert idle._read_events(active, waived_line_sha256={1: waiver})[1] == 1


def test_artifact_sees_both_parts(tmp_path, monkeypatch):
    active = split(tmp_path, monkeypatch)
    assert artifact._read_events(active) == [OPEN, OTHER]


def test_bare_null_keeps_distinct_reader_policies(tmp_path, monkeypatch):
    active = split(tmp_path, monkeypatch, prefix=b"null\n")
    assert close._read_events(active) == [OTHER]
    assert idle._read_events(active)[1] == 1
    with pytest.raises(artifact.ArtifactError) as exc:
        artifact._read_events(active)
    assert exc.value.report["decision"] == "invalid_events"


@pytest.mark.parametrize("fault", ["pin", "orphan", "missing", "rewrite", "partial"])
def test_split_fault_refuses_all_decisions(tmp_path, monkeypatch, fault):
    active = split(tmp_path, monkeypatch)
    if fault in ("pin", "orphan"):
        monkeypatch.delenv(PIN)
        if fault == "orphan":
            (active.parent / "events.generation.json").unlink()
    elif fault == "missing":
        next((active.parent / "archive").glob("*.jsonl")).unlink()
    elif fault == "rewrite":
        active.write_bytes(row(OTHER).replace(b"note", b"else"))
    else:
        active.write_bytes(row(OTHER) + b"{")
    with pytest.raises(ValueError):
        idle._read_events(active)
    with pytest.raises(artifact.ArtifactError) as exc:
        artifact._read_events(active)
    assert exc.value.report["decision"] == "invalid_events"
    with pytest.raises(close.CloseRcoError) as refusal:
        close._read_events(active)
    assert refusal.value.decision == "invalid_events_file"
