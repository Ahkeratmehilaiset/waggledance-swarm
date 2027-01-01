"""The alert ledger preflight describes a synthetic ledger in counts and never approves anything.

Synthetic objects only: no file, no sender, no live ledger.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
from pathlib import Path
import sys

import pytest

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools import wd_alert_ledger_preflight as preflight  # noqa: E402

_AGENT = "codex-tools-1"
_THREAD = "01a0a07b-ca98-71e1-90cb-d588435a2d8d"
_TASK = "synthetic-task-must-not-leave"
_AT = "2026-12-30T12:00:00.0000000Z"
_COUNT_FIELDS = ("used_slots", "free_slots", "full", "published_alerts", "pending_alerts", "uncertain_alerts",
                 "pending_notices", "uncertain_notices", "legacy_entries", "unresolved_entries",
                 "dropped_count_lower_bound")
_DELIVERY = {"submitting": "", "published": "canonical", "queued": "queued", "uncertain": "suppressed"}


def _key(index: int) -> str:
    return hashlib.sha256(("synthetic-%d" % index).encode("ascii")).hexdigest()


def _entry(index: int, status: str = "published", **changes) -> dict:
    """One entry with every field the sender writes for an ordinary alert."""
    entry = {"key": _key(index), "status": status, "reason": "hold_possible", "task_id": _TASK,
             "checkpoint_digest": "c" * 64, "progress_key": "d" * 64, "at_utc": _AT,
             "delivery_status": _DELIVERY[status], "event_ts_utc": _AT if status == "published" else ""}
    entry.update(changes)
    return entry


def _notice(status: str = "published", **changes) -> dict:
    text = _AGENT + "\n" + _THREAD + "\n" + "alert_ledger_full"
    entry = _entry(0, status, reason="alert_ledger_full",
                   key=hashlib.sha256(text.encode("utf-8")).hexdigest())
    entry.update(changes)
    return entry


def _ledger(entries: list) -> dict:
    return {"schema": "wd.continuity-alert-ledger.v1", "agent": _AGENT, "thread_id": _THREAD, "entries": entries}


def _full(notice_status: str = "published") -> dict:
    return _ledger([_entry(index) for index in range(255)] + [_notice(notice_status)])


def _overflow(**changes) -> dict:
    record = {"schema": "wd.continuity-alert-overflow.v1", "agent": _AGENT, "thread_id": _THREAD,
              "latched_overflow": True, "dropped_count": 7,
              "first_dropped_utc": "2026-12-30T12:00:00.0000000Z", "last_dropped_utc": "2026-12-30T13:00:00.0000000Z"}
    record.update(changes)
    return record


def _assert_never_approves(shown: dict) -> None:
    assert shown["schema"] == "wd.alert-ledger-preflight.v1" and shown["authority"] == "none"
    assert shown["scope"] == "offline_alert_ledger_preflight_not_approval"
    assert shown["reset_approved"] is False and shown["automatic_action"] == "none"
    assert shown["maintenance_decision"] == "operator_reviewed_procedure_required"
    assert shown["capacity_slots"] == 256


def _assert_unknown(shown: dict, reason: str) -> None:
    _assert_never_approves(shown)
    assert shown["observation_status"] == "UNKNOWN" and shown["reason"] == reason, shown
    assert all(shown[name] is None for name in _COUNT_FIELDS), shown
    assert shown["closing_notice"] == "UNKNOWN" and shown["overflow_record"] == "UNKNOWN", shown


def test_counts_of_a_partly_used_ledger_keep_alerts_pending_and_uncertain_apart() -> None:
    entries = ([_entry(index) for index in range(5)]
               + [_entry(5, "queued"), _entry(6, "submitting"), _entry(7, "submitting")]
               + [_entry(8, "uncertain"), _entry(9, "uncertain", delivery_status=""),
                  _entry(10, "uncertain", delivery_status="canonical")]
               + [{"key": _key(11), "status": "published"}, {"key": _key(12), "status": "queued"}])
    shown = preflight.alert_ledger_preflight(_ledger(entries))
    _assert_never_approves(shown)
    assert shown["observation_status"] == "OBSERVED" and shown["reason"] == "observed"
    assert shown["used_slots"] == 13 and shown["free_slots"] == 243 and shown["full"] is False
    assert shown["published_alerts"] == 6 and shown["pending_alerts"] == 4 and shown["uncertain_alerts"] == 3
    assert shown["closing_notice"] == "ABSENT"
    assert shown["pending_notices"] == 0 and shown["uncertain_notices"] == 0
    assert shown["legacy_entries"] == 2 and shown["unresolved_entries"] == 7
    assert shown["overflow_record"] == "NOT_GIVEN" and shown["dropped_count_lower_bound"] is None


def test_an_empty_ledger_is_observed_and_still_not_an_approval() -> None:
    shown = preflight.alert_ledger_preflight(_ledger([]))
    _assert_never_approves(shown)
    assert shown["observation_status"] == "OBSERVED"
    assert shown["used_slots"] == 0 and shown["free_slots"] == 256 and shown["full"] is False
    assert shown["unresolved_entries"] == 0 and shown["closing_notice"] == "ABSENT"


@pytest.mark.parametrize("status,pending,uncertain", [
    ("published", 0, 0), ("queued", 1, 0), ("submitting", 1, 0), ("uncertain", 0, 1)])
def test_a_full_ledger_counts_its_closing_notice_apart_from_the_alerts(status, pending, uncertain) -> None:
    shown = preflight.alert_ledger_preflight(_full(status), _overflow())
    _assert_never_approves(shown)
    assert shown["observation_status"] == "OBSERVED"
    assert shown["used_slots"] == 256 and shown["free_slots"] == 0 and shown["full"] is True
    assert shown["published_alerts"] == 255 and shown["pending_alerts"] == 0 and shown["uncertain_alerts"] == 0
    assert shown["closing_notice"] == status.upper()
    assert shown["pending_notices"] == pending and shown["uncertain_notices"] == uncertain
    assert shown["unresolved_entries"] == pending + uncertain
    assert shown["overflow_record"] == "OBSERVED" and shown["dropped_count_lower_bound"] == 7


def test_a_full_ledger_without_a_notice_is_observed_with_the_notice_absent() -> None:
    shown = preflight.alert_ledger_preflight(_ledger([_entry(index) for index in range(256)]))
    assert shown["observation_status"] == "OBSERVED" and shown["full"] is True
    assert shown["closing_notice"] == "ABSENT" and shown["published_alerts"] == 256


def _mutated(change) -> dict:
    ledger = _full()
    change(ledger)
    return ledger


@pytest.mark.parametrize("name,ledger,reason", [
    ("none", None, "ledger_not_object"),
    ("list", [], "ledger_not_object"),
    ("text", "{}", "ledger_not_object"),
    ("missing_key", _mutated(lambda doc: doc.pop("entries")), "ledger_keys"),
    ("extra_key", _mutated(lambda doc: doc.update(note="x")), "ledger_keys"),
    ("schema", _mutated(lambda doc: doc.update(schema="wd.continuity-alert-ledger.v2")), "ledger_schema"),
    ("agent_case", _mutated(lambda doc: doc.update(agent="Codex-Tools-1")), "ledger_identity"),
    ("agent_type", _mutated(lambda doc: doc.update(agent=1)), "ledger_identity"),
    ("thread_upper", _mutated(lambda doc: doc.update(thread_id=_THREAD.upper())), "ledger_identity"),
    ("entries_object", _mutated(lambda doc: doc.update(entries={})), "entries_not_list"),
    ("entries_tuple", _mutated(lambda doc: doc.update(entries=tuple(doc["entries"]))), "entries_not_list"),
    ("over_capacity", _mutated(lambda doc: doc["entries"].insert(0, _entry(900))), "ledger_over_capacity"),
    ("entry_text", _mutated(lambda doc: doc["entries"].__setitem__(3, "published")), "entry_invalid"),
    ("entry_null", _mutated(lambda doc: doc["entries"].__setitem__(3, None)), "entry_invalid"),
    ("entry_no_status", _mutated(lambda doc: doc["entries"][3].pop("status")), "entry_invalid"),
    ("entry_key_upper", _mutated(lambda doc: doc["entries"][3].update(key="A" * 64)), "entry_invalid"),
    ("entry_key_short", _mutated(lambda doc: doc["entries"][3].update(key="a" * 63)), "entry_invalid"),
    ("entry_status_other", _mutated(lambda doc: doc["entries"][3].update(status="cleared")), "entry_invalid"),
    ("entry_status_bool", _mutated(lambda doc: doc["entries"][3].update(status=True)), "entry_invalid"),
    ("entry_extra_field", _mutated(lambda doc: doc["entries"][3].update(note="x")), "entry_invalid"),
    ("entry_field_number", _mutated(lambda doc: doc["entries"][3].update(at_utc=5)), "entry_invalid"),
    ("entry_field_long", _mutated(lambda doc: doc["entries"][3].update(task_id="t" * 4097)), "entry_invalid"),
    ("published_not_canonical", _mutated(lambda doc: doc["entries"][3].update(delivery_status="queued")),
     "entry_inconsistent"),
    ("queued_not_queued", _mutated(lambda doc: doc["entries"][3].update(status="queued")), "entry_inconsistent"),
    ("submitting_with_delivery", _mutated(lambda doc: doc["entries"][3].update(status="submitting")),
     "entry_inconsistent"),
    ("uncertain_as_queued", _mutated(lambda doc: doc["entries"][3].update(status="uncertain",
                                                                           delivery_status="queued")),
     "entry_inconsistent"),
    ("delivery_other", _mutated(lambda doc: doc["entries"][3].update(delivery_status="delivered")),
     "entry_inconsistent"),
    ("notice_wrong_key", _mutated(lambda doc: doc["entries"][255].update(key="e" * 64)),
     "closing_notice_inconsistent"),
    ("notice_with_incident", _mutated(lambda doc: doc["entries"][255].update(incident="f" * 64)),
     "closing_notice_inconsistent"),
    ("notice_not_last", _mutated(lambda doc: doc["entries"].insert(10, doc["entries"].pop())),
     "closing_notice_inconsistent"),
    ("notice_twice", _mutated(lambda doc: doc["entries"].__setitem__(254, _notice())),
     "closing_notice_inconsistent"),
    ("notice_in_short_ledger", _ledger([_entry(1), _notice()]), "closing_notice_inconsistent"),
])
def test_malformed_or_inconsistent_ledgers_are_unknown_with_no_counts(name, ledger, reason) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(ledger), reason)
    # The same refusal whatever overflow record comes with it.
    _assert_unknown(preflight.alert_ledger_preflight(ledger, _overflow()), reason)


@pytest.mark.parametrize("name,record", [
    ("list", []),
    ("text", "latched"),
    ("missing_key", {key: value for key, value in _overflow().items() if key != "dropped_count"}),
    ("extra_key", _overflow(note="x")),
    ("schema", _overflow(schema="wd.continuity-alert-overflow.v2")),
    ("other_agent", _overflow(agent="codex-lead-1")),
    ("other_thread", _overflow(thread_id="11111111-2222-3333-4444-555555555555")),
    ("latch_false", _overflow(latched_overflow=False)),
    ("latch_number", _overflow(latched_overflow=1)),
    ("count_zero", _overflow(dropped_count=0)),
    ("count_bool", _overflow(dropped_count=True)),
    ("count_text", _overflow(dropped_count="7")),
    ("count_float", _overflow(dropped_count=7.0)),
    ("count_over_limit", _overflow(dropped_count=2147483648)),
    ("time_six_digits", _overflow(first_dropped_utc="2026-12-30T12:00:00.000000Z")),
    ("time_number", _overflow(last_dropped_utc=5)),
    ("first_after_last", _overflow(first_dropped_utc="2026-12-30T14:00:00.0000000Z")),
])
def test_an_invalid_overflow_record_makes_the_whole_answer_unknown(name, record) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(_full(), record), "overflow_record_invalid")


def test_the_largest_stored_lower_bound_is_reported_as_given() -> None:
    shown = preflight.alert_ledger_preflight(_full(), _overflow(dropped_count=2147483647))
    assert shown["observation_status"] == "OBSERVED" and shown["dropped_count_lower_bound"] == 2147483647


def test_only_counts_and_fixed_tokens_leave_and_the_inputs_are_not_changed() -> None:
    ledger, record = _full("uncertain"), _overflow()
    before = (copy.deepcopy(ledger), copy.deepcopy(record))
    shown = preflight.alert_ledger_preflight(ledger, record)
    assert (ledger, record) == before
    text = json.dumps(shown, sort_keys=True)
    for private in (_THREAD, _AGENT, _TASK, _AT, "hold_possible", "c" * 64, "d" * 64, _key(1),
                    ledger["entries"][255]["key"], "2026-12-30T13:00:00.0000000Z"):
        assert private not in text
    assert set(shown) == {
        "schema", "authority", "scope", "observation_status", "reason", "capacity_slots", "used_slots",
        "free_slots", "full", "published_alerts", "pending_alerts", "uncertain_alerts", "closing_notice",
        "pending_notices", "uncertain_notices", "legacy_entries", "unresolved_entries", "overflow_record",
        "dropped_count_lower_bound", "reset_approved", "automatic_action", "maintenance_decision"}
    for name, value in shown.items():
        assert value is None or type(value) in (str, int, bool), name


def test_no_input_can_turn_the_approval_fields() -> None:
    hostile = _full()
    hostile["entries"][3].update(reason="reset_approved", task_id="automatic_action")
    for ledger, record in ((hostile, None), (_ledger([]), None), (_full(), _overflow()), (None, None),
                           ({"reset_approved": True}, {"reset_approved": True})):
        _assert_never_approves(preflight.alert_ledger_preflight(ledger, record))


def test_the_module_is_pure_and_matches_the_sender_source() -> None:
    source = Path(preflight.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    # No file, clock, process, environment or network module.
    assert imported == {"__future__", "hashlib", "re"}
    called = {node.func.id for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    assert not called & {"open", "exec", "eval", "compile", "input", "print", "__import__"}
    assert not [node for node in tree.body if isinstance(node, ast.If)]  # no command line entry
    # The constants are the sender's own, read from its source text.
    sender = (_REPO / "ops" / "windows" / "reboot" / "Send-WdContinuityAlert.ps1").read_text(
        encoding="utf-8-sig").replace("\r\n", "\n")
    assert "$LedgerSchema = '" + preflight.LEDGER_SCHEMA + "'" in sender
    assert "$MaxLedgerEntries = %d\n" % preflight.LEDGER_SLOTS in sender
    assert "$LedgerFullReason = '" + preflight.LEDGER_FULL_REASON + "'" in sender
    assert "$schema = '" + preflight.OVERFLOW_SCHEMA + "'" in sender
    assert ("$sendKey = Get-Sha256Hex ($Agent + \"`n\" + $ThreadId + \"`n\" + $LedgerFullReason)") in sender
    assert "[string]$entry.status -cnotin @('submitting', 'published', 'queued', 'uncertain')" in sender
    assert ("$intent = [ordered]@{key = $sendKey; status = 'submitting'; reason = $sendReason; task_id = $TaskId;\n"
            "            checkpoint_digest = $CheckpointDigest; progress_key = $ProgressKey;\n"
            "            at_utc = [DateTimeOffset]::UtcNow.ToString('o');\n"
            "            delivery_status = ''; event_ts_utc = ''}") in sender
    assert "{ $intent.incident = $incident }" in sender
    assert "[string]$delivery.delivery_status -cin @('canonical', 'queued', 'suppressed')" in sender
