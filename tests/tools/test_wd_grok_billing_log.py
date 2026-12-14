# SPDX-License-Identifier: BUSL-1.1
import json
from datetime import datetime, timedelta, timezone

import pytest

from tools import wd_grok_billing_log as billing


NOW = datetime(2026, 12, 8, 3, 45, tzinfo=timezone.utc)
BORN = (NOW - timedelta(days=1)).isoformat()
END = datetime(2026, 12, 9, 8, 14, tzinfo=timezone.utc)


def event(used=85, stamp=NOW, pid=27456, **fields):
    # Names and types from Grok 1.0.104's native shell billing event.
    return dict(msg=billing.MESSAGE, src="shell", lvl="info", pid=pid, ts=stamp.isoformat(), ctx={
        "config": {"creditUsagePercent": used, "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY",
                   "start": (END - timedelta(days=7)).isoformat(), "end": END.isoformat()},
                   "latestHistory": {"private": "do not return"}},
        "subscriptionTier": "do not return"
    }, **fields)


def write_log(path, *rows):
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    return path


def test_window_uses_only_exact_bound_event_and_original_capture_time(tmp_path):
    path = write_log(tmp_path / "unified.jsonl", event(pid=99), event(used=99, stamp=NOW-timedelta(days=2)),
                     {"prompt": "do not return"}, event(), dict(event(1), src="pager"))
    for age, expected in ((0, "fresh"), (300, "fresh"), (301, "stale")):
        row = billing.read_billing_observation(path, 27456, BORN, NOW+timedelta(seconds=age))
        assert not row["execution_allowed"] and row["observed_at"] == NOW.isoformat()
        window, = row["windows"]
        assert (window["used_percent"], window["remaining_percent"]) == (85, 15)
        assert window["freshness"] == expected and window["received_at"] == NOW.isoformat()
        assert window["resets_at_utc"] == END.isoformat() and window["duration_minutes"] == 10080
        assert "do not return" not in json.dumps(row)
    assert billing.read_billing_observation(path, 27456, BORN, END)["reason"] == "billing_period_expired"


@pytest.mark.parametrize("used", [True, "85", float("nan"), -1, 101])
def test_newer_invalid_data_suppresses_old_success(tmp_path, used):
    path = write_log(tmp_path / "unified.jsonl", event(1, stamp=NOW-timedelta(seconds=30)), event(used))
    result = billing.read_billing_observation(path, 27456, BORN, NOW)
    assert not result["windows"]
    assert result["reason"] == "billing_period_unknown_or_conflicting"


def test_ambiguous_time_future_and_reused_pid(tmp_path):
    path = tmp_path / "unified.jsonl"
    for rows in ([event(1), event(2), event(1)], [event(stamp=NOW+timedelta(seconds=1))],
                 [event(stamp=NOW-timedelta(days=2))], [event(pid=True)], [dict(event(), lvl="debug")]):
        write_log(path, *rows)
        assert billing.read_billing_observation(path, 27456, BORN, NOW)["windows"] == []
    write_log(path, event(), event())
    assert len(billing.read_billing_observation(path, 27456, BORN, NOW)["windows"]) == 1
    assert not billing.read_billing_observation(path, 27456, None, NOW)["windows"]


def test_bounded_tail_and_partial_or_duplicate_billing_row(tmp_path, monkeypatch):
    path = tmp_path / "unified.jsonl"
    record = (json.dumps(event()) + "\n").encode()
    monkeypatch.setattr(billing, "TAIL_BYTES", len(record))
    path.write_bytes(b"x" * 100 + b"\n" + record)
    assert billing.read_billing_observation(path, 27456, BORN, NOW)["windows"]
    path.write_bytes(record + b"x" * (len(record) + 1))
    assert not billing.read_billing_observation(path, 27456, BORN, NOW)["windows"]
    monkeypatch.setattr(billing, "TAIL_BYTES", 8192)
    for extra in (record[:-1], record.replace(b'"pid": 27456', b'"pid": 12, "pid": 27456')):
        path.write_bytes(record + extra)
        assert not billing.read_billing_observation(path, 27456, BORN, NOW)["windows"]


def test_link_and_missing_file(tmp_path):
    path = tmp_path / "unified.jsonl"
    assert not billing.read_billing_observation(path, 27456, BORN, NOW)["windows"]
    target = write_log(tmp_path / "other.jsonl", event())
    try:
        path.hardlink_to(target)
    except OSError:
        pytest.skip("hard links unavailable")
    assert not billing.read_billing_observation(path, 27456, BORN, NOW)["windows"]

SESSION = "11111111-2222-4333-a444-555555555555"
OTHER = "55555555-4444-4333-a222-111111111111"


def startup_events(worktree, uuid=SESSION, delta=2, pid=27456):
    common = dict(src="shell", lvl="info", pid=pid, ts=(
        datetime.fromisoformat(BORN) + timedelta(seconds=delta)).isoformat())
    ready = dict(common, msg="session.setup.phase", sid=uuid,
                 ctx=dict(method="session/new", phase="response_ready", sessionId=uuid))
    started = dict(common, msg="startup timing",
                   ctx=dict(name="session.new_session", session_id=uuid, cwd=str(worktree)))
    return ready, started


def test_native_session_requires_both_startup_records_in_same_worker_directory(tmp_path):
    path = tmp_path / "unified.jsonl"
    ready, started = startup_events(tmp_path)
    write_log(path, *startup_events(tmp_path, OTHER, pid=12), ready, started, event())
    bill, sid = billing.read_worker_evidence(path, 27456, BORN, NOW, worktree=tmp_path)
    assert sid == SESSION and bill["windows"][0]["used_percent"] == 85
    for directory in (None, tmp_path / "other"):
        _, sid = billing.read_worker_evidence(path, 27456, BORN, NOW, worktree=directory)
        assert sid is None
    for rows in ([ready], [started], [dict(ready, sid=OTHER), started],
                 list(startup_events(tmp_path, delta=61)), list(startup_events(tmp_path, delta=-1)),
                 list(startup_events(tmp_path, uuid="untrusted value")),
                 [ready, started, *startup_events(tmp_path, OTHER, delta=180)]):
        write_log(path, *rows, event())
        bill, sid = billing.read_worker_evidence(path, 27456, BORN, NOW, worktree=tmp_path)
        assert sid is None and bill["windows"]


def test_unrelated_subagent_model_messages_cannot_bind_native_session(tmp_path):
    row = dict(src="shell", lvl="info", pid=27456, ts=BORN, msg="startup timing",
               ctx={"name": "subagent.spawn", "session_id": SESSION, "cwd": str(tmp_path)})
    path = write_log(tmp_path / "unified.jsonl", row, event())
    bill, sid = billing.read_worker_evidence(path, 27456, BORN, NOW, worktree=tmp_path)
    assert sid is None and bill["windows"]
