"""Offline preflight of one continuity alert ledger object for a maintenance decision.

The alert sender (ops/windows/reboot/Send-WdContinuityAlert.ps1) keeps one
ledger per conversation thread, bounded to 256 entries, and never evicts one.
Its ADR leaves a full ledger to a separately reviewed maintenance decision.
This module only describes a ledger for that decision. It never makes it.

``alert_ledger_preflight`` is a pure function of the objects it is given: it
opens no file, reads no clock and no environment, starts nothing and writes
nothing. The caller passes an already parsed ledger document and, optionally,
the parsed overflow record of the same thread. Only counts and fixed tokens
leave it: never an alert key, reason, task id, thread id or timestamp.

A ledger that fails one of the checks listed below is UNKNOWN with no counts,
never a partial picture. The checks are a lower bound, not a proof that the
sender wrote the ledger: what is not listed here is not checked.
``reset_approved`` is always False, and the only maintenance value is that an
operator-reviewed procedure is required.

Free slots. ``free_slots`` and ``full`` describe the file: capacity minus the
entries stored, and whether that is zero. The sender keeps the last slot for
one closing notice and stores no ordinary alert there: with 255 entries the
next alert is refused as a full ledger although one slot is free.
``free_alert_slots`` is therefore the number of further ordinary alerts the
sender would still store: capacity minus one minus the entries stored, never
below zero. It is 1 at 254 entries and 0 at 255 and at 256. Like every count
it is null when the ledger is UNKNOWN.

Keys. The sender answers a repeated alert from its stored entry and gives a
reopened alert a new key, so it never stores one key twice. A key that occurs
twice, in entries of any shape, makes the answer UNKNOWN: one alert would
otherwise be counted twice.

Entry shapes. The sender accepts any entry that has a valid key and status.
Three shapes are told apart here and counted apart:

* current: the nine fields the sender writes today (ten with ``incident``),
  checked field by field as listed next;
* legacy: key and status only, which the sender itself calls a legacy
  key-only receipt;
* older: a key, a status and only some of today's fields. Its other values
  are checked for type and length only, as before.

An entry with a field the sender never wrote, or a value of the wrong type, is
not a sender entry and makes the answer UNKNOWN.

Checks on a current entry:

* ``reason``, ``task_id``, ``checkpoint_digest`` and ``progress_key`` follow
  the patterns the sender applies to its inputs before it writes;
* ``incident``, when present, is 64 lowercase hexadecimal characters: the
  sender stores either a checkpoint fingerprint or an alert key there;
* ``at_utc`` is a real calendar date and clock time in ISO text with an
  offset. The sender writes seven fraction digits and ``+00:00``. A shell
  that turns JSON dates into date objects may spell a stored time differently
  when it rewrites the ledger, so one to seven fraction digits or none, and
  ``Z`` or any offset up to fourteen hours, are accepted. Text that is not
  such a time is refused;
* ``event_ts_utc`` is text taken from the delivery receipt and is not a time
  the sender validates: any text of at most 64 characters, or empty. It is
  not parsed here. An entry still in ``submitting`` was written before the
  delivery call, so there it is empty.

Overflow times. The sender writes both times as seven-digit UTC text ending in
Z and re-reads them with an exact parse. A time is checked here for ASCII
digits, that exact form and a real calendar date and clock time, and the first
time may not be later than the last. A real time in another ISO spelling
(fewer fraction digits, none, or a +00:00 offset) is not what the sender
writes, though a shell that turns JSON dates into date objects would let the
sender accept it; it is reported apart as ``overflow_time_not_sender_form``.

Not evaluated here, because it needs the file or a clock: the 256 KiB byte
limit, whether the file is the newest ledger of its folder, and whether any
time is in the future.
"""
from __future__ import annotations

import hashlib
import re

