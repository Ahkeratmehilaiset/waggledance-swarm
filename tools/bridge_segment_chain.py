# SPDX-License-Identifier: BUSL-1.1
"""Chain manifest for sealed Bridge history segments (offline primitive).

Proposed in docs/architecture/BRIDGE_ROLLING_SEGMENTS_V1.md. History becomes an
ordered list of sealed, digest-named segments plus one active file. Each
manifest entry carries a chain digest:

    chain_0 = sha256("wd-chain-v1" LF segment_0)
    chain_i = sha256(chain_(i-1) LF segment_i)

with every digest written as 64 lower-case hex characters and LF as the single
byte 0x0A. The chain digest of the newest entry names the whole sealed history.

This module is NOT wired into any reader, writer or gate. It never writes,
renames or removes a file. It gives later, separately reviewed changes one
tested place for the rule:

* build and strictly parse a manifest;
* decide whether a lane pinned to a chain digest may accept a manifest;
* read a sealed segment and return exactly the bytes that were verified;
* classify what an interrupted sealing left behind.

A classification is a snapshot. It is stable only while the caller holds the
Bridge append lock; without the lock it is advice, never proof.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Iterable, Sequence


MANIFEST_SCHEMA = "wd.bridge-segment-chain.v1"
CHAIN_DOMAIN = b"wd-chain-v1"
LF = b"\n"

# One bound for writing and reading: build and dump refuse any manifest whose
# canonical bytes exceed it, so nothing can be written that parse would refuse.
# It is reached before MAX_ENTRIES when entries are wide (about 3600 entries
# with 32-character times).
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_ENTRIES = 4096
MAX_TIME_CHARS = 64
MAX_SEGMENT_BYTES = 1024 * 1024 * 1024
_READ_CHUNK = 1024 * 1024

_HEX64 = re.compile(r"[0-9a-f]{64}")
_SEGMENT_NAME = re.compile(r"([0-9a-f]{64})\.jsonl")
_PART_NAME = re.compile(r"([0-9a-f]{64})\.jsonl\.part")
_ENTRY_KEYS = frozenset(
    {"sha256", "bytes", "rows", "first_ts_utc", "last_ts_utc", "chain"}
)
_MANIFEST_KEYS = frozenset(
    {"schema", "entries", "head", "total_bytes", "total_rows"}
)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

STATUS_CONSISTENT = "consistent"
STATUS_RECOVERABLE = "recoverable"
STATUS_REFUSE = "refuse"


class SegmentChainError(ValueError):
    """Raised when a manifest, a segment or a pin can not be accepted."""


@dataclass(frozen=True)
class ArchiveState:
    """What the archive folder holds, compared with a manifest.

    ``status`` is ``consistent`` when nothing needs repair, ``recoverable``
    when only states of an interrupted sealing were found, and ``refuse`` when
    anything else was found. ``removable`` names files that hold nothing but a
    copy of the start of the active file. ``active_reset_bytes`` is non-zero
    when the newest listed segment is still present at the start of the active
    file: the sealing was recorded but the active file was not started again,
    so a reader of segment plus active file would see those rows twice.
    """

    status: str
    reasons: tuple[str, ...]
    listed: tuple[str, ...]
    removable: tuple[str, ...]
    foreign: tuple[str, ...]
    active_reset_bytes: int


def _is_hex64(value: object) -> bool:
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_time(value: object) -> bool:
    return isinstance(value, str) and len(value) <= MAX_TIME_CHARS and value.isascii()


def chain_digest(previous: str | None, segment_sha256: str) -> str:
    """Return the chain digest of a segment that follows ``previous``."""
    if not _is_hex64(segment_sha256):
        raise SegmentChainError("segment digest must be 64 lower-case hex characters")
    if previous is None:
        head = CHAIN_DOMAIN
    elif _is_hex64(previous):
        head = previous.encode("ascii")
    else:
        raise SegmentChainError("previous chain digest must be 64 lower-case hex characters")
    return hashlib.sha256(head + LF + segment_sha256.encode("ascii")).hexdigest()


def _row_time(row: bytes) -> str | None:
    try:
        value = json.loads(row.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SegmentChainError("segment row is not valid JSON") from exc
    if not isinstance(value, dict):
        raise SegmentChainError("segment row is not a JSON object")
    stamp = value.get("ts_utc")
    if stamp is not None and not _is_time(stamp):
        raise SegmentChainError("segment row time is not short ASCII text")
    return stamp


def describe_segment(data: bytes) -> dict[str, Any]:
    """Describe sealed bytes: digest, length, row count, first and last time.

    Only the first and the last row are parsed. A segment must be non-empty
    and end at a row end.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise SegmentChainError("segment must be bytes")
    data = bytes(data)
    if not data or not data.endswith(LF):
        raise SegmentChainError("segment must be non-empty and end at a row end")
    if len(data) > MAX_SEGMENT_BYTES:
        raise SegmentChainError("segment is larger than the bound")
    first_end = data.index(LF)
    last_start = data.rfind(LF, 0, len(data) - 1) + 1
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "rows": data.count(LF),
        "first_ts_utc": _row_time(data[:first_end]),
        "last_ts_utc": _row_time(data[last_start:-1]),
    }


