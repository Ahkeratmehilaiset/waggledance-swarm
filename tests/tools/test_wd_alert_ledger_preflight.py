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
# The entry time comes from a date-with-offset value, so it ends in an offset, not in Z
# (from memory of the .NET round-trip format; the module does not depend on it).
_AT = "2026-12-30T12:00:00.0000000+00:00"
_EVENT_AT = "2026-12-30T12:00:01.0000000Z"
_COUNT_FIELDS = ("used_slots", "free_slots", "full", "free_alert_slots", "published_alerts", "pending_alerts", "uncertain_alerts",
                 "pending_notices", "uncertain_notices", "current_entries", "legacy_entries", "older_entries",
                 "unresolved_entries", "dropped_count_lower_bound")
_DELIVERY = {"submitting": "", "published": "canonical", "queued": "queued", "uncertain": "suppressed"}


def _key(index: int) -> str:
    return hashlib.sha256(("synthetic-%d" % index).encode("ascii")).hexdigest()


def _entry(index: int, status: str = "published", **changes) -> dict:
    """One entry with every field the sender writes for an ordinary alert."""
    entry = {"key": _key(index), "status": status, "reason": "hold_possible", "task_id": _TASK,
             "checkpoint_digest": "c" * 64, "progress_key": "d" * 64, "at_utc": _AT,
             "delivery_status": _DELIVERY[status], "event_ts_utc": _EVENT_AT if status == "published" else ""}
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


@pytest.mark.parametrize("changes", [
    {"checkpoint_digest": "0" * 64, "progress_key": ""},
    {"reason": "checkpoint_unavailable"},
    {"progress_key": "0" * 64},
    {"reason": "checkpoint_unavailable", "checkpoint_digest": "0" * 64},
])
def test_checkpoint_sentinel_mismatch_refuses_counts(changes):
    _assert_unknown(preflight.alert_ledger_preflight(_ledger([_entry(1, **changes)])), "entry_inconsistent")


@pytest.mark.parametrize("progress", ["", "0" * 64])
def test_unavailable_checkpoint_and_rewritten_closing_reason(progress):
    fields = dict(checkpoint_digest="0" * 64, progress_key=progress)
    ordinary = _entry(1, reason="checkpoint_unavailable", **fields)
    assert preflight.alert_ledger_preflight(_ledger([ordinary]))["observation_status"] == "OBSERVED"
    full = _full()
    full["entries"][-1].update(fields)
    assert preflight.alert_ledger_preflight(full)["observation_status"] == "OBSERVED"
    full["entries"][-1]["progress_key"] = "d" * 64
    _assert_unknown(preflight.alert_ledger_preflight(full), "entry_inconsistent")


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
               + [{"key": _key(11), "status": "published"}, {"key": _key(12), "status": "queued"}]
               + [{"key": _key(13), "status": "published", "reason": "hold_possible", "task_id": _TASK},
                  _entry(14, incident="e" * 64), _entry(15, progress_key="")])
    shown = preflight.alert_ledger_preflight(_ledger(entries))
    _assert_never_approves(shown)
    assert shown["observation_status"] == "OBSERVED" and shown["reason"] == "observed"
    assert shown["used_slots"] == 16 and shown["free_slots"] == 240 and shown["full"] is False
    assert shown["free_alert_slots"] == 239
    assert shown["published_alerts"] == 9 and shown["pending_alerts"] == 4 and shown["uncertain_alerts"] == 3
    assert shown["closing_notice"] == "ABSENT"
    assert shown["pending_notices"] == 0 and shown["uncertain_notices"] == 0
    assert shown["current_entries"] == 13 and shown["legacy_entries"] == 2 and shown["older_entries"] == 1
    assert shown["unresolved_entries"] == 7
    assert shown["overflow_record"] == "NOT_GIVEN" and shown["dropped_count_lower_bound"] is None


def test_an_empty_ledger_is_observed_and_still_not_an_approval() -> None:
    shown = preflight.alert_ledger_preflight(_ledger([]))
    _assert_never_approves(shown)
    assert shown["observation_status"] == "OBSERVED"
    assert shown["used_slots"] == 0 and shown["free_slots"] == 256 and shown["full"] is False
    assert shown["free_alert_slots"] == 255
    assert shown["unresolved_entries"] == 0 and shown["closing_notice"] == "ABSENT"