PREFLIGHT_SCHEMA = "wd.alert-ledger-preflight.v1"
LEDGER_SCHEMA = "wd.continuity-alert-ledger.v1"
OVERFLOW_SCHEMA = "wd.continuity-alert-overflow.v1"
LEDGER_SLOTS = 256
LEDGER_FULL_REASON = "alert_ledger_full"
DROP_LIMIT = 2147483647
MAX_TEXT = 4096
MAX_EVENT_TS = 64

_LEDGER_KEYS = frozenset({"schema", "agent", "thread_id", "entries"})
_ENTRY_STATES = ("submitting", "published", "queued", "uncertain")
# The nine fields of today's entry, and the one optional field.
_CURRENT_FIELDS = frozenset({"key", "status", "reason", "task_id", "checkpoint_digest", "progress_key",
                             "at_utc", "delivery_status", "event_ts_utc"})
_ENTRY_KEYS = _CURRENT_FIELDS | {"incident"}
# What the sender can leave beside each status. A failure after the receipt was
# read keeps the receipt's delivery value while the status falls to uncertain.
_DELIVERY_BY_STATE = {
    "submitting": frozenset({""}),
    "published": frozenset({"canonical"}),
    "queued": frozenset({"queued"}),
    "uncertain": frozenset({"", "canonical", "queued", "suppressed"}),
}
_OVERFLOW_KEYS = frozenset({"schema", "agent", "thread_id", "latched_overflow", "dropped_count",
                            "first_dropped_utc", "last_dropped_utc"})
# [0-9] and [a-z], never \d or \w: those also match digits and letters outside ASCII.
_AGENT = re.compile(r"[a-z][a-z0-9_-]{1,32}\Z")
_THREAD = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_REASON = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,127}\Z")
_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}\Z")
_SENDER_UTC = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\.([0-9]{7})Z\Z")
_OTHER_UTC = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{1,7})?(?:Z|\+00:00)\Z")
_ENTRY_UTC = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{1,7})?"
    r"(?:Z|[+-]([0-9]{2}):([0-9]{2}))\Z")
_MONTH_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


class _Refused(ValueError):
    """Carries one fixed reason token."""


def _closing_notice_key(agent: str, thread_id: str) -> str:
    # The sender's own formula: one key per lane and thread, so it can be spent once.
    text = agent + "\n" + thread_id + "\n" + LEDGER_FULL_REASON
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _real_time(year: int, month: int, day: int, hour: int, minute: int, second: int) -> bool:
    """A date and clock time that exists, years 0001 to 9999, no 24:00 and no leap second."""
    if not (1 <= year <= 9999 and 1 <= month <= 12 and hour <= 23 and minute <= 59 and second <= 59):
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    return 1 <= day <= _MONTH_DAYS[month - 1] + (1 if leap and month == 2 else 0)


def _entry_time_is_real(value: str) -> bool:
    """A stored entry time: a real date and clock time with Z or an offset of at most 14 hours."""
    match = _ENTRY_UTC.match(value) if len(value) <= 40 else None
    if match is None or not _real_time(*(int(part) for part in match.groups()[:6])):
        return False
    if match.group(7) is None:
        return True
    offset_hours, offset_minutes = int(match.group(7)), int(match.group(8))
    return offset_minutes <= 59 and (offset_hours < 14 or (offset_hours == 14 and offset_minutes == 0))


def _overflow_time(value) -> tuple:
    """Return the time as comparable numbers, or refuse with the reason that fits."""
    if type(value) is not str or len(value) > 40:
        raise _Refused("overflow_time_invalid")
    match = _SENDER_UTC.match(value)
    if match is None:
        other = _OTHER_UTC.match(value)
        if other is not None and _real_time(*(int(part) for part in other.groups())):
            raise _Refused("overflow_time_not_sender_form")
        raise _Refused("overflow_time_invalid")
    parts = tuple(int(part) for part in match.groups())
    if not _real_time(*parts[:6]):
        raise _Refused("overflow_time_invalid")
    return parts