def build_manifest(segments: Sequence[bytes]) -> dict[str, Any]:
    """Build the manifest for sealed segments given oldest first."""
    if not segments:
        raise SegmentChainError("a manifest needs at least one segment")
    if len(segments) > MAX_ENTRIES:
        raise SegmentChainError("too many segments")
    entries: list[dict[str, Any]] = []
    previous: str | None = None
    seen: set[str] = set()
    for data in segments:
        entry = describe_segment(data)
        if entry["sha256"] in seen:
            raise SegmentChainError("the same segment is listed twice")
        seen.add(entry["sha256"])
        previous = chain_digest(previous, entry["sha256"])
        entry["chain"] = previous
        entries.append(entry)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "entries": entries,
        "head": previous,
        "total_bytes": sum(e["bytes"] for e in entries),
        "total_rows": sum(e["rows"] for e in entries),
    }
    dump_manifest(manifest)  # a manifest that can not be written is not built
    return manifest


def validate_manifest(manifest: object) -> dict[str, Any]:
    """Check shape, types and every chain link. Return the manifest."""
    if not isinstance(manifest, dict) or set(manifest) != _MANIFEST_KEYS:
        raise SegmentChainError("manifest has missing or unknown fields")
    if manifest["schema"] != MANIFEST_SCHEMA:
        raise SegmentChainError("unknown manifest schema")
    entries = manifest["entries"]
    if not isinstance(entries, list) or not entries or len(entries) > MAX_ENTRIES:
        raise SegmentChainError("manifest must list between 1 and 4096 segments")
    previous: str | None = None
    seen: set[str] = set()
    total_bytes = 0
    total_rows = 0
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
            raise SegmentChainError("manifest entry has missing or unknown fields")
        if not _is_hex64(entry["sha256"]) or not _is_hex64(entry["chain"]):
            raise SegmentChainError("manifest entry digest is malformed")
        if not _is_count(entry["bytes"]) or not _is_count(entry["rows"]):
            raise SegmentChainError("manifest entry size is malformed")
        if entry["bytes"] > MAX_SEGMENT_BYTES or entry["rows"] > entry["bytes"]:
            raise SegmentChainError("manifest entry size is out of range")
        for key in ("first_ts_utc", "last_ts_utc"):
            if entry[key] is not None and not _is_time(entry[key]):
                raise SegmentChainError("manifest entry time is malformed")
        if entry["sha256"] in seen:
            raise SegmentChainError("the same segment is listed twice")
        seen.add(entry["sha256"])
        previous = chain_digest(previous, entry["sha256"])
        if entry["chain"] != previous:
            raise SegmentChainError("chain link does not recompute")
        total_bytes += entry["bytes"]
        total_rows += entry["rows"]
    if manifest["head"] != previous:
        raise SegmentChainError("manifest head is not the newest chain digest")
    for key, total in (("total_bytes", total_bytes), ("total_rows", total_rows)):
        value = manifest[key]
        if type(value) is not int or value != total:
            raise SegmentChainError("manifest totals do not match its entries")
    return manifest


def dump_manifest(manifest: dict[str, Any]) -> bytes:
    """Return the one canonical byte form of a valid manifest."""
    validate_manifest(manifest)
    text = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    raw = text.encode("ascii") + LF
    if len(raw) > MAX_MANIFEST_BYTES:
        raise SegmentChainError("manifest is empty or larger than the bound")
    return raw


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SegmentChainError("manifest repeats a field")
        result[key] = value
    return result


def _no_constants(name: str) -> Any:
    raise SegmentChainError("manifest holds a non-finite number")


def parse_manifest(raw: bytes) -> dict[str, Any]:
    """Parse manifest bytes strictly. Only the canonical form is accepted."""
    if not isinstance(raw, (bytes, bytearray)):
        raise SegmentChainError("manifest must be bytes")
    raw = bytes(raw)
    if not raw or len(raw) > MAX_MANIFEST_BYTES:
        raise SegmentChainError("manifest is empty or larger than the bound")
    try:
        text = raw.decode("ascii")
        manifest = json.loads(
            text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants
        )
    except SegmentChainError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SegmentChainError("manifest is not valid ASCII JSON") from exc
    validate_manifest(manifest)
    if dump_manifest(manifest) != raw:
        raise SegmentChainError("manifest is not in canonical form")
    return manifest


