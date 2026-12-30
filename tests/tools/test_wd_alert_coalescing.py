"""Synthetic sender checks using the existing isolated manifest and stub bridge."""

import hashlib
import json
import runpy
from pathlib import Path

import pytest

_support = runpy.run_path(str(Path(__file__).with_name("test_wd_continuity_alert.py")))
pytestmark = _support["pytestmark"]
env = _support["env"]
ok = _support["ok"]
_fill = _support["_fill"]
_ledger_path = _support["_ledger_path"]


def _hold(env, minute, evidence, progress, mode="canonical"):
    path = env.worktree / ".codex-audit" / "wd-current-state.json"
    path.parent.mkdir(exist_ok=True)
    state = {
        "schema": "wd.lane-current.v1",
        "agent": _support["AGENT"],
        "task_id": _support["TASK"],
        "status": "blocked",
        "next_action": "Await review",
        "blockers": ["hold"],
        "bridge_evidence": [evidence],
        "updated_at_utc": f"2026-01-01T00:{minute:02}:00Z",
        "next_wakeup_utc": f"2026-01-01T01:{minute:02}:00Z",
    }
    raw = json.dumps(state, indent=2).encode()
    path.write_bytes(raw)
    return env.run(reason="hold_possible", digest=hashlib.sha256(raw).hexdigest(),
                   progress=progress * 64, mode=mode)


def test_schedule_churn_coalesces_but_corrections_and_reopening_publish(env):
    ok(*_hold(env, 1, "veto-A", "a"), "published")
    ok(*_hold(env, 2, "veto-A", "b"), "already_reported")
    ok(*_hold(env, 2, "correction", "a"), "published")
    ok(*_hold(env, 2, "veto-B", "a"), "published")
    ok(*_hold(env, 1, "veto-A", "a"), "published")
    ok(*_hold(env, 3, "veto-A", "c"), "already_reported")
    assert len({entry["key"] for entry in env.ledger()["entries"]}) == len(env.calls()) == 4


@pytest.mark.parametrize("mode,status,code", [("queued", "queued", 0), ("suppressed", "unknown", 1)])
def test_schedule_churn_cannot_upgrade_or_retry_an_unconfirmed_receipt(env, mode, status, code):
    ok(*_hold(env, 1, "veto", "a", mode), status, code)
    ok(*_hold(env, 2, "veto", "b"), status, code)
    assert len(env.calls()) == 1
    assert not _overflow(env).exists()


def _overflow(env):
    return _ledger_path(env).with_name(f"continuity-alert-overflow-v1-{_support['THREAD']}.json")


def _read(env):
    raw = _overflow(env).read_bytes()
    assert len(raw) <= 1024
    record = json.loads(raw)
    assert record["schema"] == "wd.continuity-alert-overflow.v1"
    assert record["agent"] == _support["AGENT"]
    assert record["thread_id"] == _support["THREAD"]
    assert record["latched_overflow"] is True
    assert record["first_dropped_utc"] <= record["last_dropped_utc"]
    assert record["last_dropped_utc"].endswith("Z")
    return record


def _observe_sender_files(env):
    from datetime import datetime, timezone

    from tools import wd_bridge_mind_session as session

    ledger = _ledger_path(env)
    overflow = _overflow(env)
    before = ledger.read_bytes(), overflow.read_bytes()
    view = session._alert_passive_status(
        ledger_dir=ledger.parent, thread_id=_support["THREAD"],
        agent=_support["AGENT"], as_of=datetime.now(timezone.utc),
    )
    assert (ledger.read_bytes(), overflow.read_bytes()) == before
    return view


def _check_overflow_view(env, record):
    view = _observe_sender_files(env)
    assert view["observation_status"] == view["overflow_record"] == "OBSERVED"
    assert view["used_slots"] == 256
    assert view["queue_depth"] == view["uncertain_slots"] == 0
    assert view["latched_overflow"] is True
    assert view["dropped_count_lower_bound"] == record["dropped_count"]
    for key in ("first_dropped_utc", "last_dropped_utc"):
        assert view[key] == record[key]


def test_displaced_request_and_later_refusal_count_but_duplicate_does_not(env):
    _fill(env, 254)
    ok(*env.run(), "published")
    assert not _overflow(env).exists()
    notice = env.run(digest="b" * 64)
    ok(*notice, "unknown", 1)
    assert notice[1]["ledger_full_notice"] == "published"
    first = _read(env)
    _check_overflow_view(env, first)
    assert first["dropped_count"] == 1
    assert first["first_dropped_utc"] == first["last_dropped_utc"]
    before = _ledger_path(env).read_bytes()
    ok(*env.run(), "already_reported")
    assert _read(env) == first
    ok(*env.run(digest="c" * 64), "unknown", 1)
    second = _read(env)
    _check_overflow_view(env, second)
    assert second["dropped_count"] == 2
    assert second["first_dropped_utc"] == first["first_dropped_utc"]
    assert second["last_dropped_utc"] >= first["last_dropped_utc"]
    assert _ledger_path(env).read_bytes() == before
    assert len(env.calls()) == 2


def test_byte_refusal_and_saturation(env):
    _fill(env, 1, pad=_support["CAP"] + 24 - _support["_largest_probe_bytes"](0))
    response = env.run()
    ok(*response, "unknown", 1)
    assert response[1]["reason_code"] == "ledger_oversized"
    state = _read(env)
    assert state["dropped_count"] == 1
    state["dropped_count"] = 2147483647
    _overflow(env).write_text(json.dumps(state), encoding="utf-8")
    ok(*env.run(), "unknown", 1)
    assert _read(env)["dropped_count"] == 2147483647
    assert not env.calls()


def test_corrupt_counter_preserves_notice_and_reports_uncertainty(env):
    _fill(env, 255)
    _overflow(env).write_bytes(b"{")
    notice = env.run()
    ok(*notice, "unknown", 1)
    assert notice[1]["overflow_accounting"] == "unknown"
    view = _observe_sender_files(env)
    assert view["observation_status"] == view["overflow_record"] == "UNKNOWN"
    assert view["dropped_count_lower_bound"] is None
    assert notice[1]["ledger_full_notice"] == "published"
    refusal = env.run()
    ok(*refusal, "unknown", 1)
    assert refusal[1]["reason_code"] == "overflow_accounting_uncertain"
    assert _overflow(env).read_bytes() == b"{"
    assert len(env.calls()) == 1
