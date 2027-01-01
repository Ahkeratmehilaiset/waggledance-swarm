"""Daemonless SQLite FTS5 candidate index with exact whole-identifier tier.

Envelope schema wd.mind-candidate-offsets.v1. Each candidate is only
source_offset and source_length. No internal version, rank, content, agent,
task, or digest is emitted in the envelope.
The boundary hash is compared with the caller's own anchor and is not source
proof. A missing screened flag is refused. Missing identity or policy is
unknown. An existing path is refused. This module does not rebuild in place.
``build_screened`` and ``query_verified`` provide paired synthetic-only build
and read entries: ``build_screened`` derives rows exclusively from
``wd_mind_filtered_direct.prepare_screened_index_rows`` (no raw rows or
``screened`` flag), and ``query_verified`` derives query metadata from the
caller's independent anchor and policy and verifies candidates via
``wd_mind_filtered_direct.verify_candidates`` (verified offsets only, no
fallback, automatic rebuild, deletion, or live wiring).

Internal SQLite format is versioned separately in meta.internal_format_version
(``exact_tier_v5``) alongside the ``exact_token(token, source_row)`` postings
table. ``exact_tier_v4``, ``exact_tier_v3`` and ``exact_tier_v2`` are refused:
marker and identifier screening can change while ``policy_sha256`` stays the
same, so an older file is not a current index and is never migrated in place.
From ``exact_tier_v5`` on that no longer rests on a hand edit of the constant:
the stored marker is ``exact_tier_v5:<screening version>``. The screening
version is an explicit label (``screening_policy_version``): the
``SCREENING_FORMAT_VERSION`` that the loaded ``wd_mind_filtered_direct`` module
declares, or, while that module declares none, the ``SCREENING_FORMAT_VERSION``
of this module. It is read from the module object that screens the rows in this
process, never from a file on disk, and no file is hashed. The builder writes
the marker, the query compares it, and the fresh index file name is derived
from it, so one function keeps the three in step. A file with no screening
version, an older one or another one answers ``REBUILD_REQUIRED``. Older
unmarked 6-column indices, unknown or unsupported markers, missing or
duplicate meta rows, and missing or malformed ``exact_token`` schemas fail
closed with ``REBUILD_REQUIRED`` the same way.

Tiered proposal order (cap 32, unique offsets): both ``exact_token`` and FTS5
``cand`` store NFKC-normalized, casefolded text so compatibility forms
(``Straße`` -> ``strasse``, ``m²`` -> ``m2``, ``ﬁle`` -> ``file``) and Unicode
letters outside Latin-1 (e.g. ``Tšekki``, ``Škoda``, ``Dvořák``, ``Žižek``,
``Łódź``) align with ``wd_mind_filtered_direct``. For a single whole-identifier
query, exact whole-identifier postings from ``exact_token`` come first (oldest
first by ``source_row``), followed by unique broad FTS5 term-conjunction
matches from ``cand`` (oldest first by ``rowid``). Multi-word or
non-single-identifier queries match all alnum-containing terms in any order via
quoted FTS5 ``AND`` queries, and ``query_verified`` / ``query_fresh_verified``
pass ``query=text`` to ``wd_mind_filtered_direct.verify_candidates`` so direct
boundary-aware term matching (preserving diacritics and hyphens) and
post-eligibility 1..3 limiting run before returning hits. When more than 32
unique index matches exist, ``query`` sets optional ``proposals_truncated=True``
(and sets ``proposals_truncated=False`` at exact count 32 with no 33rd match)
so ``verify_candidates`` never reports false ``NOT_FOUND`` on an incomplete
scan. Known parity boundaries versus ``tools/wd_mind_filtered_direct.py``:
more than 3 eligible rows are ordered oldest first here whereas filtered direct
search returns the newest 3; truncated scans, punctuation-only direct tokens,
non-BMP characters, or extended combining marks outside ``U+0300..U+036F`` with
zero surviving verified hits fail closed with ``candidate_scan_incomplete``
rather than asserting ``NOT_FOUND``.

What an answer of this route establishes is stated in its ``coverage``:
``negative_basis`` is ``CANDIDATE_SET_ONLY``, so a ``NOT_FOUND`` says that no
proposed candidate verified and nothing about the source; ``candidate_scan``
is ``INCOMPLETE`` when more than 32 index matches existed or the query has a
token the index cannot hold; ``result_cap_reached`` and ``more_matches`` say
whether the 1..3 row limit may have cut the list. These are fixed tokens and
bools only. The filtered direct search states ``FULL_COVERED_PREFIX_SCAN``.

Only the building process may withdraw or purge. Use a private, quiescent
directory. Path checks cannot exclude concurrent replacement by another writer.
Withdrawal removes ``exact_token``, ``cand``, and ``spans`` (allowing zero
exact postings for legitimate broad-only rows) and compacts the FTS index in
one immediate transaction, rolling back all three tables on any error. This
does not erase the source log, backups or physical media.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import secrets
import sqlite3
import stat
import unicodedata
from pathlib import Path

SCHEMA = "wd.mind-candidate-offsets.v1"
INTERNAL_FORMAT_VERSION = "exact_tier_v5"
# Version of the screening rules that decide which rows may be indexed. Whoever
# changes what ``wd_mind_filtered_direct`` screens gives a new value here, or
# declares ``SCREENING_FORMAT_VERSION`` in that module, which then takes over.
SCREENING_FORMAT_VERSION = "screening_v1"
_SCREENING_VERSION_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")
_PROPOSAL_LIMIT = 32
_SQLITE_INT_MAX = (1 << 63) - 1
_MAX_ROW_BYTES = 65536  # Match the filtered reader's JSONL byte limit.
_REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_META_COLUMNS = (
    "source_identity",
    "generation",
    "indexed_end",
    "policy_sha256",
    "boundary_sha256",
    "schema_name",
    "internal_format_version",
)
_EXACT_TOKEN_COLUMNS = (
    ("token", "TEXT", 1, 1),
    ("source_row", "INTEGER", 1, 2),
)
_EXACT_RUN_RE = re.compile(r"(?:[^\W_]|[\u0300-\u036f]|[_.-])+")
_DIRECT_TERM_RE = re.compile(r"(?:[^\W_]|[\u0300-\u036f]|[_./:-]){2,}")
_FTS_TERM_RE = re.compile(r"(?:[^\W_]|[\u0300-\u036f]|[_./:-])+")
_UNSET = object()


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


_FileId = tuple[int, int]
# Independent build evidence. Never reconstruct this from an index's own metadata.
_owned: dict[Path, tuple[int, _FileId, int, int]] = {}


def _file_id(info: os.stat_result) -> _FileId:
    if (getattr(info, "st_nlink", None) != 1 or not info.st_ino
            or not stat.S_ISREG(info.st_mode) or _is_reparse(info)):
        raise Refused("ownership")
    return info.st_dev, info.st_ino


def _exclusive(path: Path) -> _FileId:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        return _file_id(os.fstat(fd))
    finally:
        os.close(fd)


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_FLAG)


def _lstat_or_none(path: Path, reason: str) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refused(reason) from exc


def _check_ancestors(target: Path, reason: str) -> Path:
    if ".." in target.parts:
        raise Refused(reason)
    abs_target = Path(os.path.abspath(str(target)))
    for ancestor in abs_target.parents:
        try:
            if ancestor.is_symlink():
                raise Refused(reason)
        except OSError as exc:
            raise Refused(reason) from exc
        info = _lstat_or_none(ancestor, reason)
        if info is not None and (_is_reparse(info) or not stat.S_ISDIR(info.st_mode)):
            raise Refused(reason)
    return abs_target


def _require_no_sidecars(target: Path, reason: str) -> None:
    for sidecar in _sidecars(target):
        info = _lstat_or_none(sidecar, "path")
        if info is not None:
            if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
                raise Refused("path")
            raise Refused(reason)


def _validate_existing_index_path(
    target: Path,
    *,
    missing_reason: str | None,
    nonregular_reason: str,
    reparse_reason: str = "path",
) -> Path | None:
    """Validate ancestors, leaf, and sidecars before any resolve or SQLite access."""
    abs_target = _check_ancestors(target, reparse_reason)
    try:
        if abs_target.is_symlink():
            raise Refused(reparse_reason)
    except OSError as exc:
        raise Refused(reparse_reason) from exc
    _require_no_sidecars(abs_target, "ownership")
    info = _lstat_or_none(abs_target, reparse_reason)
    if info is None:
        if missing_reason is None:
            return None
        raise Refused(missing_reason)
    if _is_reparse(info):
        raise Refused(reparse_reason)
    if not stat.S_ISREG(info.st_mode):
        raise Refused(nonregular_reason)
    _file_id(info)
    return abs_target


def _stamp(path: Path) -> tuple[int, _FileId, int, int]:
    _check_ancestors(path, "path")
    _require_no_sidecars(path, "ownership")
    info = _lstat_or_none(path, "ownership")
    if info is None:
        raise Refused("ownership")
    return os.getpid(), _file_id(info), info.st_size, info.st_mtime_ns


def _require_owner(path: Path) -> _FileId:
    stamp = _stamp(path)
    if _owned.get(path) != stamp:
        raise Refused("ownership")
    return stamp[1]


def _unlink_created(paths: dict[Path, _FileId], placeholder: Path) -> None:
    # Never infer ownership of siblings from a suffix.
    for path, identity in paths.items():
        try:
            _, current, size, _ = _stamp(path)
            if current == identity and (path != placeholder or size == 0):
                path.unlink()
        except Refused:
            # Leave ambiguous residue for independent recovery.
            continue


def _ro(path: Path) -> sqlite3.Connection:
    # Use lexical abspath (never Path.resolve()) so symlinks are never dereferenced.
    uri = Path(os.path.abspath(str(path))).as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=0)


def _envelope(
    state: str,
    identity: str,
    generation: str,
    end: int,
    policy: str,
    candidates: list[dict],
    *,
    proposals_truncated: bool | None = None,
) -> dict:
    env = {
        "schema": SCHEMA,
        "authority": "none",
        "source_identity": identity,
        "generation": generation,
        "indexed_end_offset": end,
        "policy_sha256": policy,
        "index_state": state,
        "candidates": candidates[:_PROPOSAL_LIMIT],
    }
    if proposals_truncated is not None:
        env["proposals_truncated"] = proposals_truncated
    return env


def _fts_match_expression(text: str) -> str | None:
    """Build a safe FTS5 AND-expression over NFKC-normalized casefolded terms.

    Uses the same ``>=2``-char Unicode word/combining-mark/identifier token
    class as ``wd_mind_filtered_direct._tokenize_query`` (matching the
    NFKC-normalized casefolded text stored in ``cand``), with a 1-char fallback
    only when no ``>=2``-char alnum token is present (preserving bare ``query``
    calls). Residual unindexable/non-BMP/extended-combining-mark misses fail
    closed with ``candidate_scan_incomplete`` in ``verify_candidates``.
    """
    normalized = unicodedata.normalize("NFKC", text).casefold()
    direct_terms = [
        term
        for term in _DIRECT_TERM_RE.findall(normalized)
        if any(ch.isalnum() for ch in term)
    ]
    if direct_terms:
        selected = direct_terms
    else:
        raw_terms = [
            term
            for term in _FTS_TERM_RE.findall(normalized)
            if any(ch.isalnum() for ch in term)
        ]
        if not raw_terms:
            return None
        selected = raw_terms
    deduped: list[str] = []
    seen: set[str] = set()
    for term in selected:
        if term not in seen:
            seen.add(term)
            deduped.append(term)
    return " AND ".join('"' + term.replace('"', '""') + '"' for term in deduped)


def _whole_identifiers(text: str) -> set[str]:
    """Extract NFKC-normalized, casefolded whole identifiers for exact_token postings."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return {run.strip(".-") for run in _EXACT_RUN_RE.findall(folded)} - {""}