def locate_pin(manifest: dict[str, Any], pin: object) -> int:
    """Return the index of the entry whose chain digest equals ``pin``.

    A lane pinned at launch accepts a manifest only when this succeeds: every
    link recomputes and the pin is one of the entries. Entries after the index
    were sealed after the pin was taken.
    """
    validate_manifest(manifest)
    if not _is_hex64(pin):
        raise SegmentChainError("pin must be 64 lower-case hex characters")
    for index, entry in enumerate(manifest["entries"]):
        if entry["chain"] == pin:
            return index
    raise SegmentChainError("manifest does not extend the pinned chain")


def is_extension(older: dict[str, Any], newer: dict[str, Any]) -> bool:
    """True when ``newer`` keeps every entry of ``older`` and only adds."""
    validate_manifest(older)
    validate_manifest(newer)
    count = len(older["entries"])
    return newer["entries"][:count] == older["entries"]


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _plain_file(path: Path) -> os.stat_result:
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or _is_reparse(info) or info.st_nlink != 1:
        raise SegmentChainError("not a plain single-link file: " + path.name)
    return info


def _hash_prefix(path: Path, length: int) -> tuple[str, int]:
    """Hash the first ``length`` bytes of a plain file. Return digest and count."""
    _plain_file(path)
    digest = hashlib.sha256()
    done = 0
    with open(path, "rb") as handle:
        while done < length:
            chunk = handle.read(min(_READ_CHUNK, length - done))
            if not chunk:
                break
            digest.update(chunk)
            done += len(chunk)
    return digest.hexdigest(), done


def read_verified_segment(entry: dict[str, Any], path: Path) -> bytes:
    """Read a sealed segment and return the very bytes that were verified.

    Length, digest, row count and the final row end are all checked on the
    bytes returned, so a caller never parses anything other than what matched
    the manifest entry.
    """
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise SegmentChainError("manifest entry has missing or unknown fields")
    if not _is_hex64(entry["sha256"]) or not _is_count(entry["bytes"]):
        raise SegmentChainError("manifest entry is malformed")
    if entry["bytes"] > MAX_SEGMENT_BYTES:
        raise SegmentChainError("manifest entry size is out of range")
    path = Path(path)
    if path.name.lower() != entry["sha256"] + ".jsonl":
        raise SegmentChainError("segment file name does not match its digest")
    before = _plain_file(path)
    if before.st_size != entry["bytes"]:
        raise SegmentChainError("segment length does not match the manifest")
    with open(path, "rb") as handle:
        data = handle.read(entry["bytes"] + 1)
        after = os.fstat(handle.fileno())
    if len(data) != entry["bytes"] or after.st_size != before.st_size:
        raise SegmentChainError("segment changed during read")
    if after.st_mtime_ns != before.st_mtime_ns:
        raise SegmentChainError("segment changed during read")
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise SegmentChainError("segment digest does not match the manifest")
    if not data.endswith(LF) or data.count(LF) != entry["rows"]:
        raise SegmentChainError("segment rows do not match the manifest")
    return data