@pytest.mark.parametrize("status,pending,uncertain", [
    ("published", 0, 0), ("queued", 1, 0), ("submitting", 1, 0), ("uncertain", 0, 1)])
def test_a_full_ledger_counts_its_closing_notice_apart_from_the_alerts(status, pending, uncertain) -> None:
    shown = preflight.alert_ledger_preflight(_full(status), _overflow())
    _assert_never_approves(shown)
    assert shown["observation_status"] == "OBSERVED"
    assert shown["used_slots"] == 256 and shown["free_slots"] == 0 and shown["full"] is True
    assert shown["free_alert_slots"] == 0
    assert shown["published_alerts"] == 255 and shown["pending_alerts"] == 0 and shown["uncertain_alerts"] == 0
    assert shown["closing_notice"] == status.upper()
    assert shown["pending_notices"] == pending and shown["uncertain_notices"] == uncertain
    assert shown["unresolved_entries"] == pending + uncertain
    assert shown["overflow_record"] == "OBSERVED" and shown["dropped_count_lower_bound"] == 7


def test_a_full_ledger_without_a_notice_is_observed_with_the_notice_absent() -> None:
    shown = preflight.alert_ledger_preflight(_ledger([_entry(index) for index in range(256)]))
    assert shown["observation_status"] == "OBSERVED" and shown["full"] is True
    assert shown["closing_notice"] == "ABSENT" and shown["published_alerts"] == 256
    assert shown["free_slots"] == 0 and shown["free_alert_slots"] == 0


@pytest.mark.parametrize("used,free,full,free_alerts", [
    (253, 3, False, 2), (254, 2, False, 1), (255, 1, False, 0), (256, 0, True, 0)])
def test_the_reserved_last_slot_is_not_counted_as_room_for_an_ordinary_alert(used, free, full, free_alerts) -> None:
    # Synthetic ledgers only. At 255 the file has one free slot and is not full,
    # yet the sender would store only its closing notice there.
    shown = preflight.alert_ledger_preflight(_ledger([_entry(index) for index in range(used)]))
    _assert_never_approves(shown)
    assert shown["observation_status"] == "OBSERVED" and shown["closing_notice"] == "ABSENT"
    assert shown["used_slots"] == used and shown["free_slots"] == free and shown["full"] is full
    assert shown["free_alert_slots"] == free_alerts
    assert type(shown["free_alert_slots"]) is int


@pytest.mark.parametrize("name,entries,reason", [
    ("over_capacity", [_entry(index) for index in range(257)], "ledger_over_capacity"),
    ("repeated_key_at_255", [_entry(index) for index in range(254)] + [_entry(0)], "entry_key_duplicate"),
])
def test_an_unknown_ledger_states_no_room_for_alerts_either(name, entries, reason) -> None:
    shown = preflight.alert_ledger_preflight(_ledger(entries))
    _assert_unknown(shown, reason)
    assert shown["free_alert_slots"] is None and shown["free_slots"] is None and shown["full"] is None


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
    ("uncertain_delivery_other", _mutated(lambda doc: doc["entries"][3].update(status="uncertain",
                                                                                delivery_status="lost")),
     "entry_inconsistent"),
    ("reason_upper", _mutated(lambda doc: doc["entries"][3].update(reason="Hold_Possible")), "entry_inconsistent"),
    ("reason_empty", _mutated(lambda doc: doc["entries"][3].update(reason="")), "entry_inconsistent"),
    ("task_with_space", _mutated(lambda doc: doc["entries"][3].update(task_id="a task")), "entry_inconsistent"),
    ("task_too_long", _mutated(lambda doc: doc["entries"][3].update(task_id="t" * 201)), "entry_inconsistent"),
    ("digest_short", _mutated(lambda doc: doc["entries"][3].update(checkpoint_digest="c" * 63)),
     "entry_inconsistent"),
    ("digest_wide_digits", _mutated(lambda doc: doc["entries"][3].update(checkpoint_digest="\uff11" * 64)),
     "entry_inconsistent"),
    ("progress_key_upper", _mutated(lambda doc: doc["entries"][3].update(progress_key="D" * 64)),
     "entry_inconsistent"),
    ("key_wide_digits", _mutated(lambda doc: doc["entries"][3].update(key="\u0661" * 64)), "entry_invalid"),
    ("notice_older_shape", _mutated(lambda doc: doc["entries"][255].pop("at_utc")),
     "closing_notice_inconsistent"),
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
])
def test_an_invalid_overflow_record_makes_the_whole_answer_unknown(name, record) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(_full(), record), "overflow_record_invalid")


