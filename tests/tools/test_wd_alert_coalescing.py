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


def _hold(env, minute, evidence, progress, mode="canonical", compact=False):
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
    raw = (json.dumps(state, separators=(",", ":")) if compact else json.dumps(state, indent=2)).encode()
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


@pytest.mark.parametrize("mode,status,code", [("queued", "queued", 0), ("suppressed", "unknown", 1)])
def test_upgrade_keeps_unconfirmed_receipt_of_unchanged_compact_checkpoint(env, mode, status, code):
    # An older sender blanked the two timestamps only where the key began a line. One-line text
    # never matched, so it stored sha256(reason + "|" + text) with the timestamps still in it.
    # That receipt is rebuilt here from the rule itself; no older code is run.
    ok(*_hold(env, 1, "veto-A", "a", mode, compact=True), status, code)
    raw = (env.worktree / ".codex-audit" / "wd-current-state.json").read_bytes()
    assert b"\n" not in raw
    legacy = hashlib.sha256(b"hold_possible|" + raw).hexdigest()
    ledger = env.ledger()
    assert len(ledger["entries"]) == 1
    entry = ledger["entries"][0]
    assert entry["incident"] != legacy
    assert entry["checkpoint_digest"] == hashlib.sha256(raw).hexdigest()
    entry["incident"] = legacy
    _ledger_path(env).write_text(json.dumps(ledger), encoding="utf-8")
    before = _ledger_path(env).read_bytes()

    # Unchanged checkpoint after the upgrade: the stored status is answered, nothing is sent
    # again and the ledger is not rewritten.
    ok(*_hold(env, 1, "veto-A", "a", compact=True), status, code)
    assert len(env.calls()) == 1
    assert _ledger_path(env).read_bytes() == before

    # Changed evidence is a different incident and is still published.
    ok(*_hold(env, 1, "veto-B", "a", compact=True), "published")
    assert len(env.calls()) == 2


def _key_only_receipt(env, progress):
    # Shape of a receipt from a sender that stored no incident and whose launcher hashed the wake
    # time into the progress key: same fields, another progress key, and the key derived from it.
    # Built from that rule; no older code is run.
    ledger = env.ledger()
    assert len(ledger["entries"]) == 1
    entry = ledger["entries"][0]
    del entry["incident"]
    entry["progress_key"] = progress * 64
    entry["key"] = _support["_key"](_support["AGENT"], _support["THREAD"], "hold_possible", "progress", progress * 64)
    return ledger, entry


def _store(env, ledger):
    _ledger_path(env).write_text(json.dumps(ledger), encoding="utf-8")
    return _ledger_path(env).read_bytes()


@pytest.mark.parametrize("mode,status,code", [("queued", "queued", 0), ("suppressed", "unknown", 1)])
def test_upgrade_answers_key_only_receipt_of_byte_identical_checkpoint(env, mode, status, code):
    ok(*_hold(env, 1, "veto-A", "a", mode, compact=True), status, code)
    raw = (env.worktree / ".codex-audit" / "wd-current-state.json").read_bytes()
    ledger, entry = _key_only_receipt(env, "e")
    assert entry["checkpoint_digest"] == hashlib.sha256(raw).hexdigest()
    assert entry["status"] != "published" and "incident" not in entry
    before = _store(env, ledger)

    # Same bytes under the new progress key: the stored status is answered, nothing is sent
    # again and the old receipt is not rewritten.
    ok(*_hold(env, 1, "veto-A", "a", compact=True), status, code)
    assert len(env.calls()) == 1
    assert _ledger_path(env).read_bytes() == before

    # A reschedule changes the bytes, so identity is no longer provable: published once.
    ok(*_hold(env, 2, "veto-A", "a", compact=True), "published")
    assert len(env.calls()) == 2
    # The next reschedule coalesces on the new receipt, and the old one is still as stored.
    ok(*_hold(env, 3, "veto-A", "b", compact=True), "already_reported")
    assert len(env.calls()) == 2
    kept = env.ledger()["entries"][0]
    assert (kept["key"], kept["status"]) == (entry["key"], entry["status"]) and "incident" not in kept