def classify_archive(
    manifest: dict[str, Any] | None, archive_dir: Path, active_path: Path
) -> ArchiveState:
    """Compare the archive folder and the active file with a manifest.

    ``manifest`` is ``None`` when no chain manifest exists yet. Nothing is
    changed on disk. Three sealing steps are assumed, in this order: copy the
    active bytes to ``<digest>.jsonl.part`` and rename it to ``<digest>.jsonl``;
    replace the manifest; start the active file again. The states an
    interruption can leave are reported as ``recoverable``:

    * a ``.part`` file, or a digest-named file the manifest does not list,
      whose bytes are a copy of the start of the active file (sealing stopped
      before the manifest was replaced);
    * the newest listed segment still present at the start of the active file
      (sealing stopped before the active file was started again).

    Every other difference is ``refuse``. An active file that is absent, or
    is not a plain file, is refused whenever a manifest exists or the archive
    holds any segment or ``.part`` file: sealed history without its active
    file is never called consistent. Only a Bridge with no manifest and no
    such file may lack an active file (nothing has been written yet). Names that are neither digest-named
    segments nor their ``.part`` files are reported as foreign and do not
    change the status.
    """
    archive_dir = Path(archive_dir)
    active_path = Path(active_path)
    entries: list[dict[str, Any]] = []
    if manifest is not None:
        entries = validate_manifest(manifest)["entries"]
    wanted = {entry["sha256"]: entry for entry in entries}
    reasons: list[str] = []
    removable: list[str] = []
    foreign: list[str] = []
    present: set[str] = set()
    faulted: set[str] = set()
    refuse = False

    names: list[str] = []
    try:
        info = os.lstat(archive_dir)
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISDIR(info.st_mode) or _is_reparse(info):
            raise SegmentChainError("archive is not a plain folder")
        with os.scandir(archive_dir) as scan:
            names = sorted(item.name for item in scan)

    for name in names:
        lowered = name.lower()
        segment = _SEGMENT_NAME.fullmatch(lowered)
        part = _PART_NAME.fullmatch(lowered)
        if segment and segment[1] in wanted:
            entry = wanted[segment[1]]
            try:
                size = _plain_file(archive_dir / name).st_size
            except SegmentChainError:
                refuse = True
                faulted.add(segment[1])
                reasons.append("listed segment is not a plain file: " + name)
                continue
            if size != entry["bytes"]:
                refuse = True
                faulted.add(segment[1])
                reasons.append("listed segment has the wrong length: " + name)
                continue
            digest, _ = _hash_prefix(archive_dir / name, size + 1)
            if digest != entry["sha256"]:
                refuse = True
                faulted.add(segment[1])
                reasons.append("listed segment has the wrong digest: " + name)
                continue
            if segment[1] in present:
                refuse = True
                faulted.add(segment[1])
                reasons.append("listed segment is present twice: " + name)
                continue
            present.add(segment[1])
        elif segment or part:
            try:
                size = _plain_file(archive_dir / name).st_size
                own, _ = _hash_prefix(archive_dir / name, size + 1)
                head, read = _hash_prefix(active_path, size)
            except (SegmentChainError, FileNotFoundError):
                refuse = True
                reasons.append("unlisted file can not be compared: " + name)
                continue
            claimed = (segment or part)[1]
            is_copy = read == size and own == head
            if is_copy and (part or (size > 0 and own == claimed)):
                removable.append(name)
                reasons.append("unlisted copy of the start of the active file: " + name)
            else:
                refuse = True
                reasons.append("unlisted file that the active file does not explain: " + name)
        else:
            foreign.append(name)

    try:
        _plain_file(active_path)
        active_ok = True
    except (SegmentChainError, FileNotFoundError):
        active_ok = False
    if not active_ok and (manifest is not None or present or faulted or removable or refuse):
        refuse = True
        reasons.append("active file is absent or not a plain file")
    elif not active_ok and os.path.lexists(active_path):
        refuse = True
        reasons.append("active file is absent or not a plain file")

    for digest in wanted:
        if digest not in present and digest not in faulted:
            refuse = True
            reasons.append("listed segment is missing: " + digest + ".jsonl")

    active_reset = 0
    if entries and not refuse:
        newest = entries[-1]
        head, read = _hash_prefix(active_path, newest["bytes"])
        if read == newest["bytes"] and head == newest["sha256"]:
            active_reset = newest["bytes"]
            reasons.append("newest listed segment is still at the start of the active file")

    if refuse:
        status = STATUS_REFUSE
    elif removable or active_reset:
        status = STATUS_RECOVERABLE
    else:
        status = STATUS_CONSISTENT
    return ArchiveState(
        status=status,
        reasons=tuple(reasons),
        listed=tuple(sorted(present)),
        removable=tuple(removable),
        foreign=tuple(foreign),
        active_reset_bytes=active_reset,
    )


def _read_manifest_file(path: Path) -> dict[str, Any]:
    info = _plain_file(path)
    if info.st_size > MAX_MANIFEST_BYTES:
        raise SegmentChainError("manifest is empty or larger than the bound")
    with open(path, "rb") as handle:
        return parse_manifest(handle.read(MAX_MANIFEST_BYTES + 1))


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only check of a Bridge segment chain manifest."
    )
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--active", type=Path)
    parser.add_argument("--pin")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if (args.archive is None) != (args.active is None):
        parser.error("--archive and --active are given together")
    result: dict[str, Any] = {"ok": False}
    try:
        manifest = _read_manifest_file(args.manifest)
        result["head"] = manifest["head"]
        result["segments"] = len(manifest["entries"])
        if args.pin is not None:
            result["pin_index"] = locate_pin(manifest, args.pin)
        if args.archive is not None:
            state = classify_archive(manifest, args.archive, args.active)
            result["archive_status"] = state.status
            result["reasons"] = list(state.reasons)
            result["ok"] = state.status == STATUS_CONSISTENT
        else:
            result["ok"] = True
    except (SegmentChainError, OSError) as exc:
        result["error"] = str(exc) if isinstance(exc, SegmentChainError) else type(exc).__name__
    sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
