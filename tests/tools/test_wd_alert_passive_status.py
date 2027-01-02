"""Synthetic tests of the passive alert ledger status; never read a live ledger.

Every ledger, overflow record, fleet file and bridge log here is built by the
test under tmp_path. The sender script is never called. The properties under
test: the observation is read-only and content-free, used slots are told apart
from pending entries, a full ledger is latched even with no overflow record,
and anything missing, malformed, oversized, foreign, superseded or unreadable
is UNKNOWN, never healthy. Without the two new arguments the status command
prints exactly the keys it printed before.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from tools import wd_bridge_mind_session as session
from test_wd_bridge_mind_direct_baseline import publication  # noqa: F401  (shared synthetic fixture)


AGENT = "codex-lead-1"
THREAD = "aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb"
OTHER_THREAD = "cccccccc-1111-4222-8333-dddddddddddd"
AS_OF = datetime(2026, 12, 30, 17, 0, 0, tzinfo=timezone.utc)
BASE_NS = 1_798_650_000 * 10 ** 9
# Two whole seconds: a difference every file system here can store.
STEP_NS = 2 * 10 ** 9
PRIVATE_REASON = "synthetic_private_reason_code"
PRIVATE_TASK = "synthetic/private-task-name"
PRIVATE_DIGEST = "ab" * 32
LEDGER_SCHEMA = "wd.continuity-alert-ledger.v1"
OVERFLOW_SCHEMA = "wd.continuity-alert-overflow.v1"
KEYS = {"schema", "authority", "scope", "lane", "as_of_utc", "observation_status", "reason",
        "capacity_slots", "used_slots", "queue_depth", "uncertain_slots", "latched_overflow",
        "overflow_record", "dropped_count_lower_bound", "first_dropped_utc", "last_dropped_utc"}
DIRECT_KEYS = {"schema", "authority", "scope", "lane", "fleet_sha256", "coverage", "generation",
               "continuity", "sender_authentication", "as_of_utc", "observation_status", "facts"}
UUIDS = {
    "codex-lead-1": "11111111-1111-4111-8111-111111111111",
    "codex-tools-1": "22222222-2222-4222-8222-222222222222",
    "claude-rco-1": "33333333-3333-4333-8333-333333333333",
    "claude-rco-2": "44444444-4444-4444-8444-444444444444",
    "fable-5": "55555555-5555-4555-8555-555555555555",
}
REMOVE = object()


def entry_key(index):
    return hashlib.sha256(b"synthetic-alert-%d" % index).hexdigest()


def entry(index, status):
    # The shape the sender writes; every free-text field carries a marker that
    # must never appear in the observation.
    return {"key": entry_key(index), "status": status, "reason": PRIVATE_REASON, "task_id": PRIVATE_TASK,
            "checkpoint_digest": PRIVATE_DIGEST, "progress_key": "",
            "at_utc": "2026-12-30T16:00:00.0000000+00:00", "delivery_status": "", "event_ts_utc": ""}


def ledger_name(thread=THREAD):
    return "continuity-alert-v1-" + thread + ".json"


def overflow_name(thread=THREAD):
    return "continuity-alert-overflow-v1-" + thread + ".json"


def set_mtime(path, mtime_ns):
    os.utime(path, ns=(mtime_ns, mtime_ns))


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "lane" / ".codex-audit" / "wd-turn-loop"
    path.mkdir(parents=True)
    return path


def write_ledger(folder, statuses, *, thread=THREAD, mtime_ns=BASE_NS, **changes):
    body = {"schema": LEDGER_SCHEMA, "agent": AGENT, "thread_id": thread,
            "entries": [entry(index, status) for index, status in enumerate(statuses)]}
    body.update(changes)
    for name in [name for name, value in body.items() if value is REMOVE]:
        del body[name]
    path = folder / ledger_name(thread)
    path.write_bytes(json.dumps(body, separators=(",", ":")).encode("utf-8"))
    set_mtime(path, mtime_ns)
    return path


def write_raw_ledger(folder, raw, *, thread=THREAD, mtime_ns=BASE_NS):
    path = folder / ledger_name(thread)
    path.write_bytes(raw)
    set_mtime(path, mtime_ns)
    return path


def overflow_body(**changes):
    body = {"schema": OVERFLOW_SCHEMA, "agent": AGENT, "thread_id": THREAD, "latched_overflow": True,
            "dropped_count": 3, "first_dropped_utc": "2026-12-30T15:00:00.0000000Z",
            "last_dropped_utc": "2026-12-30T16:30:00.1234567Z"}
    body.update(changes)
    for name in [name for name, value in body.items() if value is REMOVE]:
        del body[name]
    return body


def write_overflow(folder, *, raw=None, **changes):
    path = folder / overflow_name()
    if raw is None:
        raw = json.dumps(overflow_body(**changes), separators=(",", ":")).encode("utf-8")
    path.write_bytes(raw)
    return path


def observe(ledger_dir, thread_id=THREAD, agent=AGENT):
    view = session._alert_passive_status(ledger_dir=ledger_dir, thread_id=thread_id, agent=agent, as_of=AS_OF)
    assert set(view) == KEYS
    assert view["schema"] == "wd.alert-passive-status.v1" and view["authority"] == "none"
    assert view["scope"] == "passive_alert_ledger_not_gate" and view["lane"] == agent
    assert view["as_of_utc"] == "2026-12-30T17:00:00.000000Z" and view["capacity_slots"] == 256
    assert view["observation_status"] in ("OBSERVED", "UNKNOWN")
    assert view["overflow_record"] in ("OBSERVED", "ABSENT", "UNKNOWN")
    # The reason is a fixed lowercase token, never free text.
    assert type(view["reason"]) is str and view["reason"].replace("_", "").isalpha() and view["reason"].islower()
    json.dumps(view, allow_nan=False)
    return view


def assert_unknown(view, reason):
    assert view["observation_status"] == "UNKNOWN" and view["reason"] == reason
    for name in ("used_slots", "queue_depth", "uncertain_slots", "latched_overflow",
                 "dropped_count_lower_bound", "first_dropped_utc", "last_dropped_utc"):
        assert view[name] is None, name
    assert view["overflow_record"] == "UNKNOWN"


def snapshot(root):
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else None
            for path in sorted(root.rglob("*"))}


# ---------------------------------------------------------------- a readable ledger

@pytest.mark.parametrize("repeat_status", ["queued", "published"])
def test_duplicate_key_cannot_create_a_full_ledger(folder, repeat_status):
    entries = [entry(index, "queued") for index in range(255)]
    write_ledger(folder, [], entries=entries + [entry(0, repeat_status)])
    assert_unknown(observe(folder), "ledger_invalid")


def test_used_slots_are_told_apart_from_pending_and_uncertain_entries(folder):
    write_ledger(folder, ["published", "published", "submitting", "queued", "uncertain"])
    view = observe(folder)
    assert view["observation_status"] == "OBSERVED" and view["reason"] == "observed"
    assert view["used_slots"] == 5
    assert view["queue_depth"] == 2
    assert view["uncertain_slots"] == 1
    assert view["latched_overflow"] is False
    assert view["overflow_record"] == "ABSENT"
    # No overflow record: the number of dropped alerts is unknown, never zero.
    assert view["dropped_count_lower_bound"] is None
    assert view["first_dropped_utc"] is None and view["last_dropped_utc"] is None


def test_an_empty_ledger_is_observed_with_zero_counts(folder):
    write_ledger(folder, [])
    view = observe(folder)
    assert view["observation_status"] == "OBSERVED"
    assert (view["used_slots"], view["queue_depth"], view["uncertain_slots"]) == (0, 0, 0)
    assert view["latched_overflow"] is False


@pytest.mark.parametrize(("count", "latched"), [(254, False), (255, False), (256, True), (257, True)])
def test_a_full_ledger_is_latched_even_without_an_overflow_record(folder, count, latched):
    write_ledger(folder, ["published"] * count)
    view = observe(folder)
    assert view["observation_status"] == ("UNKNOWN" if count > 256 else "OBSERVED")
    assert view["used_slots"] == count and view["queue_depth"] == 0
    assert view["latched_overflow"] is latched
    assert view["overflow_record"] == "ABSENT" and view["dropped_count_lower_bound"] is None


def test_published_entries_spend_slots_but_are_not_pending(folder):
    write_ledger(folder, ["published"] * 200 + ["queued"] * 3)
    view = observe(folder)
    assert view["used_slots"] == 203 and view["queue_depth"] == 3 and view["uncertain_slots"] == 0


def test_a_byte_order_mark_is_accepted(folder):
    body = {"schema": LEDGER_SCHEMA, "agent": AGENT, "thread_id": THREAD, "entries": [entry(0, "queued")]}
    write_raw_ledger(folder, b"\xef\xbb\xbf" + json.dumps(body).encode("utf-8"))
    view = observe(folder)
    assert view["observation_status"] == "OBSERVED" and view["used_slots"] == 1 and view["queue_depth"] == 1


def test_a_ledger_exactly_at_the_size_limit_is_read_and_one_byte_more_is_not(folder):
    body = json.dumps({"schema": LEDGER_SCHEMA, "agent": AGENT, "thread_id": THREAD,
                       "entries": [entry(0, "published")]}).encode("utf-8")
    write_raw_ledger(folder, body + b" " * (262144 - len(body)))
    assert observe(folder)["used_slots"] == 1
    write_raw_ledger(folder, body + b" " * (262145 - len(body)))
    assert_unknown(observe(folder), "ledger_oversized")


# ---------------------------------------------------------------- the overflow record

def test_a_valid_overflow_record_latches_a_ledger_that_is_not_full(folder):
    write_ledger(folder, ["published", "queued"])
    write_overflow(folder)
    view = observe(folder)
    assert view["observation_status"] == "OBSERVED" and view["reason"] == "observed"
    assert view["latched_overflow"] is True and view["overflow_record"] == "OBSERVED"
    assert view["dropped_count_lower_bound"] == 3
    assert view["first_dropped_utc"] == "2026-12-30T15:00:00.0000000Z"
    assert view["last_dropped_utc"] == "2026-12-30T16:30:00.1234567Z"
    assert view["used_slots"] == 2 and view["queue_depth"] == 1


@pytest.mark.parametrize("dropped", [1, 2147483647])
def test_overflow_count_bounds_are_inclusive(folder, dropped):
    write_ledger(folder, ["published"])
    write_overflow(folder, dropped_count=dropped)
    view = observe(folder)
    assert view["overflow_record"] == "OBSERVED" and view["dropped_count_lower_bound"] == dropped


def test_a_drop_inside_the_clock_tolerance_is_accepted(folder):
    write_ledger(folder, ["published"])
    write_overflow(folder, last_dropped_utc="2026-12-30T17:04:59.0000000Z")
    assert observe(folder)["overflow_record"] == "OBSERVED"


def test_an_overflow_record_exactly_at_its_size_limit_is_read(folder):
    write_ledger(folder, ["published"])
    body = json.dumps(overflow_body(), separators=(",", ":")).encode("utf-8")
    write_overflow(folder, raw=body + b" " * (1024 - len(body)))
    assert observe(folder)["overflow_record"] == "OBSERVED"


INVALID_OVERFLOW = {
    "latched_false": {"latched_overflow": False},
    "latched_number": {"latched_overflow": 1},
    "latched_text": {"latched_overflow": "true"},
    "dropped_zero": {"dropped_count": 0},
    "dropped_negative": {"dropped_count": -1},
    "dropped_boolean": {"dropped_count": True},
    "dropped_too_large": {"dropped_count": 2147483648},
    "dropped_float": {"dropped_count": 3.0},
    "dropped_text": {"dropped_count": "3"},
    "dropped_null": {"dropped_count": None},
    "extra_key": {"extra": 1},
    "missing_last": {"last_dropped_utc": REMOVE},
    "missing_flag": {"latched_overflow": REMOVE},
    "foreign_agent": {"agent": "codex-tools-1"},
    "foreign_thread": {"thread_id": OTHER_THREAD},
    "wrong_schema": {"schema": "wd.continuity-alert-overflow.v2"},
    "six_fraction_digits": {"first_dropped_utc": "2026-12-30T15:00:00.000000Z"},
    "offset_instead_of_z": {"first_dropped_utc": "2026-12-30T15:00:00.0000000+00:00"},
    "impossible_date": {"first_dropped_utc": "2026-02-30T15:00:00.0000000Z"},
    "time_is_a_number": {"last_dropped_utc": 20261230},
    "first_after_last": {"first_dropped_utc": "2026-12-30T16:30:00.1234568Z"},
    "drop_in_the_future": {"last_dropped_utc": "2026-12-30T17:05:01.0000000Z"},
}
RAW_INVALID_OVERFLOW = {
    "not_json": b"{broken",
    "empty": b"",
    "a_list": b"[]",
    "invalid_utf8": b"\xff\xfe{}",
    "duplicate_key": (b'{"schema":"other","schema":"wd.continuity-alert-overflow.v1","agent":"codex-lead-1",'
                      b'"thread_id":"aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb","latched_overflow":true,'
                      b'"dropped_count":3,"first_dropped_utc":"2026-12-30T15:00:00.0000000Z",'
                      b'"last_dropped_utc":"2026-12-30T16:30:00.1234567Z"}'),
    "one_byte_too_large": json.dumps(overflow_body(), separators=(",", ":")).encode("utf-8") + b" " * 1024,
}


def assert_overflow_unknown(folder, count):
    view = observe(folder)
    # The ledger itself was read, so its counts stay; the latch does not.
    assert view["observation_status"] == "UNKNOWN" and view["reason"] == "overflow_record_unknown"
    assert view["overflow_record"] == "UNKNOWN"
    assert view["used_slots"] == count and view["queue_depth"] == 0
    assert view["dropped_count_lower_bound"] is None
    assert view["first_dropped_utc"] is None and view["last_dropped_utc"] is None
    return view


@pytest.mark.parametrize("fault", sorted(INVALID_OVERFLOW))
def test_an_invalid_overflow_record_is_unknown_never_unlatched(folder, fault):
    write_ledger(folder, ["published"] * 4)
    write_overflow(folder, **INVALID_OVERFLOW[fault])
    assert assert_overflow_unknown(folder, 4)["latched_overflow"] is None


@pytest.mark.parametrize("fault", sorted(RAW_INVALID_OVERFLOW))
def test_an_unparseable_overflow_record_is_unknown_never_unlatched(folder, fault):
    write_ledger(folder, ["published"] * 4)
    write_overflow(folder, raw=RAW_INVALID_OVERFLOW[fault])
    assert assert_overflow_unknown(folder, 4)["latched_overflow"] is None


def test_a_full_ledger_stays_latched_when_its_overflow_record_is_invalid(folder):
    write_ledger(folder, ["published"] * 256)
    write_overflow(folder, raw=b"{broken")
    assert assert_overflow_unknown(folder, 256)["latched_overflow"] is True


def test_an_overflow_record_that_is_a_folder_is_unknown(folder):
    write_ledger(folder, ["published"])
    (folder / overflow_name()).mkdir()
    assert assert_overflow_unknown(folder, 1)["latched_overflow"] is None


# ---------------------------------------------------------------- missing, malformed, foreign

def test_a_missing_ledger_is_unknown_not_healthy(folder):
    assert_unknown(observe(folder), "ledger_missing")


def test_a_missing_folder_is_unknown_not_healthy(tmp_path):
    audit = tmp_path / "lane" / ".codex-audit"
    audit.mkdir(parents=True)
    assert_unknown(observe(audit / "wd-turn-loop"), "ledger_missing")
    assert_unknown(observe(tmp_path / "absent" / ".codex-audit" / "wd-turn-loop"), "ledger_missing")
    assert not (audit / "wd-turn-loop").exists()


def test_an_overflow_record_without_a_ledger_is_still_unknown(folder):
    write_overflow(folder)
    assert_unknown(observe(folder), "ledger_missing")


RAW_INVALID_LEDGER = {
    "not_json": b"{broken",
    "empty": b"",
    "a_list": b"[]",
    "a_number": b"7",
    "invalid_utf8": b"\xff\xfe{}",
    "deeply_nested": b"[" * 200000,
    "duplicate_key": (b'{"schema":"wd.continuity-alert-ledger.v1","agent":"codex-lead-1",'
                      b'"thread_id":"aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb","entries":[],"entries":[]}'),
}
INVALID_LEDGER = {
    "wrong_schema": {"schema": "wd.continuity-alert-ledger.v2"},
    "missing_schema": {"schema": REMOVE},
    "entries_missing": {"entries": REMOVE},
    "entries_object": {"entries": {}},
    "entries_null": {"entries": None},
    "entry_is_a_list": {"entries": [[]]},
    "entry_is_text": {"entries": ["published"]},
    "entry_without_key": {"entries": [{"status": "published"}]},
    "entry_without_status": {"entries": [{"key": entry_key(0)}]},
    "key_uppercase": {"entries": [{"key": entry_key(0).upper(), "status": "published"}]},
    "key_short": {"entries": [{"key": entry_key(0)[:63], "status": "published"}]},
    "key_number": {"entries": [{"key": 7, "status": "published"}]},
    "status_unknown": {"entries": [{"key": entry_key(0), "status": "delivered"}]},
    "status_null": {"entries": [{"key": entry_key(0), "status": None}]},
    "status_list": {"entries": [{"key": entry_key(0), "status": ["published"]}]},
    "one_bad_entry_among_good": {"entries": [entry(0, "published"), entry(1, "sent"), entry(2, "queued")]},
}


@pytest.mark.parametrize("fault", sorted(RAW_INVALID_LEDGER))
def test_an_unparseable_ledger_is_unknown(folder, fault):
    write_raw_ledger(folder, RAW_INVALID_LEDGER[fault])
    assert_unknown(observe(folder), "ledger_invalid")


@pytest.mark.parametrize("fault", sorted(INVALID_LEDGER))
def test_a_malformed_ledger_is_unknown(folder, fault):
    write_ledger(folder, ["published"], **INVALID_LEDGER[fault])
    assert_unknown(observe(folder), "ledger_invalid")


@pytest.mark.parametrize("changes", [{"agent": "codex-tools-1"}, {"agent": REMOVE}, {"agent": None},
                                     {"thread_id": OTHER_THREAD}, {"thread_id": REMOVE}])
def test_a_ledger_of_another_lane_or_thread_is_unknown(folder, changes):
    write_ledger(folder, ["published"], **changes)
    assert_unknown(observe(folder), "ledger_identity_mismatch")


def test_a_ledger_is_bound_to_the_asking_lane(folder):
    write_ledger(folder, ["published"])
    assert_unknown(observe(folder, agent="codex-tools-1"), "ledger_identity_mismatch")


# ---------------------------------------------------------------- stale: a newer sibling ledger

def test_a_newer_ledger_of_another_thread_makes_the_named_one_unknown(folder):
    write_ledger(folder, ["published"] * 256)
    write_raw_ledger(folder, b"never parsed", thread=OTHER_THREAD, mtime_ns=BASE_NS + STEP_NS)
    assert_unknown(observe(folder), "ledger_superseded")


@pytest.mark.parametrize("delta", [-STEP_NS, 0])
def test_an_older_or_equally_old_sibling_ledger_does_not_supersede(folder, delta):
    write_ledger(folder, ["published", "queued"])
    write_raw_ledger(folder, b"never parsed", thread=OTHER_THREAD, mtime_ns=BASE_NS + delta)
    view = observe(folder)
    assert view["observation_status"] == "OBSERVED" and view["used_slots"] == 2


def test_newer_files_that_are_not_alert_ledgers_do_not_supersede(folder):
    write_ledger(folder, ["published"])
    for name in (ledger_name() + "." + "0" * 32 + ".tmp", "continuity-alert-v1-" + THREAD + ".lock",
                 "continuity-v1-" + OTHER_THREAD + ".json", overflow_name(OTHER_THREAD),
                 "continuity-alert-v1-not-a-thread.json", "notes.txt"):
        path = folder / name
        path.write_bytes(b"x")
        set_mtime(path, BASE_NS + STEP_NS)
    assert observe(folder)["observation_status"] == "OBSERVED"


def test_a_folder_with_more_names_than_the_scan_limit_is_unknown(folder, monkeypatch):
    write_ledger(folder, ["published"])
    monkeypatch.setattr(session, "_ALERT_SCAN_LIMIT", 3)
    for index in range(2):
        (folder / ("note-%d.txt" % index)).write_bytes(b"x")
    assert observe(folder)["observation_status"] == "OBSERVED"
    (folder / "note-2.txt").write_bytes(b"x")
    assert_unknown(observe(folder), "alert_folder_unbounded")


# ---------------------------------------------------------------- arguments and paths

@pytest.mark.parametrize("thread", [None, "", THREAD.upper(), "{" + THREAD + "}", THREAD[:-1], THREAD + "0",
                                    THREAD + "\n", b"bytes", 7, "../" + THREAD])
def test_a_thread_that_is_not_an_exact_lowercase_uuid_is_refused(folder, thread):
    write_ledger(folder, ["published"])
    assert_unknown(observe(folder, thread_id=thread), "alert_arguments_refused")


def test_a_folder_argument_of_the_wrong_shape_is_refused(folder, tmp_path):
    write_ledger(folder, ["published"])
    wrong_leaf = folder.parent / "other-folder"
    wrong_leaf.mkdir()
    wrong_parent = tmp_path / "lane" / "audit" / "wd-turn-loop"
    wrong_parent.mkdir(parents=True)
    candidates = [None, "", 7, object(), Path(".codex-audit") / "wd-turn-loop", wrong_leaf, wrong_parent,
                  folder / ".." / "wd-turn-loop", str(folder.parent)]
    for candidate in candidates:
        assert_unknown(observe(candidate), "alert_arguments_refused")
    # The same folder given as text is accepted.
    assert observe(str(folder))["observation_status"] == "OBSERVED"


def test_a_ledger_name_that_is_a_folder_is_refused(folder):
    (folder / ledger_name()).mkdir()
    assert_unknown(observe(folder), "alert_path_refused")


def test_a_turn_loop_name_that_is_a_file_is_refused(tmp_path):
    audit = tmp_path / "lane" / ".codex-audit"
    audit.mkdir(parents=True)
    (audit / "wd-turn-loop").write_bytes(b"x")
    assert_unknown(observe(audit / "wd-turn-loop"), "alert_path_refused")


def test_a_linked_ledger_is_refused(folder, tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_bytes(json.dumps({"schema": LEDGER_SCHEMA, "agent": AGENT, "thread_id": THREAD,
                                 "entries": []}).encode("utf-8"))
    try:
        os.symlink(real, folder / ledger_name())
    except (OSError, NotImplementedError):
        pytest.skip("this account cannot create a symbolic link")
    assert_unknown(observe(folder), "alert_path_refused")


@pytest.mark.parametrize("target", ["ledger", "folder", "audit"])
def test_a_reparse_point_on_the_path_is_refused(folder, monkeypatch, target):
    ledger = write_ledger(folder, ["published"])
    marked = {"ledger": ledger, "folder": folder, "audit": folder.parent}[target]
    original = os.lstat

    def fake_reparse(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if Path(path) == marked:
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
                                   st_file_attributes=0x400)
        return info

    monkeypatch.setattr(session.os, "lstat", fake_reparse)
    assert_unknown(observe(folder), "alert_path_refused")


def test_an_unreadable_ledger_is_unknown_and_the_error_text_stays_inside(folder, monkeypatch):
    ledger = write_ledger(folder, ["published"])

    def denied(path, *args, **kwargs):
        if Path(path) == ledger:
            raise PermissionError("synthetic access denied")
        return open(path, *args, **kwargs)

    monkeypatch.setattr(session, "open", denied, raising=False)
    view = observe(folder)
    assert_unknown(view, "ledger_unreadable")
    assert "synthetic access denied" not in json.dumps(view)


def test_an_unreadable_overflow_record_is_unknown(folder, monkeypatch):
    write_ledger(folder, ["published"] * 2)
    record = write_overflow(folder)

    def denied(path, *args, **kwargs):
        if Path(path) == record:
            raise PermissionError("synthetic access denied")
        return open(path, *args, **kwargs)

    monkeypatch.setattr(session, "open", denied, raising=False)
    assert assert_overflow_unknown(folder, 2)["latched_overflow"] is None


@pytest.mark.parametrize("used", [1, 256])
def test_overflow_created_during_observation_is_not_reported_absent(folder, monkeypatch, used):
    write_ledger(folder, ["published"] * used)
    original = session._alert_overflow_record

    def create_after_read(*args, **kwargs):
        state = original(*args, **kwargs)
        assert state[0] == "ABSENT"
        write_overflow(folder)
        return state

    monkeypatch.setattr(session, "_alert_overflow_record", create_after_read)
    view = assert_overflow_unknown(folder, used)
    assert view["latched_overflow"] is (True if used == 256 else None)


def test_same_size_in_place_update_with_restored_mtime(folder, monkeypatch):
    ledger = write_ledger(folder, ["published"])
    original = session._alert_overflow_record

    def update_during_read(*args, **kwargs):
        state = original(*args, **kwargs)
        ledger.write_bytes(ledger.read_bytes().replace(b'"published"', b'"queued"   '))
        set_mtime(ledger, BASE_NS)
        return state

    with monkeypatch.context() as patch:
        patch.setattr(session, "_alert_overflow_record", update_during_read)
        assert_unknown(observe(folder), "ledger_changed")
    assert observe(folder)["queue_depth"] == 1


def test_ledger_replaced_with_same_size_and_mtime_is_unknown(folder, monkeypatch):
    ledger = write_ledger(folder, ["published"])
    replacement = folder / "replacement"
    replacement.write_bytes(ledger.read_bytes().replace(b'"published"', b'"queued"   '))
    set_mtime(replacement, BASE_NS)
    old, new = ledger.stat(), replacement.stat()
    assert (old.st_size, old.st_mtime_ns) == (new.st_size, new.st_mtime_ns)
    assert (old.st_dev, old.st_ino) != (new.st_dev, new.st_ino)
    original = session._alert_overflow_record

    def replace_before_recheck(*args, **kwargs):
        state = original(*args, **kwargs)
        replacement.replace(ledger)
        return state

    with monkeypatch.context() as patch:
        patch.setattr(session, "_alert_overflow_record", replace_before_recheck)
        assert_unknown(observe(folder), "ledger_changed")
    assert observe(folder)["queue_depth"] == 1


def test_a_ledger_rewritten_during_the_read_is_not_reported(folder, monkeypatch):
    ledger = write_ledger(folder, ["published"])
    original = session._alert_overflow_record

    def rewrite_then_read(*args, **kwargs):
        write_ledger(folder, ["published"] * 3, mtime_ns=BASE_NS + STEP_NS)
        return original(*args, **kwargs)

    monkeypatch.setattr(session, "_alert_overflow_record", rewrite_then_read)
    assert_unknown(observe(folder), "ledger_changed")
    assert ledger.exists()


# ---------------------------------------------------------------- read-only and content-free

def test_the_observation_writes_nothing(folder, tmp_path):
    write_ledger(folder, ["published", "submitting", "uncertain"])
    write_overflow(folder)
    write_raw_ledger(folder, b"older sibling", thread=OTHER_THREAD, mtime_ns=BASE_NS - STEP_NS)
    before = snapshot(tmp_path)
    assert observe(folder)["observation_status"] == "OBSERVED"
    assert_unknown(observe(folder, thread_id=OTHER_THREAD), "ledger_invalid")
    assert_unknown(observe(folder.parent / "missing"), "alert_arguments_refused")
    assert snapshot(tmp_path) == before


def test_no_key_reason_task_thread_or_path_reaches_the_observation(folder, tmp_path):
    write_ledger(folder, ["published", "submitting", "queued", "uncertain"])
    write_overflow(folder)
    text = json.dumps(observe(folder), sort_keys=True)
    for private in (THREAD, OTHER_THREAD, PRIVATE_REASON, PRIVATE_TASK, PRIVATE_DIGEST, str(tmp_path),
                    "wd-turn-loop", ".codex-audit", *(entry_key(index) for index in range(4))):
        assert private not in text
    # Each failure path is content-free too.
    write_ledger(folder, ["published"], agent="synthetic-foreign-lane")
    refused = json.dumps(observe(folder), sort_keys=True)
    assert "synthetic-foreign-lane" not in refused and THREAD not in refused and str(tmp_path) not in refused


# ---------------------------------------------------------------- the status command

@pytest.fixture
def inputs(tmp_path, monkeypatch):
    shared = tmp_path / "bridge" / "shared"
    shared.mkdir(parents=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    events = [{"agent": agent, "agent_uuid": uuid, "type": "heartbeat", "ts_utc": now,
               "session_id": "synthetic", "run_id": "synthetic", "task_id": "synthetic",
               "message": "synthetic", "payload": {}} for agent, uuid in UUIDS.items()]
    (shared / "events.jsonl").write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")
    fleet = tmp_path / "fleet.json"
    fleet.write_text(json.dumps({"lanes": [{"agent": a, "agent_uuid": u} for a, u in UUIDS.items()
                                           if a != "codex-tools-1"],
                                 "tools_supervisor": {"agent": "codex-tools-1",
                                                      "agent_uuid": UUIDS["codex-tools-1"]}}), encoding="utf-8")
    audit = tmp_path / ".codex-audit"
    audit.mkdir()
    digest = hashlib.sha256(fleet.read_bytes()).hexdigest()
    monkeypatch.setenv("WD_MIND_READ_ENABLED", "1")
    monkeypatch.setenv("AGENT_BRIDGE_RUNTIME_ROOT", str(shared.parent))
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", AGENT)
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", UUIDS[AGENT])
    return ["--latest", str(audit / "latest.json"), "--audit-root", str(audit),
            "--fleet", str(fleet), "--fleet-sha256", digest]


def run_status(capsys, args):
    assert session.main(args) == 0
    output = capsys.readouterr()
    assert not output.err
    return json.loads(output.out), output.out


def test_without_the_new_arguments_the_status_keys_are_unchanged(inputs, folder, capsys):
    # A full ledger is present, but nothing asked for it.
    write_ledger(folder, ["published"] * 256)
    body, text = run_status(capsys, inputs)
    assert set(body) == DIRECT_KEYS and "alert_passive_status" not in text


def test_with_both_arguments_the_status_carries_the_observation(inputs, folder, tmp_path, capsys):
    write_ledger(folder, ["published"] * 255 + ["queued"])
    before = snapshot(tmp_path)
    body, text = run_status(capsys, inputs + ["--alert-ledger-dir", str(folder), "--alert-thread-id", THREAD])
    assert set(body) == DIRECT_KEYS | {"alert_passive_status"}
    view = body["alert_passive_status"]
    assert set(view) == KEYS and view["lane"] == AGENT and view["as_of_utc"] == body["as_of_utc"]
    assert view["observation_status"] == "OBSERVED" and view["latched_overflow"] is True
    assert view["used_slots"] == 256 and view["queue_depth"] == 1
    assert view["dropped_count_lower_bound"] is None
    assert THREAD not in text and PRIVATE_REASON not in text and str(tmp_path) not in text
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("extra", [["--alert-thread-id", THREAD], ["--alert-ledger-dir", "FOLDER"]])
def test_one_argument_without_the_other_is_unknown_not_ignored(inputs, folder, capsys, extra):
    write_ledger(folder, ["published"])
    extra = [str(folder) if value == "FOLDER" else value for value in extra]
    body, _ = run_status(capsys, inputs + extra)
    assert set(body) == DIRECT_KEYS | {"alert_passive_status"}
    assert_unknown(body["alert_passive_status"], "alert_arguments_refused")


def test_a_bad_alert_argument_does_not_refuse_the_status_itself(inputs, tmp_path, capsys):
    body, _ = run_status(capsys, inputs + ["--alert-ledger-dir", str(tmp_path / "nowhere"),
                                          "--alert-thread-id", "not-a-thread"])
    assert body["schema"] == "wd.mind-direct-status.v1" and body["observation_status"] == "OBSERVED"
    assert_unknown(body["alert_passive_status"], "alert_arguments_refused")


def test_a_verified_publication_carries_the_observation_only_when_asked(publication, folder, monkeypatch, capsys):  # noqa: F811
    args, _, _ = publication
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", AGENT)
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", UUIDS[AGENT])
    write_ledger(folder, ["published", "uncertain"])
    plain, _ = run_status(capsys, list(args))
    asked, _ = run_status(capsys, list(args) + ["--alert-ledger-dir", str(folder), "--alert-thread-id", THREAD])
    assert "alert_passive_status" not in plain
    assert set(asked) == set(plain) | {"alert_passive_status"}
    view = asked["alert_passive_status"]
    assert view["observation_status"] == "OBSERVED" and view["latched_overflow"] is False
    assert view["used_slots"] == 2 and view["uncertain_slots"] == 1 and view["queue_depth"] == 0
    # The publication's own status observation keeps its shape.
    assert set(asked["status_observation"]) == set(plain["status_observation"])


# ---------------------------------------------------------------- a reader must not block the writer

def _replace_file(replaced, replacement):
    """ReplaceFileW with no backup, the call behind the sender's File.Replace(temp, path, null)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.ReplaceFileW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                      wintypes.LPVOID, wintypes.LPVOID]
    kernel32.ReplaceFileW.restype = wintypes.BOOL
    if not kernel32.ReplaceFileW(str(replaced), str(replacement), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def test_every_alert_read_asks_for_the_shared_opener():
    """All three reads (ledger twice, overflow record once) go through the same opener."""
    import inspect

    ledger_source = inspect.getsource(session._alert_passive_status)
    overflow_source = inspect.getsource(session._alert_overflow_record)
    assert ledger_source.count('open(ledger_path, "rb", opener=_ALERT_SHARED_OPENER)') == 2
    assert overflow_source.count('open(path, "rb", opener=_ALERT_SHARED_OPENER)') == 1
    assert (ledger_source + overflow_source).count("open(") == 3
    if os.name == "nt":
        assert session._ALERT_SHARED_OPENER is session._alert_shared_delete_opener
    else:
        assert session._ALERT_SHARED_OPENER is None


@pytest.mark.skipif(os.name != "nt", reason="delete sharing is a property of a Windows file handle")
@pytest.mark.parametrize("target", ["ledger", "overflow"])
def test_the_writer_can_replace_a_file_while_the_reader_has_it_open(folder, monkeypatch, target):
    """The sender's replace succeeds during the read, and the changed file is not reported as observed."""
    ledger = write_ledger(folder, ["published"])
    record = write_overflow(folder)
    path = ledger if target == "ledger" else record
    replacement = folder / "replacement.tmp"
    if target == "ledger":
        new_body = {"schema": LEDGER_SCHEMA, "agent": AGENT, "thread_id": THREAD,
                    "entries": [entry(index, "queued") for index in range(3)]}
    else:
        new_body = overflow_body(dropped_count=55)
    new_raw = json.dumps(new_body, separators=(",", ":")).encode("utf-8")
    old_raw = path.read_bytes()
    assert len(new_raw) != len(old_raw)
    replacement.write_bytes(new_raw)
    openers = []

    def replace_while_open(file, *args, **kwargs):
        stream = open(file, *args, **kwargs)
        if Path(file) == path and not openers:
            openers.append(kwargs.get("opener"))
            try:
                _replace_file(path, replacement)
                # The handle that was open before the replace still reads the old bytes.
                assert stream.read() == old_raw
                stream.seek(0)
            except BaseException:
                stream.close()
                raise
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(session, "open", replace_while_open, raising=False)
        view = observe(folder)
    assert openers == [session._alert_shared_delete_opener]
    assert path.read_bytes() == new_raw and not replacement.exists()
    # The file changed under the observation, so nothing about it is reported as observed.
    assert view["observation_status"] == "UNKNOWN"
    if target == "ledger":
        assert_unknown(view, "ledger_changed")
    else:
        assert view["overflow_record"] == "UNKNOWN" and view["dropped_count_lower_bound"] is None
    after = observe(folder)
    assert after["observation_status"] == "OBSERVED"
    if target == "ledger":
        assert after["used_slots"] == 3 and after["queue_depth"] == 3
    else:
        assert after["dropped_count_lower_bound"] == 55


@pytest.mark.skipif(os.name != "nt", reason="delete sharing is a property of a Windows file handle")
def test_a_default_read_handle_still_blocks_the_same_replace(folder):
    """Control: without the shared opener the identical replace is refused, so the test above can fail."""
    ledger = write_ledger(folder, ["published"])
    old_raw = ledger.read_bytes()
    replacement = folder / "replacement.tmp"
    replacement.write_bytes(old_raw + b" ")
    with open(ledger, "rb"):
        with pytest.raises(PermissionError):
            _replace_file(ledger, replacement)
    assert ledger.read_bytes() == old_raw and replacement.exists()


@pytest.mark.skipif(os.name != "nt", reason="delete sharing is a property of a Windows file handle")
def test_the_shared_opener_only_reads_existing_files(folder):
    ledger = write_ledger(folder, ["published"])
    old_raw = ledger.read_bytes()
    with open(ledger, "rb", opener=session._alert_shared_delete_opener) as stream:
        assert stream.read() == old_raw
    for mode in ("wb", "ab", "r+b", "xb"):
        with pytest.raises(PermissionError):
            open(ledger, mode, opener=session._alert_shared_delete_opener)
    assert ledger.read_bytes() == old_raw
    with pytest.raises(FileNotFoundError):
        open(folder / "missing.json", "rb", opener=session._alert_shared_delete_opener)
    assert not (folder / "missing.json").exists()
    with pytest.raises(PermissionError):
        open(folder, "rb", opener=session._alert_shared_delete_opener)