def _exact_query_token(text: str) -> str | None:
    """Return the single exact identifier when text is one whole identifier, else None."""
    stripped = unicodedata.normalize("NFKC", text).strip()
    if not stripped or any(ch.isspace() for ch in stripped):
        return None
    identifiers = _whole_identifiers(stripped)
    if len(identifiers) != 1:
        return None
    (token,) = identifiers
    if stripped.casefold() != token:
        return None
    return token


def screening_policy_version() -> str:
    """Explicit version label of the screening rules of the loaded module.

    ``policy_sha256`` covers the policy data only; the rules that decide which
    rows may be indexed are code of ``wd_mind_filtered_direct``. Their version
    is a declared label, taken from the module object this process screens
    with: its ``SCREENING_FORMAT_VERSION`` when it declares one, else this
    module's ``SCREENING_FORMAT_VERSION``. Nothing is read from disk, so the
    label always belongs to the running code. A declared value that is not a
    plain label is refused; it never falls back to this module's value.
    """
    declared = getattr(_filtered_direct_module(), "SCREENING_FORMAT_VERSION", _UNSET)
    version = SCREENING_FORMAT_VERSION if declared is _UNSET else declared
    if type(version) is not str or _SCREENING_VERSION_RE.match(version) is None:
        raise Refused("screening_version")
    return version


