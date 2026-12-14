# SPDX-License-Identifier: BUSL-1.1
"""Offline evidence index for a pinned, bound wake request.

The index is derived. A single writer validates and indexes an append-only
capture; readers seek only the selected evidence in the canonical capture.
The capture needs a matching generation record and must be at most 1 GiB.
The index and its queue capture provide evidence only. They authorize no
wake or reply.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, BinaryIO, Iterator, Mapping, TypeGuard

from tools.bridge_next_action import (
    _addressed_to,
    _build_request_closure_index,
    _event_recipients,
    _is_answer_like,
    _is_control_signal,
    _is_correlated_bound_message,
    _is_request_like,
    _pr_closure_key_for_event,
    _request_closed_by_index,
    _task_id,
)
from waggledance.core.bridge_log_reader import (
    DEFAULT_MAX_BYTES,
    _GenerationError,
    _file_identity,
    _open_log,
    _parse_rows,
    _read_generation,
)
from waggledance.core.bridge_request_contract import _CONFLICT, field, request_content


MAX_LOG_BYTES = 1024**3
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
# A complete row, including its line terminator, must fit a default canonical read.
MAX_ROW_BYTES = DEFAULT_MAX_BYTES
MAX_EVIDENCE_ROWS = 1024
MAX_EVIDENCE_BYTES = 8 * 1024**2
MAX_ACCEPTED_ROWS = 4096
RETAINED_BOUNDARIES = 4
SCHEMA_VERSION = 3
APPLICATION_ID = 0x57445749
SQLITE_STARTUP_TIMEOUT_SECONDS = 0.25
CONTROL_STATUSES = frozenset({
    "hold", "held", "hold_released", "unhold", "cancelled", "canceled",
    "replaced", "superseded", "withdrawn", "closed", "rco_fail",
    "changes_requested", "changes_requested_retracted",
    "changes_requested_resolved", "finding_retracted", "veto", "veto_retracted",
})

SCHEMA = (
    """CREATE TABLE boundaries (
        snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT, file_identity TEXT NOT NULL,
        generation TEXT NOT NULL, offset INTEGER NOT NULL, prefix_sha256 TEXT NOT NULL,
        accepted_known INTEGER NOT NULL
    )""",
    """CREATE TABLE events (
        offset INTEGER PRIMARY KEY, length INTEGER NOT NULL, sha256 TEXT NOT NULL,
        request_id TEXT, reply_id TEXT, replaces_id TEXT, task_id TEXT NOT NULL, pr_key TEXT,
        global_control INTEGER NOT NULL, decision_evidence INTEGER NOT NULL,
        key_conflict INTEGER NOT NULL
    )""",
    "CREATE INDEX events_request ON events(request_id, offset)",
    "CREATE INDEX events_reply ON events(reply_id, offset)",
    "CREATE INDEX events_replaces ON events(replaces_id, offset)",
    "CREATE INDEX events_task ON events(task_id, offset) WHERE decision_evidence = 1",
    "CREATE INDEX events_pr ON events(pr_key, offset) WHERE decision_evidence = 1",
    "CREATE INDEX events_global ON events(global_control, offset)",
    """CREATE TABLE conflict_keys (
        key TEXT NOT NULL, offset INTEGER NOT NULL REFERENCES events(offset),
        PRIMARY KEY (key, offset)
    ) WITHOUT ROWID""",
    """CREATE TABLE targets (
        request_id TEXT NOT NULL, revision TEXT NOT NULL, responder TEXT NOT NULL,
        offset INTEGER NOT NULL, PRIMARY KEY (request_id, revision, responder, offset)
    ) WITHOUT ROWID""",
    """CREATE TABLE accepted (
        snapshot_id INTEGER NOT NULL REFERENCES boundaries ON DELETE CASCADE,
        request_id TEXT NOT NULL, revision TEXT NOT NULL, responder TEXT NOT NULL,
        sha256 TEXT NOT NULL, PRIMARY KEY (snapshot_id, request_id, revision, responder, sha256)
    ) WITHOUT ROWID""",
)


class CoverageUnknown(ValueError):
    """The indexed evidence cannot prove what was in the requested capture."""

    def __init__(self, *args: object, unindexable_log: bool = False):
        super().__init__(*args)
        self.unindexable_log = unindexable_log


class IncompleteFinalRow(CoverageUnknown):
    """The verified frozen EOF ends in a row still missing its LF terminator."""


@dataclass(frozen=True)
class LogBoundary:
    file_identity: str
    generation: str
    offset: int
    prefix_sha256: str


@dataclass(frozen=True)
class Boundary:
    snapshot_id: int
    log: LogBoundary


@dataclass(frozen=True)
class AcceptedEntry:
    request_id: str
    revision: str | int | bool | None
    responder: str
    sha256: str


@dataclass(frozen=True)
class AcceptedCapture:
    """Complete, caller-verified offline queue entries at an exact log boundary."""

    log: LogBoundary
    entries: tuple[AcceptedEntry, ...]


@dataclass(frozen=True)
class Publication:
    boundary: Boundary
    indexed_rows: int
    canonical_bytes_read: int
    conflicting_rows: int = 0


@dataclass(frozen=True)
class Row:
    offset: int
    length: int
    sha256: str
    event: Mapping[str, Any]


@dataclass(frozen=True)
class Lookup:
    boundary: Boundary
    request: Row
    controls: tuple[Row, ...]
    reply_candidates: tuple[Row, ...]
    closed: bool
    accepted_pending: tuple[str, ...] | None
    canonical_bytes_read: int


def _revision(value: Any) -> str:
    # Keep wire types distinct, including bool and int (unlike Python equality).
    if value is not None and type(value) not in (str, int, bool):
        raise CoverageUnknown("unsupported request revision")
    key = json.dumps(value, ensure_ascii=False)
    if len(key) > 1024:
        raise CoverageUnknown("request revision exceeds bound")
    return key


def _valid_key(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and 0 < len(value) <= 512


def _key(value: Any) -> str:
    if not _valid_key(value):
        raise CoverageUnknown("missing, conflicting, or oversized request key")
    return value


def _index_key(
    event: Mapping[str, Any], name: str, conflicts: set[str],
) -> tuple[str | None, bool]:
    """Return a usable key and whether this row carries ambiguity."""
    value = field(event, name)
    if value is _CONFLICT:
        # Keep valid spellings solely for scoping the ambiguous evidence.
        candidates = (event[name], event["payload"][name])
        conflicts.update(candidate for candidate in candidates if _valid_key(candidate))
        return None, True
    if value is None:
        return None, False
    if not _valid_key(value):
        return None, True
    return value, False


def _is_control(event: Mapping[str, Any]) -> bool:
    status = str(event.get("status", "")).lower()
    decision = str(event.get("decision_status", "")).lower()
    return (
        _is_control_signal(event)
        or _valid_key(field(event, "replaces"))
        or status in CONTROL_STATUSES
        or decision in CONTROL_STATUSES
        or event.get("type") == "finding"
    )


def _parse_row(raw: bytes, offset: int) -> dict[str, Any]:
    if not raw.endswith(b"\n") or len(raw) > MAX_ROW_BYTES or raw.count(b"\n") != 1:
        raise CoverageUnknown("partial or oversized canonical row", unindexable_log=True)
    try:
        return _parse_rows(raw, starts_at_zero=offset == 0)[0]
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise CoverageUnknown(f"invalid canonical row at byte {offset}", unindexable_log=True) from exc


def _digest_prefix(stream: BinaryIO, size: int) -> Any:
    stream.seek(0)
    digest = hashlib.sha256()
    while size:
        chunk = stream.read(min(size, 1024**2))
        if not chunk:
            raise CoverageUnknown("canonical prefix truncated")
        digest.update(chunk)
        size -= len(chunk)
    return digest


@contextmanager
def _connect(path: Path, *, writer: bool) -> Iterator[sqlite3.Connection]:
    try:
        uri = path.resolve().as_uri() + ("?mode=rwc" if writer else "?mode=ro")
        # A cold WAL index gives its first connection a short exclusive recovery lock.
        with closing(sqlite3.connect(
            uri, uri=True, timeout=SQLITE_STARTUP_TIMEOUT_SECONDS, isolation_level=None,
        )) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            if not writer:
                db.execute("PRAGMA query_only=ON")
            yield db
    except (sqlite3.Error, OSError, _GenerationError) as exc:
        raise CoverageUnknown(f"offline index unavailable: {exc}") from exc


def _check_schema(db: sqlite3.Connection) -> None:
    if (
        db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
        or db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
    ):
        raise CoverageUnknown("unrecognized offline index schema")


def _begin_publication(db: sqlite3.Connection) -> None:
    app_id = db.execute("PRAGMA application_id").fetchone()[0]
    if app_id == APPLICATION_ID:
        _check_schema(db)
    elif app_id != 0 or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        raise CoverageUnknown("refusing to initialize an unrelated database")
    if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
        raise CoverageUnknown("WAL is unavailable for independent reader snapshots")
    db.execute("BEGIN IMMEDIATE")
    db.execute("PRAGMA busy_timeout=0")
    if db.execute("PRAGMA application_id").fetchone()[0] == 0:
        for statement in SCHEMA:
            db.execute(statement)
        db.execute(f"PRAGMA application_id={APPLICATION_ID}")
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    _check_schema(db)


def _index_row(db: sqlite3.Connection, offset: int, raw: bytes) -> bool:
    event = _parse_row(raw, offset)
    conflicts: set[str] = set()
    request_id, request_ambiguous = _index_key(event, "request_id", conflicts)
    reply_id, reply_ambiguous = _index_key(event, "in_reply_to_request_id", conflicts)
    replaces_id, replaces_ambiguous = _index_key(event, "replaces", conflicts)
    ambiguous = request_ambiguous or reply_ambiguous or replaces_ambiguous
    task = _task_id(event)
    pr = _pr_closure_key_for_event(event)
    control = _is_control(event)
    request_like = _is_request_like(event)
    targets: list[tuple[str, str, str, int]] = []
    if not ambiguous and request_id is not None and request_like:
        try:
            if not isinstance(event.get("to"), str):
                raise CoverageUnknown("invalid request recipient metadata")
            revision = _revision(field(event, "task_revision"))
            targets = [
                (request_id, revision, _key(lane), offset)
                for lane in set(_event_recipients(event))
            ]
        except CoverageUnknown:
            ambiguous = True

    # Keep every kind of row consumed by the canonical closure classifier, at every offset.
    decision_evidence = bool(
        ambiguous or control or request_like or _is_answer_like(event) or _is_correlated_bound_message(event)
    )
    # Extra correlation evidence below must not widen a refusal to global scope.
    global_control = int(not task and not pr and bool(control or conflicts))
    if ambiguous:
        # Identifiable correlation keys scope the refusal but cannot act as
        # request, reply or replacement evidence for this row.
        conflicts.update(key for key in (request_id, reply_id, replaces_id) if key is not None)
        request_id = reply_id = replaces_id = None

    db.execute(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (offset, len(raw), hashlib.sha256(raw).hexdigest(),
         request_id, reply_id, replaces_id, task, pr, global_control,
         int(decision_evidence), int(ambiguous)),
    )
    if conflicts:
        db.executemany("INSERT INTO conflict_keys VALUES (?, ?)",
                       ((key, offset) for key in sorted(conflicts)))
    if targets:
        db.executemany("INSERT INTO targets VALUES (?, ?, ?, ?)", targets)
    return ambiguous


def _log_boundary(row: sqlite3.Row) -> LogBoundary:
    return LogBoundary(row["file_identity"], row["generation"], row["offset"], row["prefix_sha256"])


def _require_same_log(
    path: Path, generation_path: Path, boundary: LogBoundary,
) -> None:
    with _open_log(path) as current:
        if (
            _file_identity(current) != boundary.file_identity
            or os.fstat(current.fileno()).st_size < boundary.offset
            or _read_generation(generation_path) != boundary.generation
        ):
            raise CoverageUnknown("canonical identity, generation, or extent changed")


def _publish_accepted(
    db: sqlite3.Connection, boundary: Boundary, accepted: AcceptedCapture | None,
) -> None:
    if accepted is None:
        return
    if accepted.log != boundary.log or len(accepted.entries) > MAX_ACCEPTED_ROWS:
        raise CoverageUnknown("accepted queue capture is outside this boundary or bound")
    rows = set()
    for entry in accepted.entries:
        if len(entry.sha256) != 64 or any(c not in "0123456789abcdef" for c in entry.sha256):
            raise CoverageUnknown("invalid accepted row digest")
        rows.add((boundary.snapshot_id, _key(entry.request_id), _revision(entry.revision),
                  _key(entry.responder), entry.sha256))
    db.executemany("INSERT INTO accepted VALUES (?, ?, ?, ?, ?)", rows)


def publish(
    index: Path, log: Path, generation_path: Path, *,
    accepted: AcceptedCapture | None = None,
) -> Publication:
    """Index only new complete rows, then atomically publish a verified boundary.

    The writer hashes the prior prefix without parsing it and rechecks the
    frozen prefix before commit. Appends after the frozen EOF are for the next
    publication. A rotated log or an older index schema needs a new, empty index.
    Rows with ambiguous keys are counted, and usable candidate keys are kept as evidence.
    """
    resolved = index.resolve()
    # Use the database name SQLite will open, including its derived side paths.
    sqlite_paths = (resolved, *(Path(f"{resolved}{suffix}") for suffix in SQLITE_SIDECAR_SUFFIXES))
    canonical_inputs = (log.resolve(), generation_path.resolve())
    for path in sqlite_paths:
        owned = path.resolve()
        for operand in canonical_inputs:
            if owned == operand or (
                owned.exists() and operand.exists() and owned.samefile(operand)
            ):
                raise CoverageUnknown("index or its sidecar aliases a canonical input")
    with _connect(resolved, writer=True) as db:
        _begin_publication(db)
        previous = db.execute("SELECT * FROM boundaries ORDER BY snapshot_id DESC LIMIT 1").fetchone()
        generation = _read_generation(generation_path)
        with io.BufferedReader(_open_log(log), 1024**2) as stream:
            identity = _file_identity(stream)
            end = os.fstat(stream.fileno()).st_size
            if not 0 <= end <= MAX_LOG_BYTES:
                raise CoverageUnknown("canonical capture exceeds byte bound", unindexable_log=True)
            offset = 0
            if previous is not None:
                old = _log_boundary(previous)
                if (
                    (old.file_identity, old.generation) != (identity, generation)
                    or not 0 <= old.offset <= end
                ):
                    raise CoverageUnknown("canonical log identity, generation, or size changed")
                offset = old.offset
            digest = _digest_prefix(stream, offset)
            if previous is not None and digest.hexdigest() != old.prefix_sha256:
                raise CoverageUnknown("previously verified prefix was rewritten")
            rows = 0
            conflicting_rows = 0
            incomplete_tail = False
            while offset < end:
                raw = stream.readline(min(MAX_ROW_BYTES + 1, end - offset))
                digest.update(raw)
                if (0 < len(raw) < MAX_ROW_BYTES and offset + len(raw) == end
                        and not raw.endswith(b"\n")):
                    # Only this row reached the frozen EOF with room for its LF.
                    # Recheck the frozen bytes and identity before allowing a retry.
                    incomplete_tail = True
                    break
                conflicting_rows += _index_row(db, offset, raw)
                offset += len(raw)
                rows += 1
            log_boundary = LogBoundary(identity, generation, end, digest.hexdigest())
            if _digest_prefix(stream, end).hexdigest() != log_boundary.prefix_sha256:
                raise CoverageUnknown("frozen prefix changed during publication")
        _require_same_log(log, generation_path, log_boundary)
        if incomplete_tail:
            raise IncompleteFinalRow("partial canonical row at frozen EOF")
        publication = db.execute(
            "INSERT INTO boundaries VALUES (NULL, ?, ?, ?, ?, ?)",
            (identity, generation, end, log_boundary.prefix_sha256, int(accepted is not None)),
        )
        boundary = Boundary(publication.lastrowid, log_boundary)
        _publish_accepted(db, boundary, accepted)
        db.execute("DELETE FROM boundaries WHERE snapshot_id <= ?",
                   (boundary.snapshot_id - RETAINED_BOUNDARIES,))
        db.commit()
        return Publication(boundary, rows, end * 2, conflicting_rows)


def _limited(db: sqlite3.Connection, query: str, values: tuple[Any, ...]) -> list[sqlite3.Row]:
    records = db.execute(query + " LIMIT ?", (*values, MAX_EVIDENCE_ROWS + 1)).fetchall()
    if len(records) > MAX_EVIDENCE_ROWS:
        raise CoverageUnknown("indexed evidence exceeds row bound")
    return records


def _rows_for(db: sqlite3.Connection, end: int, **terms: Any) -> list[sqlite3.Row]:
    matches = {}
    for column, value in terms.items():
        if column not in ("request_id", "reply_id", "replaces_id", "task_id", "pr_key", "global_control"):
            raise ValueError("unindexed evidence column")
        if value is not None:
            scope = " AND decision_evidence = 1" if column in ("task_id", "pr_key") else ""
            for record in _limited(
                db, f"SELECT * FROM events WHERE {column} = ?{scope} AND offset < ? ORDER BY offset",
                (value, end),
            ):
                matches[record["offset"]] = record
    return [matches[offset] for offset in sorted(matches)]


def _read_rows(
    stream: BinaryIO, records: list[sqlite3.Row], boundary: LogBoundary, cache: dict[int, Row],
) -> list[Row]:
    new = [record for record in records if record["offset"] not in cache]
    if (
        len(cache) + len(new) > MAX_EVIDENCE_ROWS
        or sum(row.length for row in cache.values())
        + sum(record["length"] for record in new) > MAX_EVIDENCE_BYTES
    ):
        raise CoverageUnknown("indexed evidence exceeds total lookup bound")
    for record in new:
        offset, length = record["offset"], record["length"]
        if not 0 <= offset < offset + length <= boundary.offset or length > MAX_ROW_BYTES:
            raise CoverageUnknown("indexed row extent is outside the pinned boundary")
        stream.seek(offset)
        raw = stream.read(length)
        if len(raw) != length or hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise CoverageUnknown("referenced canonical row changed")
        if record["key_conflict"]:
            raise CoverageUnknown(f"conflicting canonical key in scoped evidence at byte {offset}")
        cache[offset] = Row(offset, length, record["sha256"], _parse_row(raw, offset))
    return [cache[record["offset"]] for record in records]


def lookup(
    index: Path, log: Path, generation_path: Path, boundary: Boundary, *,
    request_id: str, revision: str | int | bool | None, responder: str,
) -> Lookup:
    """Return read-only evidence for exactly one request/revision/responder.

    A missing or ambiguous request, corrupt row, stale generation or bounded
    lookup overflow raises CoverageUnknown. None for accepted_pending means
    queue coverage was not supplied; an empty tuple means confirmed empty at
    this offline boundary only. The caller still needs installed safety reads.
    """
    request_id, responder, revision_key = _key(request_id), _key(responder), _revision(revision)
    log_boundary = boundary.log
    with _connect(index, writer=False) as db:
        db.execute("BEGIN")
        _check_schema(db)
        db.execute("PRAGMA busy_timeout=0")
        published = db.execute(
            "SELECT * FROM boundaries WHERE snapshot_id=?", (boundary.snapshot_id,),
        ).fetchone()
        if published is None or _log_boundary(published) != log_boundary:
            raise CoverageUnknown("pinned index boundary is unavailable")
        if db.execute(
            "SELECT 1 FROM conflict_keys WHERE key = ? AND offset < ? LIMIT 1",
            (request_id, boundary.log.offset),
        ).fetchone():
            raise CoverageUnknown("conflicting canonical key for the requested ID")
        targets = _limited(
            db, "SELECT offset FROM targets WHERE request_id=? AND revision=? "
            "AND responder=? AND offset < ? ORDER BY offset",
            (request_id, revision_key, responder, log_boundary.offset),
        )
        if not targets:
            raise CoverageUnknown("exact request, revision, or responder is absent")
        with _open_log(log) as stream:
            if _file_identity(stream) != log_boundary.file_identity:
                raise CoverageUnknown("canonical file was replaced")
            _require_same_log(log, generation_path, log_boundary)
            cache: dict[int, Row] = {}
            end = log_boundary.offset
            keys = _read_rows(stream, _rows_for(db, end, request_id=request_id), log_boundary, cache)
            requests = [row for row in keys if _is_request_like(row.event)]
            if not requests or any(
                request_content(row.event) != request_content(requests[0].event)
                or field(row.event, "request_digest") != field(requests[0].event, "request_digest")
                for row in requests
            ):
                raise CoverageUnknown("canonical request ID is ambiguous")
            request = requests[0]
            event = request.event
            if (
                request.offset not in {target["offset"] for target in targets}
                or field(event, "request_id") != request_id
                or _revision(field(event, "task_revision")) != revision_key
                or not _addressed_to(event, responder)
                or event.get("request_binding_conflict")
            ):
                raise CoverageUnknown("indexed binding does not match the canonical request")
            candidates = _rows_for(db, end, task_id=_task_id(event) or None,
                                   reply_id=request_id, replaces_id=request_id,
                                   pr_key=_pr_closure_key_for_event(event),
                                   global_control=1)
            rows = _read_rows(stream, candidates, log_boundary, cache)
            _require_same_log(log, generation_path, log_boundary)
        queue = None
        if published["accepted_known"]:
            queue = tuple(record["sha256"] for record in _limited(
                db, "SELECT sha256 FROM accepted WHERE snapshot_id=? AND request_id=? "
                "AND revision=? AND responder=? ORDER BY sha256",
                (boundary.snapshot_id, request_id, revision_key, responder),
            ))
        controls = tuple(
            row for row in rows
            if _is_control(row.event) and (
                _task_id(row.event) or _pr_closure_key_for_event(row.event)
                or not _event_recipients(row.event) or _addressed_to(row.event, responder)
            )
        )
        reply_candidates = tuple(row for row in rows if field(row.event, "in_reply_to_request_id") == request_id)
        events = [row.event for row in sorted(cache.values(), key=lambda row: row.offset)]
        closed = _request_closed_by_index(
            request=event, agent=responder, closure_index=_build_request_closure_index(events),
        )
        return Lookup(boundary, request, controls, reply_candidates, closed, queue,
                      sum(row.length for row in cache.values()))