def _both(stamp) -> dict:
    return _overflow(first_dropped_utc=stamp, last_dropped_utc=stamp)


@pytest.mark.parametrize("name,record", [
    # The reproduced case: the right shape, no such month, day, hour, minute or second.
    ("impossible_everything", _both("2027-99-99T99:99:99.0000000Z")),
    ("month_zero", _both("2027-00-10T10:00:00.0000000Z")),
    ("month_thirteen", _both("2027-13-10T10:00:00.0000000Z")),
    ("day_zero", _both("2027-01-00T10:00:00.0000000Z")),
    ("day_32", _both("2027-01-32T10:00:00.0000000Z")),
    ("april_31", _both("2027-04-31T10:00:00.0000000Z")),
    ("february_30", _both("2028-02-30T10:00:00.0000000Z")),
    ("february_29_plain_year", _both("2027-02-29T10:00:00.0000000Z")),
    ("february_29_century", _both("1900-02-29T10:00:00.0000000Z")),
    ("hour_24", _both("2027-01-01T24:00:00.0000000Z")),
    ("minute_60", _both("2027-01-01T10:60:00.0000000Z")),
    ("leap_second", _both("2027-01-01T23:59:60.0000000Z")),
    ("year_zero", _both("0000-01-01T00:00:00.0000000Z")),
    ("arabic_indic_digits", _both("\u0662\u0660\u0662\u0667-01-01T10:00:00.0000000Z")),
    ("wide_digit_in_fraction", _both("2027-01-01T10:00:00.000000\uff10Z")),
    ("eight_fraction_digits", _both("2027-01-01T10:00:00.00000000Z")),
    ("lower_case_t", _both("2027-01-01t10:00:00.0000000Z")),
    ("lower_case_z", _both("2027-01-01T10:00:00.0000000z")),
    ("no_zone", _both("2027-01-01T10:00:00.0000000")),
    ("other_offset", _both("2027-01-01T10:00:00.0000000+02:00")),
    ("space_separator", _both("2027-01-01 10:00:00.0000000Z")),
    ("trailing_newline", _both("2027-01-01T10:00:00.0000000Z\n")),
    ("leading_space", _both(" 2027-01-01T10:00:00.0000000Z")),
    ("date_only", _both("2027-01-01")),
    ("empty", _both("")),
    ("number", _both(5)),
    ("null", _both(None)),
    ("list", _both(["2027-01-01T10:00:00.0000000Z"])),
    ("very_long", _both("2" * 5000)),
    ("impossible_in_other_form", _both("2027-99-99T99:99:99Z")),
    ("only_first_impossible", _overflow(first_dropped_utc="2026-02-30T12:00:00.0000000Z")),
    ("only_last_impossible", _overflow(last_dropped_utc="2026-12-32T13:00:00.0000000Z")),
])
def test_a_time_that_does_not_exist_or_is_not_a_time_is_refused(name, record) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(_full(), record), "overflow_time_invalid")


@pytest.mark.parametrize("name,record", [
    ("six_digits", _both("2026-12-30T12:00:00.000000Z")),
    ("one_digit", _both("2026-12-30T12:00:00.0Z")),
    ("no_fraction", _both("2026-12-30T12:00:00Z")),
    ("zero_offset", _both("2026-12-30T12:00:00.0000000+00:00")),
    ("only_first_other_form", _overflow(first_dropped_utc="2026-12-30T12:00:00Z")),
    ("only_last_other_form", _overflow(last_dropped_utc="2026-12-30T13:00:00Z")),
])
def test_a_real_time_in_another_spelling_is_told_apart_from_an_impossible_one(name, record) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(_full(), record), "overflow_time_not_sender_form")


