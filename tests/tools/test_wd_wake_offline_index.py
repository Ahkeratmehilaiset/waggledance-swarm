# SPDX-License-Identifier: BUSL-1.1
"""Synthetic evidence comparison for the unwired offline wake index."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event
from time import perf_counter_ns

import pytest

from tools import wd_wake_offline_index as index
from tools.bridge_next_action import _open_requests_for_agent
from waggledance.core.bridge_log_reader import BridgeReadStatus, read_bridge_log


LANES = ("codex-lead-1", "codex-tools-1", "fable-5",
         "claude-rco-1", "claude-rco-2", "gemini-build-1")


def _paths(tmp_path):
    log = tmp_path / "events.jsonl"
    generation = tmp_path / "generation.json"
    generation.write_text('{"generation":"fixture-g1"}', encoding="utf-8")
    return tmp_path / "index.sqlite", log, generation


def _wire(rows):
    return b"".join(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n" for row in rows)


def _padded_wire(row, size, ending):
    row["message"] = ""
    row["message"] = "x" * (size - len(_wire([row])) + 1 - len(ending))
    return _wire([row])[:-1] + ending


def _identity(lane):
    return dict(agent_uuid=f"{lane}-uuid", session_id=f"{lane}-session", run_id=f"{lane}-run")


def _request(lane, suffix="r1"):
    request_id = f"{lane}-{suffix}"
    return dict(
        agent="operator", **_identity("operator"), to=lane, type="message", status="requested",
        task_id=f"fixture/{lane}", ts_utc="2026-12-03T11:00:00Z", request_id=request_id,
        request_digest=f"digest-{request_id}", expected_responders={lane: _identity(lane)},
        payload={"task_revision": 1, "nonce": f"nonce-{request_id}"},
    )


def _reply(request, *, nonce=None):
    lane = request["to"]
    return dict(
        agent=lane, **_identity(lane), to=request["agent"], type="message", status="answered",
        task_id=request["task_id"], ts_utc="2026-12-03T11:01:00Z",
        in_reply_to_request_id=request["request_id"],
        in_reply_to_request_digest=request["request_digest"],
        in_reply_to_requester={"agent": request["agent"], **_identity("operator")},
        payload={"task_revision": request["payload"]["task_revision"],
                 "nonce": request["payload"]["nonce"] if nonce is None else nonce},
    )


def _lookup(paths, boundary, request):
    return index.lookup(*paths, boundary, request_id=request["request_id"],
                        revision=request["payload"]["task_revision"], responder=request["to"])


def _canonical(log, generation):
    result = read_bridge_log(log, generation_path=generation,
                             max_bytes=32 * 1024**2, max_rows=50_000)
    assert result.status == BridgeReadStatus.OK, result.reason
    return result.rows, result.bytes_read


def _is_closed(rows, request):
    return not any(row.get("request_id") == request["request_id"]
                   for row in _open_requests_for_agent(agent=request["to"], events=rows))


def test_v2_index_requires_rebuilding_from_log_in_a_fresh_file(tmp_path):
    paths = _paths(tmp_path)
    database, log, generation = paths
    request = _request(LANES[0])
    log.write_bytes(_wire([request]))
    boundary = index.publish(*paths).boundary
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA user_version=2")

    with pytest.raises(index.CoverageUnknown, match="unrecognized offline index schema"):
        _lookup(paths, boundary, request)
    with pytest.raises(index.CoverageUnknown, match="unrecognized offline index schema"):
        index.publish(*paths)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (2,)

    fresh_paths = (tmp_path / "rebuilt.sqlite", log, generation)
    rebuilt = index.publish(*fresh_paths)
    assert rebuilt.indexed_rows == 1
    assert _lookup(fresh_paths, rebuilt.boundary, request).request.event == request


def test_offline_snapshot_byte_bound(tmp_path, monkeypatch):
    assert index.MAX_LOG_BYTES == 1024**3
    paths = _paths(tmp_path)
    _, log, _ = paths
    log.write_bytes(_wire([_request(LANES[0])]))
    monkeypatch.setattr(index, "MAX_LOG_BYTES", log.stat().st_size)
    index.publish(*paths)
    with log.open("ab") as stream:
        stream.write(b"x")
    with pytest.raises(index.CoverageUnknown, match="canonical capture exceeds byte bound"):
        index.publish(*paths)


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("operand", ["log", "generation"])
@pytest.mark.parametrize("hardlink", [False, True], ids=["path", "hardlink"])
def test_publish_refuses_inputs_owned_by_sqlite(tmp_path, monkeypatch, suffix, operand, hardlink):
    database = tmp_path / "capture"
    sidecar = database.with_name(database.name + suffix)
    canonical = tmp_path / "events.jsonl" if operand == "log" else tmp_path / "generation.json"
    sentinel = b"original capture bytes"
    sidecar.write_bytes(sentinel)
    if hardlink:
        try:
            canonical.hardlink_to(sidecar)
        except (NotImplementedError, OSError) as exc:
            pytest.skip(f"hard links unavailable: {exc}")
    else:
        canonical = sidecar

    other = tmp_path / "other-input"
    other.write_bytes(b"other input bytes")
    log, generation = (canonical, other) if operand == "log" else (other, canonical)

    def unexpected_connection(*args, **kwargs):
        pytest.fail("opened a writable connection before rejecting the input alias")

    monkeypatch.setattr(index, "_connect", unexpected_connection)
    with pytest.raises(index.CoverageUnknown, match="aliases a canonical input"):
        index.publish(database, log, generation)

    assert canonical.read_bytes() == sidecar.read_bytes() == sentinel
    assert other.read_bytes() == b"other input bytes"
    assert not database.exists()


def test_lookup_waits_for_short_wal_startup_lock(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    request = _request(LANES[0])
    paths[1].write_bytes(_wire((request,)))
    boundary = index.publish(*paths).boundary
    ready = Event()
    check_schema = index._check_schema

    def signal_schema_read(db):
        ready.set()
        check_schema(db)

    monkeypatch.setattr(index, "_check_schema", signal_schema_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with closing(sqlite3.connect(paths[0], isolation_level=None)) as locker:
            locker.execute("PRAGMA locking_mode=EXCLUSIVE")
            locker.execute("BEGIN EXCLUSIVE")
            pending = pool.submit(_lookup, paths, boundary, request)
            assert ready.wait(5)
            with pytest.raises(FutureTimeoutError):
                pending.result(timeout=0.05)
        assert pending.result(timeout=5) == _lookup(paths, boundary, request)


def test_lookup_refuses_coverage_if_wal_startup_stays_locked(tmp_path):
    paths = _paths(tmp_path)
    request = _request(LANES[0])
    paths[1].write_bytes(_wire((request,)))
    boundary = index.publish(*paths).boundary

    with closing(sqlite3.connect(paths[0], isolation_level=None)) as locker:
        locker.execute("PRAGMA locking_mode=EXCLUSIVE")
        locker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(index.CoverageUnknown, match="offline index unavailable: database is locked"):
            _lookup(paths, boundary, request)


def test_scoped_evidence_matches_canonical_binding_and_queue(tmp_path):
    paths = _paths(tmp_path)
    db, log, generation = paths
    request = _request(LANES[1])
    task = request["task_id"]
    hold = dict(agent="operator", type="decision", status="hold", task_id=task,
                ts_utc="2026-12-03T10:59:50Z")
    objection = dict(agent="claude-rco-1", type="finding", status="changes_requested",
                     task_id=task, ts_utc="2026-12-03T11:00:10Z")
    replacement = _request(LANES[1], "r2")
    replacement.update(task_id="fixture/replacement", ts_utc="2026-12-03T11:00:20Z")
    replacement["payload"]["replaces"] = request["request_id"]
    cancel = dict(agent="operator", type="decision", status="cancelled", task_id=task,
                  in_reply_to_request_id=request["request_id"], ts_utc="2026-12-03T11:00:30Z")
    wrong_reply = _reply(request, nonce="wrong nonce")
    retry = dict(request, ts_utc="2026-12-03T11:00:01Z")
    long_notice = {"type": "message", "message": 'Finnish: kiintiö "palautuu" ' * 500}
    log.write_bytes(_wire((hold, request, retry, long_notice, objection, replacement, cancel, wrong_reply)))
    cold = index.publish(*paths)
    assert cold.indexed_rows == 8
    assert _lookup(paths, cold.boundary, request).accepted_pending is None

    entry = index.AcceptedEntry(request["request_id"], 1, request["to"], "a" * 64)
    capture = index.AcceptedCapture(cold.boundary.log, (entry, entry))
    with_queue = index.publish(*paths, accepted=capture)
    assert with_queue.indexed_rows == 0
    initial = _lookup(paths, with_queue.boundary, request)
    assert initial.request.event == request
    assert [row.event for row in initial.controls] == [hold, objection, replacement, cancel]
    assert [row.event for row in initial.reply_candidates] == [cancel, wrong_reply]
    assert initial.accepted_pending == ("a" * 64,)
    rows, _ = _canonical(log, generation)
    assert initial.closed == _is_closed(rows, request) is False
    assert _lookup(paths, with_queue.boundary, replacement).accepted_pending == ()

    reply = _reply(request)
    with log.open("ab") as stream:
        stream.write(_wire((reply,)))
    later = index.publish(*paths)
    assert later.indexed_rows == 1
    current = _lookup(paths, later.boundary, request)
    rows, _ = _canonical(log, generation)
    assert current.closed == _is_closed(rows, request) is True
    assert current.reply_candidates[-1].event == reply
    assert _lookup(paths, with_queue.boundary, request) == initial

    with sqlite3.connect(db) as connection:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT offset FROM targets WHERE request_id=? AND revision=? "
            "AND responder=? AND offset < ? ORDER BY offset LIMIT 1025",
            (request["request_id"], "1", request["to"], with_queue.boundary.log.offset),
        ).fetchall()
    assert "SEARCH targets USING PRIMARY KEY" in str(plan)


@pytest.mark.parametrize("event_type,status", [
    ("status", "blocked"),
    ("message", "review_requested"),
])
def test_historical_id_conflict_is_counted_and_scoped(tmp_path, event_type, status):
    paths = _paths(tmp_path)
    _, log, _ = paths
    requested = _request(LANES[1])
    unrelated = _request(LANES[2])
    conflict = dict(
        agent="operator", to=requested["to"], type=event_type, status=status,
        task_id=requested["task_id"], ts_utc="2026-12-03T10:59:50Z",
        request_id="old-outer-id", payload={"request_id": "old-inner-id"},
    )
    log.write_bytes(_wire((conflict, requested, unrelated)))
    publication = index.publish(*paths)
    assert publication.indexed_rows == 3
    assert publication.conflicting_rows == 1
    for candidate in ("old-outer-id", "old-inner-id"):
        with pytest.raises(index.CoverageUnknown, match="conflicting canonical key"):
            index.lookup(*paths, publication.boundary, request_id=candidate, revision=None,
                         responder=requested["to"])
    with pytest.raises(index.CoverageUnknown, match="conflicting canonical key in scoped evidence"):
        _lookup(paths, publication.boundary, requested)
    assert _lookup(paths, publication.boundary, unrelated).request.event == unrelated
    assert index.publish(*paths).conflicting_rows == 0

    with log.open("ab") as stream:
        stream.write(_wire((dict(conflict, request_id={"invalid": "shape"}, payload={}),)))
    appended = index.publish(*paths)
    assert appended.indexed_rows == appended.conflicting_rows == 1
    assert _lookup(paths, appended.boundary, unrelated).request.event == unrelated
    assert _lookup(paths, publication.boundary, unrelated).request.event == unrelated


@pytest.mark.parametrize("location", ["direct", "payload"])
@pytest.mark.parametrize("name", ["request_id", "in_reply_to_request_id", "replaces"])
@pytest.mark.parametrize("value", [[1, 2, 3], 7, {"legacy": "metadata"}, "", "x" * 513])
def test_legacy_key_shapes_are_preserved_with_scoped_ambiguity(tmp_path, location, name, value):
    paths = _paths(tmp_path)
    database, log, _ = paths
    related = _request(LANES[1])
    unrelated = _request(LANES[2])
    original = _wire((related, unrelated))
    log.write_bytes(original)
    earlier = index.publish(*paths)
    legacy = dict(
        agent="operator", type="message", status="requested", to=related["to"],
        task_id=related["task_id"], ts_utc="2026-12-03T11:00:10Z",
    )
    if location == "direct":
        legacy[name] = value
    else:
        legacy["payload"] = {name: value}
    row = _wire((legacy,))
    with log.open("ab") as stream:
        stream.write(row)

    publication = index.publish(*paths)
    assert publication.indexed_rows == publication.conflicting_rows == 1
    assert log.read_bytes() == original + row
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT decision_evidence, key_conflict FROM events WHERE offset = ?", (len(original),)
        ).fetchone() == (1, 1)
    assert _lookup(paths, earlier.boundary, related).request.event == related
    assert _lookup(paths, publication.boundary, unrelated).request.event == unrelated
    with pytest.raises(index.CoverageUnknown, match="conflicting canonical key in scoped evidence"):
        _lookup(paths, publication.boundary, related)
    assert index.publish(*paths).conflicting_rows == 0


@pytest.mark.parametrize("direct_valid", [True, False])
def test_bad_alias_preserves_the_valid_key_as_ambiguity_evidence(tmp_path, direct_valid):
    paths = _paths(tmp_path)
    _, log, _ = paths
    affected = _request(LANES[1])
    unrelated = _request(LANES[2])
    key = affected["request_id"]
    legacy = ["legacy"]
    alias = dict(
        agent="operator", type="message", status="notice", task_id="fixture/legacy",
        replaces=key if direct_valid else legacy, payload={"replaces": legacy if direct_valid else key},
    )
    log.write_bytes(_wire((affected, unrelated, alias)))
    current = index.publish(*paths)
    assert current.conflicting_rows == 1
    with pytest.raises(index.CoverageUnknown, match="conflicting canonical key for the requested ID"):
        _lookup(paths, current.boundary, affected)
    assert _lookup(paths, current.boundary, unrelated).request.event == unrelated


@pytest.mark.parametrize("event_type,status,blocked", [("message", "notice", False), ("decision", "hold", True)])
def test_unscoped_payload_shape_does_not_override_control_scope(tmp_path, event_type, status, blocked):
    paths = _paths(tmp_path)
    database, log, _ = paths
    request = _request(LANES[1])
    legacy = dict(agent="operator", type=event_type, status=status, payload={"replaces": [1, 2, 3]})
    log.write_bytes(_wire((request, legacy)))
    publication = index.publish(*paths)
    assert publication.conflicting_rows == 1
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT global_control, key_conflict FROM events ORDER BY offset DESC LIMIT 1"
        ).fetchone() == (int(blocked), 1)
    if blocked:
        with pytest.raises(index.CoverageUnknown, match="conflicting canonical key in scoped evidence"):
            _lookup(paths, publication.boundary, request)
    else:
        assert _lookup(paths, publication.boundary, request).request.event == request

@pytest.mark.parametrize("metadata", [
    {"payload": {"task_revision": ["legacy"]}},
    {"payload": {"task_revision": {"legacy": "metadata"}}},
    {"payload": {"task_revision": "x" * 1025}},
    {"task_revision": 1, "payload": {"task_revision": "1"}},
    {"to": f"{LANES[1]},{'x' * 513}"},
    {"to": [LANES[1], LANES[2]]},
], ids=["list-revision", "object-revision", "oversized-revision", "conflicting-revision",
        "oversized-recipient", "non-string-recipient"])
def test_invalid_target_metadata_keeps_the_row_without_registering_partial_targets(tmp_path, metadata):
    paths = _paths(tmp_path)
    database, log, _ = paths
    affected = _request(LANES[1])
    unrelated = _request(LANES[2])
    original = _wire((affected, unrelated))
    log.write_bytes(original)
    before = index.publish(*paths)
    legacy = dict(affected, **metadata, ts_utc="2026-12-03T11:00:10Z")
    raw = _wire((legacy,))
    with log.open("ab") as stream:
        stream.write(raw)

    after = index.publish(*paths)
    assert after.indexed_rows == after.conflicting_rows == 1
    assert log.read_bytes() == original + raw
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT request_id, reply_id, replaces_id, decision_evidence, key_conflict "
            "FROM events WHERE offset = ?", (len(original),)
        ).fetchone() == (None, None, None, 1, 1)
        assert not db.execute("SELECT 1 FROM targets WHERE offset = ?", (len(original),)).fetchall()
    with pytest.raises(index.CoverageUnknown, match="conflicting canonical key"):
        _lookup(paths, after.boundary, affected)
    assert _lookup(paths, after.boundary, unrelated).request.event == unrelated
    assert _lookup(paths, before.boundary, affected).closed is False

def test_long_task_skips_only_rows_irrelevant_to_its_decision(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _, log, generation = paths
    request = _request(LANES[1])
    task = request["task_id"]
    hold = dict(agent="operator", type="decision", status="hold", task_id=task,
                ts_utc="2026-12-03T10:59:50Z")
    notices = [
        dict(agent="operator", type="message", status="notice", task_id=task, sequence=seq)
        for seq in range(1307)
    ]
    objection = dict(agent="claude-rco-1", type="finding", status="changes_requested",
                     task_id=task, ts_utc="2026-12-03T11:00:10Z")
    wrong_reply = _reply(request, nonce="wrong nonce")
    log.write_bytes(_wire((hold, *notices, request, objection, wrong_reply)))
    initial = index.publish(*paths)
    open_lookup = _lookup(paths, initial.boundary, request)
    assert [row.event for row in open_lookup.controls] == [hold, objection]
    assert [row.event for row in open_lookup.reply_candidates] == [wrong_reply]
    rows, full_bytes = _canonical(log, generation)
    assert open_lookup.closed == _is_closed(rows, request) is False
    assert open_lookup.canonical_bytes_read < full_bytes // 10

    reply = _reply(request)
    with log.open("ab") as stream:
        stream.write(_wire((reply,)))
    appended = index.publish(*paths)
    rows, _ = _canonical(log, generation)
    closed_lookup = _lookup(paths, appended.boundary, request)
    assert closed_lookup.closed == _is_closed(rows, request) is True
    assert closed_lookup.reply_candidates[-1].event == reply
    assert _lookup(paths, initial.boundary, request) == open_lookup
    monkeypatch.setattr(index, "MAX_EVIDENCE_ROWS", 2)
    with pytest.raises(index.CoverageUnknown, match="row bound"):
        _lookup(paths, appended.boundary, request)


@pytest.mark.parametrize("change", ["partial", "replace", "rewrite", "generation"])
def test_changed_capture_fails_closed(tmp_path, change):
    paths = _paths(tmp_path)
    _, log, generation = paths
    request = _request(LANES[1])
    log.write_bytes(_wire((request,)))
    current = index.publish(*paths)
    if change == "partial":
        with log.open("ab") as stream:
            stream.write(b'{"unfinished":')
        with pytest.raises(index.IncompleteFinalRow, match="partial canonical row at frozen EOF"):
            index.publish(*paths)
        assert _lookup(paths, current.boundary, request).request.event == request
        return
    if change == "replace":
        swapped = tmp_path / "swapped"
        swapped.write_bytes(log.read_bytes())
        os.replace(swapped, log)
    elif change == "rewrite":
        old = log.read_bytes()
        new = old.replace(b'"requested"', b'"requestedX"', 1).replace(b'"message"', b'"messag"', 1)
        assert len(new) == len(old)
        log.write_bytes(new)
    else:
        generation.write_text('{"generation":"fixture-g2"}', encoding="utf-8")
    with pytest.raises(index.CoverageUnknown):
        index.publish(*paths)
    with pytest.raises(index.CoverageUnknown):
        _lookup(paths, current.boundary, request)


@pytest.mark.parametrize(("size", "ending"), [
    (2 * 1024**2 + 72, b"\n"),
    (4 * 1024**2, b"\n"),
    (4 * 1024**2, b"\r\n"),
], ids=["reported-size", "limit-lf", "limit-crlf"])
def test_complete_row_at_canonical_byte_bound(tmp_path, size, ending):
    paths = _paths(tmp_path)
    _, log, generation = paths
    request = _request(LANES[1])
    wire = _padded_wire(request, size, ending)
    assert len(wire) == size
    log.write_bytes(wire)

    canonical = read_bridge_log(log, generation_path=generation)
    assert canonical.status == BridgeReadStatus.OK, canonical.reason
    assert canonical.rows == (request,)
    initial = index.publish(*paths)
    assert initial.boundary.log.offset == size
    opened = _lookup(paths, initial.boundary, request)
    assert opened.request.length == size and opened.request.event == request
    assert opened.closed is False

    wrong_reply = _reply(request, nonce="unrelated")
    with log.open("ab") as stream:
        stream.write(_wire([wrong_reply]))
    with_wrong_reply = index.publish(*paths)
    assert _lookup(paths, with_wrong_reply.boundary, request).closed is False

    with log.open("ab") as stream:
        stream.write(_wire([_reply(request)]))
    closed = index.publish(*paths)
    assert _lookup(paths, closed.boundary, request).closed is True
    assert _lookup(paths, initial.boundary, request).closed is False


@pytest.mark.parametrize(("size", "ending", "status", "reason", "error"), [
    (4 * 1024**2 + 1, b"\n", BridgeReadStatus.BLOCKED, "record_exceeds_max_bytes", index.CoverageUnknown),
    (4 * 1024**2, b"", BridgeReadStatus.BLOCKED, "record_exceeds_max_bytes", index.CoverageUnknown),
    (4 * 1024**2 - 1, b"", BridgeReadStatus.IDLE, "partial_record", index.IncompleteFinalRow),
], ids=["over-limit", "no-room-for-lf", "room-for-lf"])
def test_canonical_byte_bound_requires_complete_row(tmp_path, size, ending, status, reason, error):
    paths = _paths(tmp_path)
    _, log, generation = paths
    request = _request(LANES[1])
    wire = _padded_wire(request, size, ending)
    assert len(wire) == size
    log.write_bytes(wire)

    canonical = read_bridge_log(log, generation_path=generation)
    assert (canonical.status, canonical.reason) == (status, reason)
    with pytest.raises(error) as failure:
        index.publish(*paths)
    assert type(failure.value) is error
    if error is index.IncompleteFinalRow:
        with log.open("ab") as stream:
            stream.write(b"\n")
        committed = index.publish(*paths)
        assert committed.boundary.log.offset == size + 1
        assert _lookup(paths, committed.boundary, request).request.event == request


def test_large_rows_still_respect_total_lookup_bound(tmp_path):
    paths = _paths(tmp_path)
    _, log, _ = paths
    request = _request(LANES[1])
    reply = _reply(request)
    size = 4 * 1024**2
    log.write_bytes(_padded_wire(request, size, b"\n") + _padded_wire(reply, size, b"\n"))
    closed = index.publish(*paths)
    assert _lookup(paths, closed.boundary, request).closed is True

    with log.open("ab") as stream:
        stream.write(_wire([_reply(request, nonce="unrelated")]))
    over_budget = index.publish(*paths)
    with pytest.raises(index.CoverageUnknown, match="total lookup bound"):
        _lookup(paths, over_budget.boundary, request)
    assert _lookup(paths, closed.boundary, request).closed is True


@pytest.mark.parametrize("tail", [b"x" * 33, b"x" * 32, b"invalid JSON\n"],
                         ids=["oversized", "cannot-fit-lf", "invalid-complete"])
def test_other_bad_rows_are_not_an_incomplete_final_row(tmp_path, monkeypatch, tail):
    paths = _paths(tmp_path)
    _, log, _ = paths
    monkeypatch.setattr(index, "MAX_ROW_BYTES", 32)
    log.write_bytes(b'{"type":"fixture"}\n' + tail)
    with pytest.raises(index.CoverageUnknown) as exc:
        index.publish(*paths)
    assert not isinstance(exc.value, index.IncompleteFinalRow)


def test_partial_row_with_changed_generation_is_not_retryable(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _, log, generation = paths
    log.write_bytes(b'{"unfinished":')
    require_same = index._require_same_log

    def change_generation(path, generation_path, boundary):
        generation.write_text('{"generation":"fixture-g2"}', encoding="utf-8")
        require_same(path, generation_path, boundary)

    monkeypatch.setattr(index, "_require_same_log", change_generation)
    with pytest.raises(index.CoverageUnknown, match="identity, generation, or extent") as exc:
        index.publish(*paths)
    assert not isinstance(exc.value, index.IncompleteFinalRow)


def test_wrong_boundary_revision_conflict_and_overflow_have_no_fallback(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _, log, _ = paths
    request = _request(LANES[1])
    log.write_bytes(_wire((request,)))
    original = index.publish(*paths)
    with pytest.raises(index.CoverageUnknown, match="exact request"):
        index.lookup(*paths, original.boundary, request_id=request["request_id"],
                     revision=True, responder=request["to"])
    with pytest.raises(index.CoverageUnknown, match="boundary"):
        _lookup(paths, replace(original.boundary, snapshot_id=987), request)
    with pytest.raises(index.CoverageUnknown, match="accepted queue capture"):
        index.publish(*paths, accepted=index.AcceptedCapture(
            replace(original.boundary.log, offset=0), (),
        ))
    with log.open("ab") as stream:
        stream.write(_wire((dict(request, message="conflicting same ID"),)))
    conflict = index.publish(*paths)
    with pytest.raises(index.CoverageUnknown, match="ambiguous"):
        _lookup(paths, conflict.boundary, request)
    monkeypatch.setattr(index, "MAX_EVIDENCE_ROWS", 1)
    with pytest.raises(index.CoverageUnknown, match="row bound"):
        _lookup(paths, conflict.boundary, request)
    assert _lookup(paths, original.boundary, request).request.event == request


def _peak_rss():
    if sys.platform != "win32":
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return rss if sys.platform == "darwin" else rss * 1024
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("faults", wintypes.DWORD),
            ("peak", ctypes.c_size_t), ("working", ctypes.c_size_t),
            ("quota_peak_paged", ctypes.c_size_t), ("quota_paged", ctypes.c_size_t),
            ("quota_peak_nonpaged", ctypes.c_size_t), ("quota_nonpaged", ctypes.c_size_t),
            ("pagefile", ctypes.c_size_t), ("peak_pagefile", ctypes.c_size_t),
        ]

    current_process = ctypes.WinDLL("kernel32").GetCurrentProcess
    current_process.restype = wintypes.HANDLE
    memory_info = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    memory_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
    counters = Counters()
    counters.size = ctypes.sizeof(counters)
    if not memory_info(current_process(), ctypes.byref(counters), counters.size):
        raise OSError("GetProcessMemoryInfo failed")
    return counters.peak


def _read_worker(paths, boundary, request, ready, release, output):
    ready.put(request["to"])
    if not release.wait(25):
        raise TimeoutError("reader release not observed")
    try:
        start = perf_counter_ns()
        result = _lookup(paths, boundary, request)
        middle = perf_counter_ns()
        warm = _lookup(paths, boundary, request)
        end = perf_counter_ns()
        assert result == warm
        output.put(dict(lane=request["to"], pid=os.getpid(), request_id=result.request.event["request_id"],
                        closed=result.closed, pending=result.accepted_pending,
                        canonical_bytes=result.canonical_bytes_read,
                        cold_ms=(middle - start) / 1e6, warm_ms=(end - middle) / 1e6,
                        cold_finished_ns=middle,
                        peak_rss_bytes=_peak_rss()))
    except Exception as exc:
        output.put({"lane": request["to"], "error": repr(exc)})


def test_six_processes_read_same_boundary_during_append(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _, log, generation = paths
    requests = [_request(lane) for lane in LANES]
    filler = ({"type": "liveness", "task_id": "unrelated", "message": "a" * 400, "seq": i}
              for i in range(20_000))
    with log.open("wb") as stream:
        stream.write(_wire(requests))
        for row in filler:
            stream.write(_wire((row,)))
    start = perf_counter_ns()
    cold = index.publish(*paths)
    build_ms = (perf_counter_ns() - start) / 1e6
    expected_queue = {
        request["to"]: (f"{i:064x}",) if i % 2 == 0 else ()
        for i, request in enumerate(requests)
    }
    queue_capture = index.AcceptedCapture(cold.boundary.log, tuple(
        index.AcceptedEntry(request["request_id"], 1, request["to"], digest)
        for request in requests for digest in expected_queue[request["to"]]
    ))
    publication = index.publish(*paths, accepted=queue_capture)
    assert publication.indexed_rows == 0
    canonical, full_bytes = _canonical(log, generation)
    started, commit = Event(), Event()
    original = index._publish_accepted

    def pause_publication(db, boundary, accepted):
        assert db.in_transaction
        started.set()
        if not commit.wait(30):
            raise TimeoutError("publication test did not release writer")
        original(db, boundary, accepted)

    monkeypatch.setattr(index, "_publish_accepted", pause_publication)
    with log.open("ab") as stream:
        stream.write(_wire(_reply(request) for request in requests))

    ctx = multiprocessing.get_context("spawn")
    ready, output, release = ctx.Queue(), ctx.Queue(), ctx.Event()
    readers = [ctx.Process(target=_read_worker, args=(paths, publication.boundary, request,
                                                    ready, release, output))
               for request in requests]
    initial_release = ""
    try:
        for reader in readers:
            reader.start()
        assert {ready.get(timeout=25) for _ in readers} == set(LANES)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(index.publish, *paths)
            try:
                assert started.wait(25), "writer did not reach uncommitted transaction"
                initial_release = datetime.now(timezone.utc).isoformat()
                release_ns = perf_counter_ns()
                release.set()
                observations = [output.get(timeout=25) for _ in readers]
            finally:
                commit.set()
            appended = pending.result(timeout=30)
    finally:
        release.set()
        commit.set()
        for reader in readers:
            if reader.pid is not None:
                reader.join(timeout=3)
                if reader.is_alive():
                    reader.terminate()
                    reader.join(timeout=3)
    assert all(reader.exitcode == 0 for reader in readers)
    assert appended.indexed_rows == 6
    found = {row["lane"]: row for row in observations}
    assert set(found) == set(LANES)
    for request in requests:
        result = found[request["to"]]
        assert "error" not in result, result
        assert result["request_id"] == request["request_id"]
        assert result["closed"] == _is_closed(canonical, request) is False
        assert result["pending"] == expected_queue[request["to"]]
        result["release_to_read_ms"] = (result.pop("cold_finished_ns") - release_ns) / 1e6
        assert result["release_to_read_ms"] >= result["cold_ms"]
        assert 0 < result["canonical_bytes"] < 4096 and result["peak_rss_bytes"] > 0
        assert _lookup(paths, appended.boundary, request).closed is True
    assert len({row["pid"] for row in observations}) == 6
    print(json.dumps(dict(released_utc=initial_release, writer_initial_ms=build_ms,
                          writer_initial_bytes=cold.canonical_bytes_read,
                          writer_append_bytes=appended.canonical_bytes_read,
                          canonical_full_read_bytes=full_bytes, indexed_full_reads=0,
                          readers=sorted(observations, key=lambda row: row["lane"]))))