def _check_ledger(ledger) -> tuple[str, str, list]:
    if type(ledger) is not dict:
        raise _Refused("ledger_not_object")
    if set(ledger) != _LEDGER_KEYS:
        raise _Refused("ledger_keys")
    if ledger["schema"] != LEDGER_SCHEMA:
        raise _Refused("ledger_schema")
    agent, thread_id, entries = ledger["agent"], ledger["thread_id"], ledger["entries"]
    if (type(agent) is not str or not _AGENT.match(agent)
            or type(thread_id) is not str or not _THREAD.match(thread_id)):
        raise _Refused("ledger_identity")
    if type(entries) is not list:
        raise _Refused("entries_not_list")
    if len(entries) > LEDGER_SLOTS:
        raise _Refused("ledger_over_capacity")
    return agent, thread_id, entries


def _check_entry(entry) -> tuple[str, bool, str]:
    """Return (status, is_closing_notice, shape) for one entry the sender could have written."""
    if type(entry) is not dict or not set(entry) <= _ENTRY_KEYS:
        raise _Refused("entry_invalid")
    for value in entry.values():
        if type(value) is not str or len(value) > MAX_TEXT:
            raise _Refused("entry_invalid")
    key, status = entry.get("key"), entry.get("status")
    if key is None or not _SHA256.match(key) or status not in _ENTRY_STATES:
        raise _Refused("entry_invalid")
    if "delivery_status" in entry and entry["delivery_status"] not in _DELIVERY_BY_STATE[status]:
        raise _Refused("entry_inconsistent")
    fields = set(entry)
    if fields == {"key", "status"}:
        shape = "legacy"
    elif fields - {"incident"} == _CURRENT_FIELDS:
        shape = "current"
        # The sender checks these four inputs before it writes anything.
        if (not _REASON.match(entry["reason"]) or not _TASK.match(entry["task_id"])
                or not _SHA256.match(entry["checkpoint_digest"])
                or (entry["progress_key"] != "" and not _SHA256.match(entry["progress_key"]))):
            raise _Refused("entry_inconsistent")
        # Closing notices replace the original reason but keep both checkpoint fields.
        unavailable = entry["checkpoint_digest"] == "0" * 64
        if entry["reason"] != LEDGER_FULL_REASON and (entry["reason"] == "checkpoint_unavailable") != unavailable:
            raise _Refused("entry_inconsistent")
        if entry["progress_key"] and (entry["progress_key"] == "0" * 64) != unavailable:
            raise _Refused("entry_inconsistent")
        if "incident" in entry and not _SHA256.match(entry["incident"]):
            raise _Refused("entry_incident_invalid")
        if not _entry_time_is_real(entry["at_utc"]):
            raise _Refused("entry_time_invalid")
        # Receipt text, bounded by the sender and never parsed; empty until the call returned.
        if len(entry["event_ts_utc"]) > MAX_EVENT_TS or (status == "submitting" and entry["event_ts_utc"] != ""):
            raise _Refused("entry_event_time_invalid")
    else:
        shape = "older"
    return status, entry.get("reason") == LEDGER_FULL_REASON, shape


def _check_overflow(record, agent: str, thread_id: str) -> int:
    if type(record) is not dict or set(record) != _OVERFLOW_KEYS:
        raise _Refused("overflow_record_invalid")
    dropped = record["dropped_count"]
    # bool is an int subclass; an exact type check keeps True from counting as one refusal.
    if (record["schema"] != OVERFLOW_SCHEMA or record["agent"] != agent or record["thread_id"] != thread_id
            or record["latched_overflow"] is not True
            or type(dropped) is not int or not 1 <= dropped <= DROP_LIMIT):
        raise _Refused("overflow_record_invalid")
    first = _overflow_time(record["first_dropped_utc"])
    last = _overflow_time(record["last_dropped_utc"])
    if first > last:
        raise _Refused("overflow_time_order")
    return dropped