@pytest.mark.parametrize("name,first,last", [
    ("an_hour", "2026-12-30T14:00:00.0000000Z", "2026-12-30T13:00:00.0000000Z"),
    ("one_tick", "2026-12-30T13:00:00.0000001Z", "2026-12-30T13:00:00.0000000Z"),
    ("a_year", "2027-01-01T00:00:00.0000000Z", "2026-12-31T23:59:59.9999999Z"),
])
def test_a_first_time_later_than_the_last_is_refused(name, first, last) -> None:
    record = _overflow(first_dropped_utc=first, last_dropped_utc=last)
    _assert_unknown(preflight.alert_ledger_preflight(_full(), record), "overflow_time_order")


@pytest.mark.parametrize("name,first,last", [
    ("same_instant", "2026-12-30T13:00:00.0000000Z", "2026-12-30T13:00:00.0000000Z"),
    ("one_tick_apart", "2026-12-30T13:00:00.0000000Z", "2026-12-30T13:00:00.0000001Z"),
    ("leap_day", "2028-02-29T00:00:00.0000000Z", "2028-02-29T23:59:59.9999999Z"),
    ("century_leap_day", "2000-02-29T00:00:00.0000000Z", "2000-03-01T00:00:00.0000000Z"),
    ("first_and_last_year", "0001-01-01T00:00:00.0000000Z", "9999-12-31T23:59:59.9999999Z"),
])
def test_real_times_in_the_sender_form_and_in_order_are_observed(name, first, last) -> None:
    record = _overflow(first_dropped_utc=first, last_dropped_utc=last)
    shown = preflight.alert_ledger_preflight(_full(), record)
    _assert_never_approves(shown)
    assert shown["observation_status"] == "OBSERVED" and shown["overflow_record"] == "OBSERVED", shown
    assert shown["dropped_count_lower_bound"] == 7


@pytest.mark.parametrize("name,entries", [
    ("two_current", [_entry(1), _entry(1)]),
    ("current_then_other_status", [_entry(1), _entry(2), _entry(1, "uncertain")]),
    ("legacy_twice", [{"key": _key(1), "status": "published"}, {"key": _key(1), "status": "published"}]),
    ("legacy_and_current", [{"key": _key(1), "status": "queued"}, _entry(1)]),
    ("older_and_current", [_entry(1), {"key": _key(1), "status": "published", "reason": "hold_possible"}]),
    ("far_apart", [_entry(index) for index in range(200)] + [_entry(0)]),
])
def test_a_key_that_occurs_twice_is_refused_and_never_counted_twice(name, entries) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(_ledger(entries)), "entry_key_duplicate")


@pytest.mark.parametrize("name,incident", [
    ("text", "not-a-digest"), ("empty", ""), ("upper", "E" * 64), ("short", "e" * 63), ("long", "e" * 65),
    ("not_hex", "g" * 64), ("wide_digits", "\uff11" * 64), ("trailing_newline", "e" * 64 + "\n"),
])
def test_an_incident_that_is_not_a_digest_is_refused_in_a_current_entry(name, incident) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(_ledger([_entry(1, incident=incident)])),
                    "entry_incident_invalid")


@pytest.mark.parametrize("name,stamp", [
    ("empty", ""), ("word", "yesterday"), ("lead_case", "2027-99-99T99:99:99.0000000+00:00"),
    ("month_13", "2026-13-01T00:00:00.0000000+00:00"), ("day_0", "2026-01-00T00:00:00.0000000+00:00"),
    ("feb_30", "2026-02-30T00:00:00.0000000+00:00"), ("feb_29_plain_year", "2027-02-29T00:00:00.0000000+00:00"),
    ("hour_24", "2026-01-01T24:00:00.0000000+00:00"), ("minute_60", "2026-01-01T00:60:00.0000000+00:00"),
    ("second_60", "2026-01-01T00:00:60.0000000+00:00"), ("year_0", "0000-01-01T00:00:00.0000000+00:00"),
    ("no_offset", "2026-01-01T00:00:00.0000000"), ("offset_15", "2026-01-01T00:00:00.0000000+15:00"),
    ("offset_14_30", "2026-01-01T00:00:00.0000000+14:30"), ("offset_minute_60", "2026-01-01T00:00:00.0000000+01:60"),
    ("eight_digits", "2026-01-01T00:00:00.00000000+00:00"), ("space", "2026-01-01 00:00:00.0000000+00:00"),
    ("lower_t", "2026-01-01t00:00:00.0000000+00:00"), ("date_only", "2026-01-01"),
    ("wide_digits", "\uff12\uff10\uff12\uff16-01-01T00:00:00.0000000+00:00"),
    ("trailing_newline", "2026-01-01T00:00:00.0000000+00:00\n"), ("long", "2026-01-01T00:00:00.0000000+00:00" + " " * 20),
])
def test_an_entry_time_that_does_not_exist_or_is_not_a_time_is_refused(name, stamp) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(_ledger([_entry(1, at_utc=stamp)])), "entry_time_invalid")