def stored_format_marker() -> str:
    """The one value the builder stores, the query requires and the file name binds."""
    version = screening_policy_version()
    if type(version) is not str or _SCREENING_VERSION_RE.match(version) is None:
        raise Refused("screening_version")
    return INTERNAL_FORMAT_VERSION + ":" + version


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _inspect_index_format(
    conn: sqlite3.Connection,
) -> tuple[bool, tuple[object, ...] | None]:
    """Validate internal exact_tier_v5 schema and single meta row without migrating.

    The stored marker must equal ``stored_format_marker()`` of this process, so a
    file built under another screening version is not a current index. When the
    current version cannot be determined nothing is accepted.
    """
    try:
        expected_marker = stored_format_marker()
    except Refused:
        return False, None
    if not _has_table(conn, "meta"):
        return False, None
    meta_cols = tuple(col[1] for col in conn.execute("PRAGMA table_info(meta)").fetchall())
    if meta_cols != _META_COLUMNS:
        return False, None
    meta_rows = conn.execute(
        "SELECT source_identity, generation, indexed_end, policy_sha256,"
        " boundary_sha256, schema_name, internal_format_version FROM meta"
    ).fetchall()
    if len(meta_rows) != 1:
        return False, None
    row = meta_rows[0]
    identity, gen, end, stored_policy, stored_boundary, schema_name, fmt_version = row
    if (
        type(identity) is not str
        or type(gen) is not str
        or type(end) is not int
        or not 0 <= end <= _SQLITE_INT_MAX
        or type(stored_policy) is not str
        or type(stored_boundary) is not str
        or schema_name != SCHEMA
        or fmt_version != expected_marker
    ):
        return False, None
    if not (_has_table(conn, "spans") and _has_table(conn, "cand") and _has_table(conn, "exact_token")):
        return False, None
    exact_cols = tuple(
        (col[1], str(col[2]).upper(), col[3], col[5])
        for col in conn.execute("PRAGMA table_info(exact_token)").fetchall()
    )
    if exact_cols != _EXACT_TOKEN_COLUMNS:
        return False, None
    return True, row