def alert_ledger_preflight(ledger, overflow=None) -> dict:
    """Describe one parsed alert ledger, and optionally its parsed overflow record, in counts.

    ``overflow=None`` means the caller gave no record, which is reported as
    NOT_GIVEN and is not a statement that none exists. Nothing raises: every
    refusal is observation_status UNKNOWN with one fixed reason and no counts.
    """
    result = {
        "schema": PREFLIGHT_SCHEMA, "authority": "none",
        "scope": "offline_alert_ledger_preflight_not_approval",
        "observation_status": "UNKNOWN", "reason": "ledger_not_object",
        "capacity_slots": LEDGER_SLOTS, "used_slots": None, "free_slots": None, "full": None,
        "free_alert_slots": None,
        "published_alerts": None, "pending_alerts": None, "uncertain_alerts": None,
        "closing_notice": "UNKNOWN", "pending_notices": None, "uncertain_notices": None,
        "current_entries": None, "legacy_entries": None, "older_entries": None,
        "unresolved_entries": None,
        "overflow_record": "UNKNOWN", "dropped_count_lower_bound": None,
        "reset_approved": False, "automatic_action": "none",
        "maintenance_decision": "operator_reviewed_procedure_required",
    }
    try:
        agent, thread_id, entries = _check_ledger(ledger)
        alerts = dict.fromkeys(_ENTRY_STATES, 0)
        shapes = {"current": 0, "legacy": 0, "older": 0}
        notice_status = None
        seen_keys = set()
        last_index = len(entries) - 1
        for index, entry in enumerate(entries):
            status, is_notice, shape = _check_entry(entry)
            # The sender never stores one key twice; counting it twice would overstate.
            if entry["key"] in seen_keys:
                raise _Refused("entry_key_duplicate")
            seen_keys.add(entry["key"])
            shapes[shape] += 1
            if not is_notice:
                alerts[status] += 1
                continue
            # The sender writes the notice once, into the reserved last slot, under its
            # own key, in today's shape and without an incident.
            if (notice_status is not None or index != last_index or index != LEDGER_SLOTS - 1
                    or shape != "current" or "incident" in entry
                    or entry["key"] != _closing_notice_key(agent, thread_id)):
                raise _Refused("closing_notice_inconsistent")
            notice_status = status
        dropped = None
        record_state = "NOT_GIVEN"
        if overflow is not None:
            dropped = _check_overflow(overflow, agent, thread_id)
            record_state = "OBSERVED"
        used = len(entries)
        pending_notices = 1 if notice_status in ("submitting", "queued") else 0
        uncertain_notices = 1 if notice_status == "uncertain" else 0
        pending_alerts = alerts["submitting"] + alerts["queued"]
        result.update(
            observation_status="OBSERVED", reason="observed",
            used_slots=used, free_slots=LEDGER_SLOTS - used, full=used >= LEDGER_SLOTS,
            # The last slot only ever takes the closing notice, never an ordinary alert.
            free_alert_slots=max(0, LEDGER_SLOTS - 1 - used),
            published_alerts=alerts["published"], pending_alerts=pending_alerts,
            uncertain_alerts=alerts["uncertain"],
            closing_notice="ABSENT" if notice_status is None else notice_status.upper(),
            pending_notices=pending_notices, uncertain_notices=uncertain_notices,
            current_entries=shapes["current"], legacy_entries=shapes["legacy"],
            older_entries=shapes["older"],
            unresolved_entries=pending_alerts + alerts["uncertain"] + pending_notices + uncertain_notices,
            overflow_record=record_state, dropped_count_lower_bound=dropped)
    except _Refused as refusal:
        result["reason"] = str(refusal)
    except Exception:
        # Fixed token only: no input, entry or traceback detail.
        result["reason"] = "preflight_internal_refusal"
    return result
