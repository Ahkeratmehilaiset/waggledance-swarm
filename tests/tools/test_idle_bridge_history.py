# SPDX-License-Identifier: BUSL-1.1
"""Idle decisions and post-merge review requests span a sealed history cut."""

from datetime import datetime, timezone
import hashlib
import json

import pytest

from tools import close_bridge_rco_request as close
from tools import idle_check as idle
from tools.idle_loop_once import evaluate_idle_loop_tick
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


@pytest.mark.parametrize("separator", ["\x85", "\u2028", "\u2029", "\u2028\u2029"])
@pytest.mark.parametrize("sealed", [False, True])
def test_idle_preserves_waiver_positions_after_unicode(tmp_path, monkeypatch, separator, sealed):
    """The legacy waiver key counts splitlines boundaries even inside JSON."""
    first = dict(OPEN, message=f"before{separator}after")
    prefix = json.dumps(first, ensure_ascii=False).encode("utf-8") + b"\r\n"
    tail = b"broken\n" + row(OTHER)
    if sealed:
        active = split(tmp_path, monkeypatch, prefix=prefix, tail=tail)
    else:
        monkeypatch.delenv(PIN, raising=False)
        active = tmp_path / "events.jsonl"
        active.write_bytes(prefix + tail)

    position = (prefix + tail).decode("utf-8").splitlines().index("broken") + 1
    digest = idle._line_sha256("broken")
    events, errors = idle._read_events(active, waived_line_sha256={position: digest})
    assert errors == 0
    assert [event["_line_no"] for event in events] == [1, position + 1]
    assert events[0]["message"] == first["message"]
    for wrong in ({2: digest}, {position: idle._line_sha256("other")}):
        assert idle._read_events(active, waived_line_sha256=wrong)[1] == 1


@pytest.mark.parametrize("separator", ["\v", "\f", "\x1c", "\x1d", "\x1e"])
@pytest.mark.parametrize("sealed", [False, True])
def test_idle_counts_control_separators_and_cr_runs_like_splitlines(tmp_path, monkeypatch, separator, sealed):
    """Raw control separators, a blank CR run and a bare CR keep the splitlines ordinal."""
    bad = json.dumps(dict(OPEN, message="MARK")).replace("MARK", f"before{separator}after")
    other = json.dumps(OTHER)
    prefix = bad.encode("utf-8") + b"\r\n"
    tail = b"\r\r\n" + other.encode("utf-8") + b"\r" + b"broken\r\n"
    if sealed:
        active = split(tmp_path, monkeypatch, prefix=prefix, tail=tail)
    else:
        monkeypatch.delenv(PIN, raising=False)
        active = tmp_path / "events.jsonl"
        active.write_bytes(prefix + tail)

    lines = (prefix + tail).decode("utf-8").splitlines()
    other_at, broken_at = lines.index(other) + 1, lines.index("broken") + 1
    assert len(lines) == 6 and (other_at, broken_at) == (5, 6)
    waivers = {1: idle._line_sha256(bad), broken_at: idle._line_sha256("broken")}
    events, errors = idle._read_events(active, waived_line_sha256=waivers)
    assert errors == 0
    assert [event["_line_no"] for event in events] == [other_at]
    # The row with the raw control character is one record, waived as a whole at its first ordinal.
    assert idle._read_events(active, waived_line_sha256={broken_at: waivers[broken_at]})[1] == 1
    assert idle._read_events(active, waived_line_sha256={1: waivers[1], broken_at - 1: waivers[broken_at]})[1] == 1


def test_wake_stall_across_cut_requires_verified_history(tmp_path, monkeypatch):
    first = dict(OPEN, type="wake_request", status="open", agent="operator",
                 to="claude-rco-1", ts_utc="2026-05-21T05:30:00Z")
    second = dict(first, ts_utc="2026-05-21T05:40:00Z")
    path = split(tmp_path, monkeypatch, row(first), row(second))
    args = dict(events_path=path, claims_dir=tmp_path / "claims", now_utc=NOW,
                idle_minutes=60, pending_ci_count=0, open_request_max_age_hours=12)
    report = evaluate_idle_loop_tick(**args)
    assert report["decision"] == "wake_delivery_stalled"
    assert report["session_summary"]["wake_delivery"]["stalled_count"] == 1

    path.write_bytes(row(dict(second, status="done")))
    assert evaluate_idle_loop_tick(**args)["decision"] == "unknown"


def test_wake_check_uses_original_order_and_one_read(tmp_path, monkeypatch):
    first = dict(OPEN, type="wake_request", status="open", agent="operator",
                 to="claude-rco-1", ts_utc="2026-05-21T05:30:00Z")
    second = dict(first, ts_utc="2026-05-21T05:40:00Z")
    path = tmp_path / "events.jsonl"
    path.write_bytes(row(first) + row(second))
    monkeypatch.delenv(PIN, raising=False)
    read = idle._history_text

    def append_after_read(*args, **kwargs):
        text = read(*args, **kwargs)
        with path.open("ab") as stream:
            stream.write(row(dict(OTHER, agent="claude-rco-1", ts_utc="2026-05-21T05:45:00Z")))
        return text

    monkeypatch.setattr(idle, "_history_text", append_after_read)
    args = dict(events_path=path, claims_dir=tmp_path / "claims", now_utc=NOW,
                idle_minutes=60, pending_ci_count=0, open_request_max_age_hours=12)
    assert evaluate_idle_loop_tick(**args)["decision"] == "wake_delivery_stalled"
    assert evaluate_idle_loop_tick(**args)["decision"] == "not_idle"

    monkeypatch.setattr(idle, "_history_text", read)
    path.write_bytes(row(second) + row(first))
    snapshot = []
    idle.evaluate_idle_state(**args, events_out=snapshot)
    assert snapshot == [second, first]