def _valid_span(offset: int, length: int, end: int) -> bool:
    return (type(offset) is int and type(length) is int
            and 0 <= offset < end and 0 < length <= min(_MAX_ROW_BYTES, end - offset))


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
        rows = conn.execute("SELECT schema_name FROM meta LIMIT 2").fetchall()
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            raise
        return False
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return len(rows) == 1 and rows[0][0] == SCHEMA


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
    if type(indexed_end_offset) is not int or not 0 <= indexed_end_offset <= _SQLITE_INT_MAX:
        raise Refused("partial_tail")
    prepared = _prepare(rows, indexed_end_offset)
    # Before any path is touched: without a screening version nothing is built.
    format_marker = stored_format_marker()
    target = _check_ancestors(_path(path), "path")
    try:
        if target.is_symlink():
            raise Refused("path")
    except OSError as exc:
        raise Refused("path") from exc
    leaf_info = _lstat_or_none(target, "path")
    if leaf_info is not None:
        if _is_reparse(leaf_info):
            raise Refused("path")
        raise Refused("rebuild")
    if target.exists():
        raise Refused("rebuild")
    _require_no_sidecars(target, "rebuild")
    target.parent.mkdir(parents=True, exist_ok=True)
    target = _check_ancestors(target, "path")
    try:
        if target.is_symlink():
            raise Refused("path")
    except OSError as exc:
        raise Refused("path") from exc
    leaf_info = _lstat_or_none(target, "path")
    if leaf_info is not None:
        if _is_reparse(leaf_info):
            raise Refused("path")
        raise Refused("rebuild")
    if target.exists():
        raise Refused("rebuild")
    _require_no_sidecars(target, "rebuild")
    temp = target.with_name(target.name + "." + secrets.token_hex(8) + ".partial")
    owned: dict[Path, _FileId] = {}
    failed = True
    conn: sqlite3.Connection | None = None
    try:
        owned[target] = _exclusive(target)
        owned[temp] = _exclusive(temp)
        if _stamp(temp)[1] != owned[temp]:
            raise Refused("ownership")
        conn = sqlite3.connect(temp.as_uri() + "?mode=rw", uri=True, timeout=0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE meta (source_identity TEXT NOT NULL, generation TEXT NOT NULL,"
            " indexed_end INTEGER NOT NULL, policy_sha256 TEXT NOT NULL,"
            " boundary_sha256 TEXT NOT NULL, schema_name TEXT NOT NULL,"
            " internal_format_version TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE spans (source_offset INTEGER PRIMARY KEY, source_length INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE cand USING fts5("
            "body, content='', contentless_delete=1, tokenize='unicode61')"
        )
        conn.execute(
            "CREATE TABLE exact_token (token TEXT NOT NULL, source_row INTEGER NOT NULL,"
            " PRIMARY KEY(token, source_row)) WITHOUT ROWID"
        )
        conn.execute(
            "INSERT INTO meta VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                source_identity,
                generation,
                indexed_end_offset,
                policy,
                boundary,
                SCHEMA,
                format_marker,
            ),
        )
        for offset, length, text in prepared:
            normalized_text = unicodedata.normalize("NFKC", text).casefold()
            conn.execute("INSERT INTO spans VALUES (?, ?)", (offset, length))
            conn.execute("INSERT INTO cand(rowid, body) VALUES (?, ?)", (offset, normalized_text))
            tokens = sorted(_whole_identifiers(normalized_text))
            if tokens:
                conn.executemany(
                    "INSERT INTO exact_token(token, source_row) VALUES (?, ?)",
                    [(token, offset) for token in tokens],
                )
        conn.execute("COMMIT")
        conn.close()
        conn = None
        published = _stamp(temp)
        _, reserved, size, _ = _stamp(target)
        if published[1] != owned[temp] or reserved != owned[target] or size != 0:
            raise Refused("ownership")
        os.replace(temp, target)
        failed = False
        _owned[target] = published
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
            _unlink_created(owned, target)


