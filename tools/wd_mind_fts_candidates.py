"""Daemonless SQLite FTS5 candidate index.

Envelope schema wd.mind-candidate-offsets.v1. Each candidate is only
source_offset and source_length. No rank, content, agent, task, or digest.
The boundary hash is compared with the caller's own anchor and is not source
proof. A missing screened flag is refused. Missing identity or policy is
unknown. An existing path is refused. This module does not rebuild in place.

Withdrawal compacts the FTS index in the same transaction as the row
deletion. This does not erase the source log, backups or physical media.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
from pathlib import Path

SCHEMA = "wd.mind-candidate-offsets.v1"


class Refused(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _path(path: str | Path) -> Path:
    return Path(path)


def _hex64(value: object, reason: str) -> str:
    if type(value) is not str or len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        raise Refused(reason)
    return value


def _busy(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _sidecars(path: Path) -> list[Path]:
    return [Path(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm")]


def _exclusive(path: Path) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(fd)


def _unlink_created(paths: list[Path]) -> None:
    for item in paths:
        for candidate in (item, *_sidecars(item)):
            if candidate.is_file():
                candidate.unlink()


def _ro(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=0)


def _envelope(state: str, identity: str, generation: str, end: int, policy: str, candidates: list[dict]) -> dict:
    return {
        "schema": SCHEMA,
        "authority": "none",
        "source_identity": identity,
        "generation": generation,
        "indexed_end_offset": end,
        "policy_sha256": policy,
        "index_state": state,
        "candidates": candidates[:32],
    }


def _valid_span(offset: int, length: int, end: int) -> bool:
    return (type(offset) is int and type(length) is int
            and 0 <= offset < end and 0 < length <= end - offset)


def _prepare(rows: list[dict], end: int) -> list[tuple[int, int, str]]:
    prepared: list[tuple[int, int, str]] = []
    seen: set[int] = set()
    for row in rows:
        if type(row) is not dict:
            raise Refused("unknown")
        if row.get("screened") is not True:
            raise Refused("unscreened")
        offset = row.get("source_offset", row.get("offset"))
        length = row.get("source_length")
        text = row.get("text")
        if not _valid_span(offset, length, end) or offset in seen:
            raise Refused("offset")
        if type(text) is not str or not text:
            raise Refused("text")
        seen.add(offset)
        prepared.append((offset, length, text))
    return prepared


def _own_index(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        conn = _ro(path)
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            raise
        return False
    except sqlite3.Error:
        return False
    try:
        row = conn.execute("SELECT schema_name FROM meta LIMIT 1").fetchone()
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            raise
        return False
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return row is not None and row[0] == SCHEMA


def build(
    path: str | Path,
    *,
    source_identity: str,
    generation: str,
    indexed_end_offset: int,
    policy_sha256: str,
    rows: list[dict],
    boundary_sha256: str | None = None,
) -> None:
    """Create a new index. An existing file or sidecar is refused."""
    if type(source_identity) is not str or not source_identity:
        raise Refused("unknown")
    if type(generation) is not str or not generation:
        raise Refused("unknown")
    policy = _hex64(policy_sha256, "unknown")
    boundary = _hex64(boundary_sha256, "unknown")
    if type(indexed_end_offset) is not int or indexed_end_offset < 0:
        raise Refused("partial_tail")
    prepared = _prepare(rows, indexed_end_offset)
    target = _path(path)
    if target.exists() or any(item.exists() for item in _sidecars(target)):
        raise Refused("rebuild")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or any(item.exists() for item in _sidecars(target)):
        raise Refused("rebuild")
    temp = target.with_name(target.name + "." + secrets.token_hex(8) + ".partial")
    owned: list[Path] = []
    failed = True
    conn: sqlite3.Connection | None = None
    try:
        _exclusive(target)
        owned.append(target)
        _exclusive(temp)
        owned.append(temp)
        conn = sqlite3.connect(temp, timeout=0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE meta (source_identity TEXT NOT NULL, generation TEXT NOT NULL,"
            " indexed_end INTEGER NOT NULL, policy_sha256 TEXT NOT NULL,"
            " boundary_sha256 TEXT NOT NULL, schema_name TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE spans (source_offset INTEGER PRIMARY KEY, source_length INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE cand USING fts5("
            "body, content='', contentless_delete=1, tokenize='unicode61')"
        )
        conn.execute(
            "INSERT INTO meta VALUES (?, ?, ?, ?, ?, ?)",
            (source_identity, generation, indexed_end_offset, policy, boundary, SCHEMA),
        )
        for offset, length, text in prepared:
            conn.execute("INSERT INTO spans VALUES (?, ?)", (offset, length))
            conn.execute("INSERT INTO cand(rowid, body) VALUES (?, ?)", (offset, text))
        conn.execute("COMMIT")
        conn.close()
        conn = None
        os.replace(temp, target)
        owned = [item for item in owned if item != temp]
        failed = False
        for extra in _sidecars(temp):
            if extra.is_file():
                extra.unlink()
    except FileExistsError as exc:
        raise Refused("rebuild") from exc
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            raise Refused("busy") from exc
        raise
    finally:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            conn.close()
        if failed:
            _unlink_created(owned)


def query(
    path: str | Path,
    text: str,
    *,
    source_identity: str,
    generation: str,
    policy_sha256: str,
    log_end: int,
    boundary_sha256: str | None = None,
) -> dict:
    """Return an offset envelope. The reader verifies at most three of the candidates."""
    if type(text) is not str or not text or type(source_identity) is not str or type(generation) is not str:
        raise Refused("unknown")
    policy = _hex64(policy_sha256, "unknown")
    boundary = _hex64(boundary_sha256, "unknown")
    if type(log_end) is not int or log_end < 0:
        raise Refused("unknown")
    target = _path(path)
    if not target.is_file():
        return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
    phrase = '"' + text.replace('"', '""') + '"'
    try:
        conn = _ro(target)
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            return _envelope("BUSY", source_identity, generation, log_end, policy, [])
        return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
    except sqlite3.DatabaseError:
        return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
    try:
        row = conn.execute(
            "SELECT source_identity, generation, indexed_end, policy_sha256, boundary_sha256, schema_name"
            " FROM meta"
        ).fetchone()
        if row is None or row[5] != SCHEMA:
            return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
        identity, gen, end, stored_policy, stored_boundary, _schema = row
        if identity != source_identity or gen != generation or stored_policy != policy:
            return _envelope("REBUILD_REQUIRED", identity, gen, end, stored_policy, [])
        if stored_boundary != boundary:
            return _envelope("REBUILD_REQUIRED", identity, gen, end, stored_policy, [])
        if log_end != end:
            return _envelope("STALE_TAIL", identity, gen, end, stored_policy, [])
        found = conn.execute(
            "SELECT rowid FROM cand WHERE cand MATCH ? ORDER BY rowid LIMIT 32",
            (phrase,),
        ).fetchall()
        candidates: list[dict] = []
        for (rowid,) in found:
            span = conn.execute(
                "SELECT source_length FROM spans WHERE source_offset = ?",
                (int(rowid),),
            ).fetchone()
            if span is None or not _valid_span(rowid, span[0], log_end):
                return _envelope("REBUILD_REQUIRED", identity, gen, end, stored_policy, [])
            candidates.append({"source_offset": rowid, "source_length": span[0]})
        return _envelope("READY", identity, gen, end, stored_policy, candidates)
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            return _envelope("BUSY", source_identity, generation, log_end, policy, [])
        return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
    except sqlite3.DatabaseError:
        return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
    finally:
        conn.close()


def withdraw(path: str | Path, *, policy_sha256: str, source_offset: int, log_end: int) -> None:
    """Withdraw one row from MATCH. Does not claim token bytes were erased."""
    policy = _hex64(policy_sha256, "unknown")
    if type(source_offset) is not int or source_offset < 0:
        raise Refused("offset")
    if type(log_end) is not int or log_end < 0:
        raise Refused("unknown")
    target = _path(path)
    if not target.is_file():
        raise Refused("unknown")
    conn = sqlite3.connect(target, timeout=0, isolation_level=None)
    try:
        if conn.execute("PRAGMA secure_delete=ON").fetchone() != (1,):
            raise Refused("secure_delete")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT policy_sha256, indexed_end, schema_name FROM meta"
        ).fetchone()
        if row is None or row[0] != policy or row[1] != log_end or row[2] != SCHEMA:
            raise Refused("stale")
        found = conn.execute(
            "SELECT 1 FROM spans WHERE source_offset = ?",
            (source_offset,),
        ).fetchone()
        if found is None:
            raise Refused("offset")
        deleted = conn.execute("DELETE FROM cand WHERE rowid = ?", (source_offset,))
        if deleted.rowcount != 1:
            raise Refused("offset")
        conn.execute("DELETE FROM spans WHERE source_offset = ?", (source_offset,))
        # Contentless DELETE alone leaves the old postings in FTS segments.
        # Merge them before commit so a failed compaction rolls back both tables.
        conn.execute("INSERT INTO cand(cand) VALUES('optimize')")
        conn.execute("COMMIT")
    except Refused:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    except sqlite3.OperationalError as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if _busy(exc):
            raise Refused("busy") from exc
        raise
    finally:
        conn.close()


def purge(path: str | Path) -> None:
    """Remove an index this module wrote. Leave any other file in place."""
    target = _path(path)
    if not target.exists():
        return
    if not target.is_file():
        raise Refused("ownership")
    try:
        owned = _own_index(target)
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            raise Refused("busy") from exc
        raise
    if not owned:
        raise Refused("ownership")
    target.unlink()
    for extra in _sidecars(target):
        if extra.is_file():
            extra.unlink()