@pytest.mark.parametrize("field,value", [
    ("task_id", "other/task"),
    ("reason", "delivery_uncertain"),
    ("checkpoint_digest", "d" * 64),
    ("key", "f" * 64),
    ("progress_key", "c" * 64),
    ("incident", "c" * 64),
])
def test_upgrade_does_not_answer_a_key_only_receipt_that_differs(env, field, value):
    ok(*_hold(env, 1, "veto-A", "a", "queued"), "queued")
    ledger, entry = _key_only_receipt(env, "e")
    entry[field] = value
    _store(env, ledger)
    ok(*_hold(env, 1, "veto-A", "a"), "published")
    assert len(env.calls()) == 2


def test_upgrade_answers_only_the_last_key_only_receipt(env):
    ok(*_hold(env, 1, "veto-A", "a", "queued"), "queued")
    ledger, _entry = _key_only_receipt(env, "e")
    ledger["entries"].append({"key": "9" * 64, "status": "published"})
    _store(env, ledger)
    ok(*_hold(env, 1, "veto-A", "a"), "published")
    assert len(env.calls()) == 2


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


def test_displaced_request_and_later_refusal_count_but_duplicate_does_not(env):
    _fill(env, 254)
    ok(*env.run(), "published")
    assert not _overflow(env).exists()
    notice = env.run(digest="b" * 64)
    ok(*notice, "unknown", 1)
    assert notice[1]["ledger_full_notice"] == "published"
    first = _read(env)
    assert first["dropped_count"] == 1
    assert first["first_dropped_utc"] == first["last_dropped_utc"]
    before = _ledger_path(env).read_bytes()
    ok(*env.run(), "already_reported")
    assert _read(env) == first
    ok(*env.run(digest="c" * 64), "unknown", 1)
    second = _read(env)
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
    assert notice[1]["ledger_full_notice"] == "published"
    refusal = env.run()
    ok(*refusal, "unknown", 1)
    assert refusal[1]["reason_code"] == "overflow_accounting_uncertain"
    assert _overflow(env).read_bytes() == b"{"
    assert len(env.calls()) == 1


def _valid_record(count=1):
    return {"schema": "wd.continuity-alert-overflow.v1", "agent": _support["AGENT"],
            "thread_id": _support["THREAD"], "latched_overflow": True, "dropped_count": count,
            "first_dropped_utc": "2026-01-01T00:00:00.0000000Z", "last_dropped_utc": "2026-01-01T00:00:00.0000000Z"}


def test_count_is_per_capacity_refusal_not_per_incident(env):
    _fill(env, 256)
    for expected in (1, 2):
        refusal = env.run()
        ok(*refusal, "unknown", 1)
        assert refusal[1]["reason_code"] == "ledger_full"
        assert _read(env)["dropped_count"] == expected
    assert not env.calls()


@pytest.mark.parametrize("change", ["extra", "missing"])
def test_previous_record_with_other_keys_is_refused_and_left_as_it_is(env, change):
    _fill(env, 256)
    record = _valid_record()
    if change == "extra":
        record["note"] = "x"
    else:
        del record["first_dropped_utc"]
    raw = json.dumps(record).encode()
    _overflow(env).write_bytes(raw)
    refusal = env.run()
    ok(*refusal, "unknown", 1)
    assert refusal[1]["reason_code"] == "overflow_accounting_uncertain"
    assert _overflow(env).read_bytes() == raw
    assert not env.calls()


def test_valid_previous_record_is_still_counted_up(env):
    _fill(env, 256)
    _overflow(env).write_bytes(json.dumps(_valid_record(4)).encode())
    ok(*env.run(), "unknown", 1)
    state = _read(env)
    assert state["dropped_count"] == 5
    assert state["first_dropped_utc"] == "2026-01-01T00:00:00.0000000Z"


def test_closing_notice_entry_is_written_before_its_refusal_is_counted():
    """Source order: the durable intent comes first, so a crash can only undercount."""
    text = _support["HELPER"].read_text(encoding="utf-8")
    intent = text.index("$ledger.entries = @($ledger.entries) + @($intent)")
    first_write = text.index("Write-LedgerAtomic $ledgerPath $ledger", intent)
    count = text.index("try { Register-CapacityDrop $overflowPath }", intent)
    publish = text.index("$payload = ConvertTo-Json -Compress", intent)
    assert intent < first_write < count < publish
    # No count for the closing notice anywhere before its entry is appended.
    assert text.count("try { Register-CapacityDrop $overflowPath }") == 2
    assert text.index("try { Register-CapacityDrop $overflowPath }") < text.index("function Invoke-ContinuityAlert")