def _filtered_direct_module():
    """Deterministically load sibling ``wd_mind_filtered_direct`` without fallback."""
    if __package__:
        return importlib.import_module(f"{__package__}.wd_mind_filtered_direct")
    return importlib.import_module("wd_mind_filtered_direct")


_QUIESCENT_FORBIDDEN_SUFFIXES = (".partial", "-journal", "-wal", "-shm")


def _validate_private_quiescent_directory(directory: str | Path) -> Path:
    if not isinstance(directory, (str, Path)) or (type(directory) is str and not directory.strip()):
        raise Refused("path")
    abs_dir = _check_ancestors(_path(directory), "path")
    try:
        if abs_dir.is_symlink():
            raise Refused("path")
    except OSError as exc:
        raise Refused("path") from exc
    info = _lstat_or_none(abs_dir, "path")
    if info is None or _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise Refused("path")
    try:
        with os.scandir(abs_dir) as entries:
            for entry in entries:
                if entry.name.lower().endswith(_QUIESCENT_FORBIDDEN_SUFFIXES):
                    raise Refused("rebuild")
    except Refused:
        raise
    except OSError as exc:
        raise Refused("path") from exc
    return abs_dir


def fresh_screened_index_path(
    directory: str | Path,
    *,
    anchor: object,
    policy: object,
    reference_time_utc: object,
    min_eligible_age_seconds: object = _UNSET,
) -> Path:
    """Derive the deterministic fresh-generation index path inside a quiescent directory.

    Binds the filename strictly to ``SCHEMA``, ``INTERNAL_FORMAT_VERSION``, the
    caller's independent ``SourceAnchor`` (``source_identity``, ``generation``,
    ``boundary_offset``, ``boundary_sha256``), ``policy.policy_sha256()``, the
    normalized nanosecond ``reference_time_utc``, and ``min_eligible_age_seconds``
    (>=60s). Performs no creation, deletion, or mutation.
    """
    direct = _filtered_direct_module()
    if not isinstance(anchor, direct.SourceAnchor):
        raise direct.FilteredDirectRefused("anchor_invalid")
    if not isinstance(policy, direct.FilteredDirectPolicy):
        raise direct.FilteredDirectRefused("policy_invalid")
    if type(anchor.source_identity) is not str or not anchor.source_identity:
        raise direct.FilteredDirectRefused("anchor_invalid")
    if type(anchor.generation) is not str or not anchor.generation:
        raise direct.FilteredDirectRefused("anchor_invalid")
    if type(anchor.boundary_offset) is not int or not (0 <= anchor.boundary_offset <= _SQLITE_INT_MAX):
        raise direct.FilteredDirectRefused("anchor_invalid")
    boundary_sha = _hex64(anchor.boundary_sha256, "argument")
    policy_sha = _hex64(policy.policy_sha256(), "argument")
    reference_ns, _ = direct._parse_utc_timestamp(reference_time_utc, "reference_time_invalid")
    min_age = (
        direct.MIN_ELIGIBLE_AGE_SECONDS
        if min_eligible_age_seconds is _UNSET
        else direct._validate_min_eligible_age(min_eligible_age_seconds)
    )
    eligibility_cutoff_ns = reference_ns - (min_age * direct._NS_PER_SECOND)
    try:
        format_marker = stored_format_marker()
    except Refused:
        raise direct.FilteredDirectRefused("screening_version_unavailable") from None
    binding = {
        "schema": SCHEMA,
        "internal_format_version": format_marker,
        "source_identity": anchor.source_identity,
        "generation": anchor.generation,
        "boundary_offset": anchor.boundary_offset,
        "boundary_sha256": boundary_sha,
        "policy_sha256": policy_sha,
        "eligibility_reference_ns": reference_ns,
        "min_eligible_age_seconds": min_age,
        "eligibility_cutoff_ns": eligibility_cutoff_ns,
    }
    try:
        encoded = json.dumps(
            binding, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except UnicodeEncodeError:
        raise direct.FilteredDirectRefused("anchor_invalid") from None
    abs_dir = _validate_private_quiescent_directory(directory)
    digest = hashlib.sha256(encoded).hexdigest()
    return abs_dir / f"wd-mind-fts-{digest[:32]}.sqlite3"


def build_fresh_screened(
    directory: str | Path,
    *,
    source_path: str | Path,
    anchor: object,
    policy: object,
    reference_time_utc: object,
    min_eligible_age_seconds: object = _UNSET,
    max_source_bytes: object = _UNSET,
) -> Path:
    """Build a fresh-generation screened index at a unique eligibility-bound path.

    Narrow library helper over ``build_screened``:
    - Requires a caller-provided existing private quiescent directory (no
      symlinks/reparse points, no active ``.partial``/``-journal``/``-wal``/``-shm``
      artifacts).
    - Allocates a deterministic fresh filename bound to ``anchor``, ``policy``,
      normalized ``reference_time_utc``, and ``min_eligible_age_seconds`` so an
      explicit rebuild at a later eligibility time, minimum age, policy, or
      boundary yields a new path and leaves prior indices untouched (never
      triggering per-query rebuilds).
    - Never replaces, deletes, or reuses an existing file and never silently
      retries stale or busy paths (existing target fails closed with
      ``Refused("rebuild")``).
    - Enforces ``0 < max_source_bytes <= DEFAULT_MAX_SOURCE_BYTES`` (16 MiB)
      before any filesystem I/O (refusing overrides > 16 MiB or invalid budgets
      with ``FilteredDirectRefused("source_budget_invalid")`` while keeping
      lower caller limits).
    - Preserves ``build_screened`` / ``build`` purge ownership, ``synthetic_only``,
      >=60s quarantine age, and RCO exclusions.
    - Note: ``reference_time_utc`` remains caller-supplied and prior generation
      files remain retained in ``directory`` until explicitly purged or swept
      outside this module.
    """
    direct = _filtered_direct_module()
    if max_source_bytes is not _UNSET:
        if (
            type(max_source_bytes) is not int
            or not (0 < max_source_bytes <= direct.DEFAULT_MAX_SOURCE_BYTES)
        ):
            raise direct.FilteredDirectRefused("source_budget_invalid")
    target = fresh_screened_index_path(
        directory,
        anchor=anchor,
        policy=policy,
        reference_time_utc=reference_time_utc,
        min_eligible_age_seconds=min_eligible_age_seconds,
    )
    if _lstat_or_none(target, "path") is not None:
        raise Refused("rebuild")
    build_screened(
        target,
        source_path=source_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=reference_time_utc,
        min_eligible_age_seconds=min_eligible_age_seconds,
        max_source_bytes=max_source_bytes,
    )
    return target


def query_fresh_verified(
    directory: str | Path,
    text: str,
    *,
    source_path: str | Path,
    anchor: object,
    policy: object,
    reader_lane: str,
    reader_scope: str,
    reference_time_utc: object,
    min_eligible_age_seconds: object = _UNSET,
    max_results: object = _UNSET,
    max_source_bytes: object = _UNSET,
) -> dict:
    """Select and verify the exact fresh-generation index for a frozen eligibility snapshot.

    Read-only paired selection entry for ``build_fresh_screened``:
    - Authorizes ``(reader_lane, reader_scope)`` and enforces the 16 MiB ceiling
      (``0 < max_source_bytes <= DEFAULT_MAX_SOURCE_BYTES``) before directory I/O.
    - Derives the unique expected generation path from caller-supplied
      ``anchor``, ``policy``, normalized nanosecond ``reference_time_utc``, and
      ``min_eligible_age_seconds`` (>=60s) via ``fresh_screened_index_path``.
    - Never falls back to an older-timestamped or different-policy index file in
      ``directory``: an absent generation or non-quiescent directory fails closed
      with ``FilteredDirectRefused("index_not_ready_rebuild_required")`` rather
      than returning a false absence.
    - Strictly read-only: performs no automatic builds, no per-query writes, no
      overwrites, and no deletion of prior retained generations.
    - Time semantics & lifecycle limits: ``reference_time_utc`` is an explicit
      caller-frozen UTC instant (never wall-clock time; equivalent ISO spellings
      map to the same nanosecond path). Callers needing results at a later
      eligibility snapshot must explicitly invoke ``build_fresh_screened``; prior
      generation files remain retained on disk until explicitly purged or swept
      outside this module.
    """
    direct = _filtered_direct_module()
    if max_source_bytes is not _UNSET:
        if (
            type(max_source_bytes) is not int
            or not (0 < max_source_bytes <= direct.DEFAULT_MAX_SOURCE_BYTES)
        ):
            raise direct.FilteredDirectRefused("source_budget_invalid")
    if not isinstance(policy, direct.FilteredDirectPolicy):
        raise direct.FilteredDirectRefused("policy_invalid")
    policy.authorize_reader(reader_lane, reader_scope)
    try:
        expected_path = fresh_screened_index_path(
            directory,
            anchor=anchor,
            policy=policy,
            reference_time_utc=reference_time_utc,
            min_eligible_age_seconds=min_eligible_age_seconds,
        )
    except Refused as exc:
        if exc.reason == "rebuild":
            raise direct.FilteredDirectRefused("index_not_ready_rebuild_required") from None
        raise
    return query_verified(
        expected_path,
        text,
        source_path=source_path,
        anchor=anchor,
        policy=policy,
        reader_lane=reader_lane,
        reader_scope=reader_scope,
        reference_time_utc=reference_time_utc,
        min_eligible_age_seconds=min_eligible_age_seconds,
        max_results=max_results,
        max_source_bytes=max_source_bytes,
    )


def build_screened(
    path: str | Path,
    *,
    source_path: str | Path,
    anchor: object,
    policy: object,
    reference_time_utc: object,
    min_eligible_age_seconds: object = _UNSET,
    max_source_bytes: object = _UNSET,
) -> None:
    """Create a new synthetic index strictly from ``prepare_screened_index_rows``.

    Narrow synthetic-only build entry: derives all indexed rows exclusively from
    ``wd_mind_filtered_direct.prepare_screened_index_rows`` after validating the
    caller's independent ``anchor``, ``policy``, ``reference_time_utc``, >=60s
    quarantine age, in-prefix/tail withdrawals, RCO exclusions, and secret/PII
    screening. Accepts no raw ``rows``, ``screened``, or ``synthetic_only``
    arguments. Preserves all low-level ``build`` guardrails (existing target or
    sidecar refused with ``Refused("rebuild")``).
    """
    direct = _filtered_direct_module()
    kwargs: dict[str, object] = {
        "source_path": source_path,
        "anchor": anchor,
        "policy": policy,
        "reference_time_utc": reference_time_utc,
    }
    if min_eligible_age_seconds is not _UNSET:
        kwargs["min_eligible_age_seconds"] = min_eligible_age_seconds
    if max_source_bytes is not _UNSET:
        kwargs["max_source_bytes"] = max_source_bytes
    screened_rows = direct.prepare_screened_index_rows(**kwargs)
    build(
        path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy.policy_sha256(),
        boundary_sha256=anchor.boundary_sha256,
        rows=screened_rows,
    )


def query_verified(
    path: str | Path,
    text: str,
    *,
    source_path: str | Path,
    anchor: object,
    policy: object,
    reader_lane: str,
    reader_scope: str,
    reference_time_utc: object,
    min_eligible_age_seconds: object = _UNSET,
    max_results: object = _UNSET,
    max_source_bytes: object = _UNSET,
) -> dict:
    """Paired synthetic-only verified read entry for ``build_screened``.

    Derives query metadata strictly from the caller's independent ``anchor``
    and ``policy``, runs ``query`` without raw fallback, automatic rebuild, or
    deletion, and verifies candidates through
    ``wd_mind_filtered_direct.verify_candidates(..., synthetic_only=True)``
    with ``reader_lane``, ``reader_scope``, and deterministic
    ``reference_time_utc``. Exposes verified offsets only and preserves
    existing stale/rebuild/busy/refusal behavior and proposal ranking.
    """
    direct = _filtered_direct_module()
    if not isinstance(anchor, direct.SourceAnchor):
        raise direct.FilteredDirectRefused("anchor_invalid")
    if not isinstance(policy, direct.FilteredDirectPolicy):
        raise direct.FilteredDirectRefused("policy_invalid")
    envelope = query(
        path,
        text,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy.policy_sha256(),
        log_end=anchor.boundary_offset,
        boundary_sha256=anchor.boundary_sha256,
    )
    kwargs: dict[str, object] = {
        "source_path": source_path,
        "anchor": anchor,
        "policy": policy,
        "reader_lane": reader_lane,
        "reader_scope": reader_scope,
        "candidate_envelope": envelope,
        "reference_time_utc": reference_time_utc,
        "synthetic_only": True,
        "query": text,
    }
    if min_eligible_age_seconds is not _UNSET:
        kwargs["min_eligible_age_seconds"] = min_eligible_age_seconds
    if max_results is not _UNSET:
        kwargs["max_results"] = max_results
    if max_source_bytes is not _UNSET:
        kwargs["max_source_bytes"] = max_source_bytes
    return direct.verify_candidates(**kwargs)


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
    if type(log_end) is not int or not 0 <= log_end <= _SQLITE_INT_MAX:
        raise Refused("unknown")
    try:
        target = _validate_existing_index_path(
            _path(path),
            missing_reason="unknown",
            nonregular_reason="path",
            reparse_reason="path",
        )
    except Refused:
        return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
    assert target is not None
    match_expr = _fts_match_expression(text)
    try:
        conn = _ro(target)
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            return _envelope("BUSY", source_identity, generation, log_end, policy, [])
        return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
    except sqlite3.DatabaseError:
        return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
    try:
        ok_format, row = _inspect_index_format(conn)
        if not ok_format or row is None:
            return _envelope("REBUILD_REQUIRED", source_identity, generation, 0, policy, [])
        identity, gen, end, stored_policy, stored_boundary, _schema, _fmt = row
        if identity != source_identity or gen != generation or stored_policy != policy:
            return _envelope("REBUILD_REQUIRED", identity, gen, end, stored_policy, [])
        if stored_boundary != boundary:
            return _envelope("REBUILD_REQUIRED", identity, gen, end, stored_policy, [])
        if log_end != end:
            return _envelope("STALE_TAIL", identity, gen, end, stored_policy, [])

        probe_limit = _PROPOSAL_LIMIT + 1
        exact_token = _exact_query_token(text)
        ordered_rowids: list[int] = []
        seen_rowids: set[int] = set()
        if exact_token is not None:
            exact_found = conn.execute(
                "SELECT source_row FROM exact_token WHERE token = ? ORDER BY source_row LIMIT ?",
                (exact_token, probe_limit),
            ).fetchall()
            for (raw_row,) in exact_found:
                if type(raw_row) is not int or not 0 <= raw_row < log_end:
                    return _envelope("REBUILD_REQUIRED", identity, gen, end, stored_policy, [])
                if raw_row not in seen_rowids:
                    seen_rowids.add(raw_row)
                    ordered_rowids.append(raw_row)

        if len(ordered_rowids) < probe_limit and match_expr is not None:
            broad_limit = probe_limit + len(ordered_rowids)
            broad_found = conn.execute(
                "SELECT rowid FROM cand WHERE cand MATCH ? ORDER BY rowid LIMIT ?",
                (match_expr, broad_limit),
            ).fetchall()
            for (rowid,) in broad_found:
                if type(rowid) is not int or not 0 <= rowid < log_end:
                    return _envelope("REBUILD_REQUIRED", identity, gen, end, stored_policy, [])
                if rowid not in seen_rowids:
                    seen_rowids.add(rowid)
                    ordered_rowids.append(rowid)
                    if len(ordered_rowids) >= probe_limit:
                        break

        truncated = len(ordered_rowids) > _PROPOSAL_LIMIT
        candidates: list[dict] = []
        for rowid in ordered_rowids[:_PROPOSAL_LIMIT]:
            span = conn.execute(
                "SELECT source_length FROM spans WHERE source_offset = ?",
                (rowid,),
            ).fetchone()
            if span is None or not _valid_span(rowid, span[0], log_end):
                return _envelope("REBUILD_REQUIRED", identity, gen, end, stored_policy, [])
            candidates.append({"source_offset": rowid, "source_length": span[0]})
        trunc_flag: bool | None = (
            True if truncated else (False if len(candidates) == _PROPOSAL_LIMIT else None)
        )
        return _envelope(
            "READY",
            identity,
            gen,
            end,
            stored_policy,
            candidates,
            proposals_truncated=trunc_flag,
        )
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
    if type(log_end) is not int or not 0 <= log_end <= _SQLITE_INT_MAX:
        raise Refused("unknown")
    target = _validate_existing_index_path(
        _path(path),
        missing_reason="unknown",
        nonregular_reason="unknown",
        reparse_reason="path",
    )
    assert target is not None
    identity = _require_owner(target)
    conn = sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=0, isolation_level=None)
    try:
        if conn.execute("PRAGMA secure_delete=ON").fetchone() != (1,):
            raise Refused("secure_delete")
        conn.execute("BEGIN IMMEDIATE")
        ok_format, row = _inspect_index_format(conn)
        if not ok_format or row is None:
            raise Refused("rebuild")
        _identity, _gen, indexed_end, stored_policy, _stored_boundary, _schema, _fmt = row
        if stored_policy != policy or indexed_end != log_end:
            raise Refused("stale")
        # Check the anchor first, then bound the SQLite parameter by the verified end.
        if source_offset >= log_end:
            raise Refused("offset")
        found = conn.execute(
            "SELECT 1 FROM spans WHERE source_offset = ?",
            (source_offset,),
        ).fetchone()
        if found is None:
            raise Refused("offset")
        _require_owner(target)
        # Broad-only rows legitimately have zero exact_token postings; deleting 0 rows is valid.
        conn.execute("DELETE FROM exact_token WHERE source_row = ?", (source_offset,))
        deleted = conn.execute("DELETE FROM cand WHERE rowid = ?", (source_offset,))
        if deleted.rowcount != 1:
            raise Refused("offset")
        conn.execute("DELETE FROM spans WHERE source_offset = ?", (source_offset,))
        # Contentless DELETE alone leaves the old postings in FTS segments.
        # Merge them before commit so a failed compaction rolls back all three tables.
        conn.execute("INSERT INTO cand(cand) VALUES('optimize')")
        conn.execute("COMMIT")
    except Refused:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    except sqlite3.Error as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if isinstance(exc, sqlite3.OperationalError) and _busy(exc):
            raise Refused("busy") from exc
        raise
    finally:
        conn.close()
    updated = _stamp(target)
    if updated[1] != identity:
        raise Refused("ownership")
    _owned[target] = updated


def purge(path: str | Path) -> None:
    """Remove an index this module wrote. Leave any other file in place."""
    target = _validate_existing_index_path(
        _path(path),
        missing_reason=None,
        nonregular_reason="ownership",
        reparse_reason="path",
    )
    if target is None:
        return
    try:
        _require_owner(target)
        owned = _own_index(target)
    except sqlite3.OperationalError as exc:
        if _busy(exc):
            raise Refused("busy") from exc
        raise
    if not owned:
        raise Refused("ownership")
    _require_owner(target)
    target.unlink()
    _owned.pop(target, None)
