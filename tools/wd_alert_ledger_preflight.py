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

Anything that is not exactly what the sender writes is UNKNOWN with no counts,
never a partial picture. ``reset_approved`` is always False, and the only
maintenance value is that an operator-reviewed procedure is required.

Not evaluated here, because it needs the file itself: the 256 KiB byte limit,
whether the file is the newest ledger of its folder, and whether any time in
it is in the future.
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

_LEDGER_KEYS = frozenset({"schema", "agent", "thread_id", "entries"})
_ENTRY_STATES = ("submitting", "published", "queued", "uncertain")
# Every field the sender writes into an entry. An older entry may hold only key and status.
_ENTRY_TEXT_FIELDS = ("reason", "task_id", "checkpoint_digest", "progress_key", "at_utc",
                      "delivery_status", "event_ts_utc", "incident")
_ENTRY_KEYS = frozenset(("key", "status") + _ENTRY_TEXT_FIELDS)
# What the sender can store beside each final status.
_DELIVERY_BY_STATE = {
    "submitting": frozenset({""}),
    "published": frozenset({"canonical"}),
    "queued": frozenset({"queued"}),
    "uncertain": frozenset({"", "canonical", "suppressed"}),
}
_OVERFLOW_KEYS = frozenset({"schema", "agent", "thread_id", "latched_overflow", "dropped_count",
                            "first_dropped_utc", "last_dropped_utc"})
_AGENT = re.compile(r"[a-z][a-z0-9_-]{1,32}\Z")
_THREAD = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_DROP_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{7}Z\Z")


class _Refused(ValueError):
    """Carries one fixed reason token."""


def _closing_notice_key(agent: str, thread_id: str) -> str:
    # The sender's own formula: one key per lane and thread, so it can be spent once.
    text = agent + "\n" + thread_id + "\n" + LEDGER_FULL_REASON
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_ledger(ledger) -> tuple[str, str, list]:
    if type(ledger) is not dict:
        raise _Refused("ledger_not_object")
    if set(ledger) != _LEDGER_KEYS:
        raise _Refused("ledger_keys")
    if ledger["schema"] != LEDGER_SCHEMA:
        raise _Refused("ledger_schema")
    agent, thread_id, entries = ledger["agent"], ledger["thread_id"], ledger["entries"]
    if (type(agent) is not str or not _AGENT.fullmatch(agent)
            or type(thread_id) is not str or not _THREAD.fullmatch(thread_id)):
        raise _Refused("ledger_identity")
    if type(entries) is not list:
        raise _Refused("entries_not_list")
    if len(entries) > LEDGER_SLOTS:
        raise _Refused("ledger_over_capacity")
    return agent, thread_id, entries


def _check_entry(entry) -> tuple[str, bool, bool]:
    """Return (status, is_closing_notice, is_legacy) for one valid entry."""
    if type(entry) is not dict or not set(entry) <= _ENTRY_KEYS:
        raise _Refused("entry_invalid")
    key, status = entry.get("key"), entry.get("status")
    if type(key) is not str or not _SHA256.fullmatch(key) or type(status) is not str or status not in _ENTRY_STATES:
        raise _Refused("entry_invalid")
    for name in _ENTRY_TEXT_FIELDS:
        if name in entry and (type(entry[name]) is not str or len(entry[name]) > MAX_TEXT):
            raise _Refused("entry_invalid")
    if "delivery_status" in entry and entry["delivery_status"] not in _DELIVERY_BY_STATE[status]:
        raise _Refused("entry_inconsistent")
    legacy = set(entry) == {"key", "status"}
    return status, entry.get("reason") == LEDGER_FULL_REASON, legacy


def _check_overflow(record, agent: str, thread_id: str) -> int:
    if type(record) is not dict or set(record) != _OVERFLOW_KEYS:
        raise _Refused("overflow_record_invalid")
    dropped, first, last = record["dropped_count"], record["first_dropped_utc"], record["last_dropped_utc"]
    # bool is an int subclass; an exact type check keeps True from counting as one refusal.
    if (record["schema"] != OVERFLOW_SCHEMA or record["agent"] != agent or record["thread_id"] != thread_id
            or record["latched_overflow"] is not True
            or type(dropped) is not int or not 1 <= dropped <= DROP_LIMIT
            or type(first) is not str or not _DROP_UTC.fullmatch(first)
            or type(last) is not str or not _DROP_UTC.fullmatch(last) or first > last):
        raise _Refused("overflow_record_invalid")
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
        "published_alerts": None, "pending_alerts": None, "uncertain_alerts": None,
        "closing_notice": "UNKNOWN", "pending_notices": None, "uncertain_notices": None,
        "legacy_entries": None, "unresolved_entries": None,
        "overflow_record": "UNKNOWN", "dropped_count_lower_bound": None,
        "reset_approved": False, "automatic_action": "none",
        "maintenance_decision": "operator_reviewed_procedure_required",
    }
    try:
        agent, thread_id, entries = _check_ledger(ledger)
        alerts = dict.fromkeys(_ENTRY_STATES, 0)
        notice_status = None
        legacy_count = 0
        last_index = len(entries) - 1
        for index, entry in enumerate(entries):
            status, is_notice, legacy = _check_entry(entry)
            legacy_count += 1 if legacy else 0
            if not is_notice:
                alerts[status] += 1
                continue
            # The sender writes the notice once, into the reserved last slot, under its own key.
            if (notice_status is not None or index != last_index or index != LEDGER_SLOTS - 1
                    or entry["key"] != _closing_notice_key(agent, thread_id) or "incident" in entry):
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
            published_alerts=alerts["published"], pending_alerts=pending_alerts,
            uncertain_alerts=alerts["uncertain"],
            closing_notice="ABSENT" if notice_status is None else notice_status.upper(),
            pending_notices=pending_notices, uncertain_notices=uncertain_notices,
            legacy_entries=legacy_count,
            unresolved_entries=pending_alerts + alerts["uncertain"] + pending_notices + uncertain_notices,
            overflow_record=record_state, dropped_count_lower_bound=dropped)
    except _Refused as refusal:
        result["reason"] = str(refusal)
    except Exception:
        # Fixed token only: no input, entry or traceback detail.
        result["reason"] = "preflight_internal_refusal"
    return result