@pytest.mark.parametrize("name,stamp", [
    ("sender_form", "2026-12-30T12:00:00.1234567+00:00"), ("z", "2026-12-30T12:00:00.1234567Z"),
    ("no_fraction", "2026-12-30T12:00:00Z"), ("three_digits", "2026-12-30T12:00:00.123+00:00"),
    ("local_offset", "2026-12-30T14:00:00.1234567+02:00"), ("west_offset", "2026-12-30T07:00:00.1234567-05:00"),
    ("offset_14", "2026-12-31T02:00:00.0000000+14:00"), ("leap_day", "2028-02-29T23:59:59.9999999+00:00"),
    ("first_year", "0001-01-01T00:00:00.0000000+00:00"), ("last_year", "9999-12-31T23:59:59.9999999+00:00"),
])
def test_a_real_entry_time_is_observed_in_every_spelling_a_rewriting_shell_may_leave(name, stamp) -> None:
    shown = preflight.alert_ledger_preflight(_ledger([_entry(1, at_utc=stamp)]))
    assert shown["observation_status"] == "OBSERVED" and shown["published_alerts"] == 1, shown


@pytest.mark.parametrize("name,status,text", [
    ("empty_published", "published", ""), ("empty_queued", "queued", ""), ("empty_uncertain", "uncertain", ""),
    ("empty_submitting", "submitting", ""), ("time", "published", "2026-12-30T12:00:01.0000000Z"),
    ("not_a_time", "published", "99 o'clock, not parsed"), ("longest", "queued", "x" * 64),
    ("uncertain_with_text", "uncertain", "after a failed final step"),
])
def test_the_receipt_time_is_opaque_bounded_text_or_empty(name, status, text) -> None:
    shown = preflight.alert_ledger_preflight(_ledger([_entry(1, status, event_ts_utc=text)]))
    assert shown["observation_status"] == "OBSERVED" and shown["used_slots"] == 1, shown


@pytest.mark.parametrize("name,status,text", [
    ("too_long", "published", "x" * 65), ("too_long_uncertain", "uncertain", "x" * 65),
    ("submitting_with_text", "submitting", "2026-12-30T12:00:01.0000000Z"), ("submitting_with_space", "submitting", " "),
])
def test_a_receipt_time_the_sender_could_not_have_stored_is_refused(name, status, text) -> None:
    _assert_unknown(preflight.alert_ledger_preflight(_ledger([_entry(1, status, event_ts_utc=text)])),
                    "entry_event_time_invalid")


def test_older_shapes_keep_their_loose_values_while_duplicate_keys_are_still_refused() -> None:
    # Historical shapes: values outside today's rules stay accepted there, as before.
    entries = [{"key": _key(0), "status": "published", "incident": "stored by an older sender"},
               {"key": _key(1), "status": "queued", "at_utc": "not a time", "event_ts_utc": "x" * 200},
               {"key": _key(2), "status": "uncertain"}]
    shown = preflight.alert_ledger_preflight(_ledger(entries))
    assert shown["observation_status"] == "OBSERVED"
    assert shown["older_entries"] == 2 and shown["legacy_entries"] == 1 and shown["current_entries"] == 0
    _assert_unknown(preflight.alert_ledger_preflight(_ledger(entries + [dict(entries[2])])), "entry_key_duplicate")


def test_an_uncertain_entry_may_keep_the_queued_value_of_its_receipt() -> None:
    # The sender reads the receipt first; a failure after that leaves status uncertain
    # beside the delivery value already taken from the receipt.
    entries = [_entry(0, "uncertain", delivery_status="queued"), _entry(1)]
    shown = preflight.alert_ledger_preflight(_ledger(entries))
    assert shown["observation_status"] == "OBSERVED" and shown["uncertain_alerts"] == 1
    assert shown["pending_alerts"] == 0 and shown["unresolved_entries"] == 1


def test_entries_in_older_shapes_are_counted_apart_and_never_refused_for_their_age() -> None:
    entries = [{"key": _key(0), "status": "uncertain"},
               {"key": _key(1), "status": "queued", "task_id": "not checked in an older shape !"},
               {"key": _key(2), "status": "published", "delivery_status": "canonical"},
               _entry(3)]
    shown = preflight.alert_ledger_preflight(_ledger(entries))
    assert shown["observation_status"] == "OBSERVED"
    assert shown["current_entries"] == 1 and shown["legacy_entries"] == 1 and shown["older_entries"] == 2
    assert shown["uncertain_alerts"] == 1 and shown["pending_alerts"] == 1 and shown["published_alerts"] == 2


def test_the_largest_stored_lower_bound_is_reported_as_given() -> None:
    shown = preflight.alert_ledger_preflight(_full(), _overflow(dropped_count=2147483647))
    assert shown["observation_status"] == "OBSERVED" and shown["dropped_count_lower_bound"] == 2147483647


def test_only_counts_and_fixed_tokens_leave_and_the_inputs_are_not_changed() -> None:
    ledger, record = _full("uncertain"), _overflow()
    before = (copy.deepcopy(ledger), copy.deepcopy(record))
    shown = preflight.alert_ledger_preflight(ledger, record)
    assert (ledger, record) == before
    text = json.dumps(shown, sort_keys=True)
    for private in (_THREAD, _AGENT, _TASK, _AT, _EVENT_AT, "hold_possible", "c" * 64, "d" * 64, _key(1),
                    ledger["entries"][255]["key"], "2026-12-30T13:00:00.0000000Z"):
        assert private not in text
    assert set(shown) == {
        "schema", "authority", "scope", "observation_status", "reason", "capacity_slots", "used_slots",
        "free_slots", "full", "free_alert_slots", "published_alerts", "pending_alerts", "uncertain_alerts",
        "closing_notice",
        "pending_notices", "uncertain_notices", "current_entries", "legacy_entries", "older_entries",
        "unresolved_entries", "overflow_record",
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
    # The four inputs a current entry is checked against, and the overflow time rule.
    assert "if ($Reason -cnotmatch '^[a-z0-9][a-z0-9_.:-]{0,127}$')" in sender
    assert "if ($TaskId -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$')" in sender
    assert "if ($CheckpointDigest -cnotmatch '^[0-9a-f]{64}$')" in sender
    assert "if ($ProgressKey -cnotmatch '^[0-9a-f]{64}$')" in sender
    assert "$now = [DateTime]::UtcNow.ToString('o')" in sender
    assert "if ($stamp -isnot [string] -or !$stamp.EndsWith('Z')) { throw 'overflow_time' }" in sender
    assert "[void][DateTime]::ParseExact($stamp, 'o', [Globalization.CultureInfo]::InvariantCulture," in sender
    assert "if ($first -cgt $last -or $last -cgt $now) { throw 'overflow_clock' }" in sender
    assert "# Legacy key-only receipts lack lifecycle information." in sender
    # One key is never stored twice: a repeat is answered from the stored entry, a reopen gets a new key.
    assert "            $alertKey = $entry.key\n" in sender
    assert ('$alertKey = Get-Sha256Hex ("reopen|" + $incident + "|" + $ledger.entries[$lastIndex].key)') in sender
    # The incident is a fingerprint or an alert key, both lowercase digests.
    assert "$incident = if ($hold) { $hold } else { $alertKey }" in sender
    assert "return Get-Sha256Hex ($Reason + '|' + $stable)" in sender
    # The receipt time is bounded text that the sender does not parse.
    assert "$MaxEventTsLength = %d\n" % preflight.MAX_EVENT_TS in sender
    assert "if ($eventTs.Length -gt $MaxEventTsLength) { $eventTs = '' }" in sender
    assert "else { $eventTs = [string]$tsValue }" in sender
    # No pattern in the module may use a class that also matches outside ASCII.
    for pattern in (value.pattern for value in vars(preflight).values() if hasattr(value, "pattern")):
        assert "\\d" not in pattern and "\\w" not in pattern and "\\s" not in pattern
