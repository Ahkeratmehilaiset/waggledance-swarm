# SPDX-License-Identifier: BUSL-1.1
"""Fail-closed local reader primitive for Bridge rolling segment chains.

Builds on ``tools.bridge_segment_chain`` (``BRIDGE_ROLLING_SEGMENTS_V1``) and
``waggledance.core.bridge_log_reader`` without modifying any file on disk,
trusting any per-segment index, or filtering by event timestamps.

Supported layouts under a plain, non-reparse ``shared/`` directory:
1. Rolling segment chain (1..4096 sealed segments + ``events.jsonl``):
   - ``events.seal-intent.json`` is positively absent;
   - ``events.generation.json`` is positively absent;
   - ``events.chain.json`` parses canonically, optionally matches an external
     manifest SHA-256 pin, and extends ``pinned_chain_digest``;
   - ``archive/`` holds every listed ``<sha256>.jsonl`` as a plain single-link
     file with verified bytes/rows, no unlisted ``<hex64>.jsonl`` or ``.part``
     files, and ``events.jsonl`` does not start with an unreset duplicate of
     the newest sealed segment;
   - ``events.jsonl`` matches ``expected_active_file_identity``.
2. Section-7 length-one migration (``legacy_generation_token`` supplied):
   - ``events.seal-intent.json`` is positively absent;
   - ``events.generation.json`` equals ``wd-history-v1-<cut>-<size>-<D>``;
   - ``events.chain.json`` has exactly one entry (``bytes == cut``, ``sha256 == S``);
   - ``archive/<S>.jsonl`` and ``archive/<D>.jsonl`` both exist as plain
     single-link files of length ``cut`` with identical bytes (and no other
     ``<hex64>.jsonl`` or ``.part`` file exists);
   - ``events.jsonl`` matches ``expected_active_file_identity``, holds at least
     ``retained = size - cut`` bytes ending on LF with
     ``sha256(segment_0 + active[:retained]) == D``, plus any LF-complete
     post-cut append.

Also provides a seekable, double-fenced ``open_chain_source`` context manager
and ``wd-history-chain-v1-<sealed_bytes>-<chain_digest>`` ``BridgeCursor``
codec matching ``tools.wd_mind_history_prefix_readonly.open_history`` so Mind
can stream and verify chained history in O(1) chunk memory.
"""
from __future__ import annotations

from bisect import bisect_right
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import stat
from typing import Any, BinaryIO, Iterator

from tools import bridge_segment_chain as chain
from tools.bridge_segment_chain import LF, SegmentChainError
from waggledance.core import bridge_log_reader as bridge


CHAIN_MANIFEST_FILENAME = "events.chain.json"
SEAL_INTENT_FILENAME = "events.seal-intent.json"
GENERATION_FILENAME = "events.generation.json"
ACTIVE_FILENAME = "events.jsonl"
ARCHIVE_DIRNAME = "archive"

CHAIN_GENERATION_PREFIX = "wd-history-chain-v1-"
_CHAIN_GENERATION_RE = re.compile(
    r"wd-history-chain-v1-([1-9][0-9]{0,15})-([0-9a-f]{64})\Z"
)
_LEGACY_HISTORY_RE = re.compile(
    r"wd-history-v1-([1-9][0-9]*)-([1-9][0-9]*)-([0-9a-f]{64})\Z"
)
_HEX64_RE = re.compile(r"[0-9a-f]{64}\Z")
_SEGMENT_NAME_RE = re.compile(r"([0-9a-f]{64})\.jsonl\Z")
_PART_NAME_RE = re.compile(r"([0-9a-f]{64})\.jsonl\.part\Z")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_READ_CHUNK = 1024 * 1024


class ChainSourceError(ValueError):
    """Raised when a Bridge chain source fails any layout, pin or drift check."""


@dataclass(frozen=True, slots=True)
class ChainCursor:
    """Segment-relative position (BRIDGE_ROLLING_SEGMENTS_V1 section 5).

    When ``segment_chain`` is a 64-hex chain digest, ``segment_offset`` lies in
    ``1..entry["bytes"]`` of that sealed segment and stays valid across future
    rotations. When ``segment_chain`` is ``None``, ``segment_offset`` is the
    byte offset inside the active ``events.jsonl`` identified by
    ``active_file_identity``.
    """

    segment_chain: str | None
    segment_offset: int
    active_file_identity: str
    global_offset: int


@dataclass(frozen=True, slots=True)
class ChainSourceSnapshot:
    """Verified, double-fenced snapshot of sealed segments plus active prefix."""

    manifest: dict[str, Any]
    manifest_sha256: str
    pinned_chain_digest: str
    pin_index: int
    head_chain_digest: str
    sealed_bytes: int
    active_bytes_length: int
    end_offset: int
    active_file_identity: str
    prefix_sha256: str
    legacy_generation_token: str | None
    segment_bytes: tuple[bytes, ...]
    active_bytes: bytes
    bridge_cursor: bridge.BridgeCursor
    chain_cursor: ChainCursor

    def to_bytes(self) -> bytes:
        """Return the exact verified bytes in ``[0 : end_offset]``."""
        remaining = self.end_offset
        parts: list[bytes] = []
        for seg in self.segment_bytes:
            if remaining <= 0:
                break
            take = min(len(seg), remaining)
            parts.append(seg if take == len(seg) else seg[:take])
            remaining -= take
        if remaining > 0:
            parts.append(self.active_bytes[:remaining])
        return b"".join(parts)

    def iter_raw_lines(self) -> Iterator[bytes]:
        """Yield LF-terminated raw JSONL rows in exact log order without time filtering."""
        remaining = self.end_offset
        for seg in (*self.segment_bytes, self.active_bytes):
            if remaining <= 0 or not seg:
                continue
            view = seg if len(seg) <= remaining else seg[:remaining]
            remaining -= len(view)
            start = 0
            while start < len(view):
                nl = view.find(LF, start)
                if nl < 0:
                    raise ChainSourceError("incomplete row inside verified snapshot")
                yield view[start : nl + 1]
                start = nl + 1


def _is_hex64(value: object) -> bool:
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )


def _plain_directory(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise ChainSourceError("path must be absolute without parent traversal")
    if os.name == "nt":
        text = str(path)
        if (
            len(text) < 3
            or not text[0].isalpha()
            or text[1:3] != ":\\"
            or ":" in text[2:]
            or any(part.endswith((".", " ")) for part in path.parts[1:])
        ):
            raise ChainSourceError("non-canonical Windows directory path")
    current = path
    while True:
        try:
            info = os.lstat(current)
        except OSError as exc:
            raise ChainSourceError("directory unavailable: " + current.name) from exc
        if _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise ChainSourceError("directory is not plain: " + current.name)
        if current.parent == current:
            break
        current = current.parent


def _plain_single_link_file(path: Path) -> os.stat_result:
    _plain_directory(path.parent)
    if os.name == "nt" and (
        ":" in path.name or path.name.endswith((".", " "))
    ):
        raise ChainSourceError("non-canonical Windows file name: " + path.name)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ChainSourceError("file stat failed: " + path.name) from exc
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ChainSourceError("not a plain single-link file: " + path.name)
    return info


def _assert_positively_absent(path: Path, reason: str) -> None:
    _plain_directory(path.parent)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ChainSourceError(reason) from exc
    raise ChainSourceError(reason)


def _reserve_budget(source_budget: Any | None, size: int) -> None:
    if source_budget is None:
        return
    if type(size) is not int or size < 0:
        raise ChainSourceError("invalid read size")
    reserve = getattr(source_budget, "reserve", None)
    if not callable(reserve):
        raise ChainSourceError("invalid source_budget object")
    try:
        reserve(size)
    except Exception as exc:
        raise ChainSourceError("source read budget exceeded") from exc


def _refund_budget(source_budget: Any | None, size: int) -> None:
    if source_budget is None or size <= 0:
        return
    refund = getattr(source_budget, "_refund", None)
    if callable(refund):
        refund(size)


def _budgeted_stream_read(
    stream: BinaryIO, size: int, source_budget: Any | None
) -> bytes:
    if type(size) is not int or size < 0:
        raise ChainSourceError("invalid read size")
    if size == 0:
        return b""
    _reserve_budget(source_budget, size)
    data = stream.read(size)
    if type(data) is not bytes or len(data) > size:
        raise ChainSourceError("invalid stream read result")
    _refund_budget(source_budget, size - len(data))
    return data


def make_chain_generation_token(sealed_bytes: int, pinned_chain_digest: str) -> str:
    """Build a <=128-char ``BridgeCursor.generation`` token for Mind split checks."""
    if type(sealed_bytes) is not int or not 1 <= sealed_bytes <= 9_999_999_999_999_999:
        raise ChainSourceError("sealed_bytes out of token range")
    if not _is_hex64(pinned_chain_digest):
        raise ChainSourceError("pinned_chain_digest must be 64 lower-case hex characters")
    token = f"{CHAIN_GENERATION_PREFIX}{sealed_bytes}-{pinned_chain_digest}"
    if len(token) > 128 or _CHAIN_GENERATION_RE.fullmatch(token) is None:
        raise ChainSourceError("constructed chain generation token is invalid")
    return token


def parse_chain_generation_token(token: object) -> tuple[int, str]:
    """Parse ``wd-history-chain-v1-<sealed_bytes>-<chain_digest>``."""
    if type(token) is not str:
        raise ChainSourceError("chain generation token must be a string")
    match = _CHAIN_GENERATION_RE.fullmatch(token)
    if match is None:
        raise ChainSourceError("invalid chain generation token")
    return int(match[1]), match[2]


def resolve_chain_cursor(
    manifest: dict[str, Any], active_file_identity: str, global_offset: int
) -> ChainCursor:
    """Map a verified global byte offset ``> 0`` to a segment-relative ``ChainCursor``."""
    chain.validate_manifest(manifest)
    if type(active_file_identity) is not str or not active_file_identity:
        raise ChainSourceError("active_file_identity must be a non-empty string")
    if type(global_offset) is not int or global_offset <= 0:
        raise ChainSourceError("global_offset must be a positive integer")
    running = 0
    for entry in manifest["entries"]:
        next_running = running + entry["bytes"]
        if global_offset <= next_running:
            return ChainCursor(
                segment_chain=entry["chain"],
                segment_offset=global_offset - running,
                active_file_identity=active_file_identity,
                global_offset=global_offset,
            )
        running = next_running
    return ChainCursor(
        segment_chain=None,
        segment_offset=global_offset - running,
        active_file_identity=active_file_identity,
        global_offset=global_offset,
    )


def chain_cursor_to_global_offset(
    manifest: dict[str, Any],
    cursor: ChainCursor,
    *,
    current_active_file_identity: str,
) -> int:
    """Resolve a ``ChainCursor`` against a current (possibly extended) manifest."""
    chain.validate_manifest(manifest)
    if type(cursor) is not ChainCursor:
        raise ChainSourceError("cursor must be a ChainCursor")
    if type(cursor.global_offset) is not int or cursor.global_offset <= 0:
        raise ChainSourceError("cursor global_offset must be positive")
    if cursor.segment_chain is not None:
        try:
            idx = chain.locate_pin(manifest, cursor.segment_chain)
        except SegmentChainError as exc:
            raise ChainSourceError(str(exc)) from exc
        entry = manifest["entries"][idx]
        if (
            type(cursor.segment_offset) is not int
            or not 1 <= cursor.segment_offset <= entry["bytes"]
        ):
            raise ChainSourceError("cursor segment_offset out of bounds")
        resolved = (
            sum(item["bytes"] for item in manifest["entries"][:idx])
            + cursor.segment_offset
        )
        if resolved != cursor.global_offset:
            raise ChainSourceError("cursor global_offset inconsistent with chain")
        return resolved
    if (
        type(cursor.segment_offset) is not int
        or cursor.segment_offset <= 0
        or cursor.active_file_identity != current_active_file_identity
    ):
        raise ChainSourceError("active ChainCursor does not match current active file")
    resolved = manifest["total_bytes"] + cursor.segment_offset
    if resolved != cursor.global_offset:
        raise ChainSourceError("active ChainCursor invalidated by rotation")
    return resolved


def _parse_legacy_token(token: object) -> tuple[int, int, str]:
    if type(token) is not str:
        raise ChainSourceError("legacy_generation_token must be a string")
    match = _LEGACY_HISTORY_RE.fullmatch(token)
    if match is None:
        raise ChainSourceError("malformed legacy_generation_token")
    cut, size, digest = int(match[1]), int(match[2]), match[3]
    if cut >= size:
        raise ChainSourceError("legacy_generation_token requires cut < size")
    return cut, size, digest


def _read_verified_manifest(
    manifest_path: Path, expected_manifest_sha256: str | None
) -> tuple[dict[str, Any], bytes, str, str, int, int]:
    if expected_manifest_sha256 is not None and not _is_hex64(expected_manifest_sha256):
        raise ChainSourceError("expected_manifest_sha256 must be 64 lower-case hex")
    try:
        before = _plain_single_link_file(manifest_path)
    except FileNotFoundError as exc:
        raise ChainSourceError("chain manifest is missing") from exc
    if not 0 < before.st_size <= chain.MAX_MANIFEST_BYTES:
        raise ChainSourceError("chain manifest size out of bounds")
    with bridge._open_log(manifest_path) as stream:
        opened = os.fstat(stream.fileno())
        if (
            not opened.st_ino
            or not os.path.samestat(before, opened)
            or opened.st_size != before.st_size
        ):
            raise ChainSourceError("chain manifest changed while opening")
        identity = bridge._file_identity(stream)
        raw = stream.read(chain.MAX_MANIFEST_BYTES + 1)
        after = os.fstat(stream.fileno())
        if (
            len(raw) != before.st_size
            or after.st_size != before.st_size
            or after.st_mtime_ns != before.st_mtime_ns
            or bridge._file_identity(stream) != identity
        ):
            raise ChainSourceError("chain manifest changed during read")
    recheck = _plain_single_link_file(manifest_path)
    with bridge._open_log(manifest_path) as current:
        if (
            bridge._file_identity(current) != identity
            or recheck.st_size != before.st_size
            or recheck.st_mtime_ns != before.st_mtime_ns
        ):
            raise ChainSourceError("chain manifest replaced during read")
    digest = hashlib.sha256(raw).hexdigest()
    if expected_manifest_sha256 is not None and not hmac.compare_digest(
        digest, expected_manifest_sha256
    ):
        raise ChainSourceError("chain manifest digest mismatch")
    try:
        manifest = chain.parse_manifest(raw)
    except SegmentChainError as exc:
        raise ChainSourceError(str(exc)) from exc
    return manifest, raw, digest, identity, before.st_size, before.st_mtime_ns


def _verify_archive_directory_listing(
    archive_dir: Path,
    entries: list[dict[str, Any]],
    legacy_cut_digest: str | None,
) -> dict[str, str]:
    """Verify ``archive/`` has every listed segment and no unlisted segment/part."""
    _plain_directory(archive_dir)
    wanted = {entry["sha256"]: entry for entry in entries}
    allowed_extra: set[str] = set()
    if legacy_cut_digest is not None:
        if legacy_cut_digest in wanted:
            raise ChainSourceError("legacy whole-cut digest collides with segment digest")
        allowed_extra.add(legacy_cut_digest)

    found_exact_names: dict[str, str] = {}
    with os.scandir(archive_dir) as scan:
        names = sorted(item.name for item in scan)
    for name in names:
        lowered = name.lower()
        if _PART_NAME_RE.fullmatch(lowered):
            raise ChainSourceError("archive holds unfinished .part file: " + name)
        seg_match = _SEGMENT_NAME_RE.fullmatch(lowered)
        if not seg_match:
            # Foreign/index files are never opened or trusted in V1.
            continue
        seg_sha = seg_match[1]
        if seg_sha not in wanted and seg_sha not in allowed_extra:
            raise ChainSourceError("archive holds unlisted segment file: " + name)
        if seg_sha in found_exact_names:
            raise ChainSourceError("archive holds case-colliding segment file: " + name)
        info = _plain_single_link_file(archive_dir / name)
        expected_bytes = (
            wanted[seg_sha]["bytes"]
            if seg_sha in wanted
            else entries[0]["bytes"]
        )
        if info.st_size != expected_bytes:
            raise ChainSourceError("archive file size mismatch: " + name)
        found_exact_names[seg_sha] = name

    for seg_sha in wanted:
        if seg_sha not in found_exact_names:
            raise ChainSourceError(f"missing listed archive segment: {seg_sha}.jsonl")
    for extra_sha in allowed_extra:
        if extra_sha not in found_exact_names:
            raise ChainSourceError(f"missing legacy migration archive: {extra_sha}.jsonl")
    return found_exact_names


def _validate_active_path(active_path: Path | str) -> tuple[Path, Path]:
    path = Path(active_path)
    if path.name != ACTIVE_FILENAME:
        raise ChainSourceError("active_path must name events.jsonl")
    _plain_directory(path.parent)
    return path, path.parent


def _check_generation_sidecar(
    generation_path: Path,
    entries: list[dict[str, Any]],
    legacy_generation_token: str | None,
) -> tuple[int, int, str] | None:
    if legacy_generation_token is None:
        _assert_positively_absent(
            generation_path,
            "ambiguous layout: events.generation.json present without legacy_generation_token",
        )
        return None
    cut, size, legacy_digest = _parse_legacy_token(legacy_generation_token)
    if len(entries) != 1:
        raise ChainSourceError(
            "ambiguous layout: legacy migration forbids multiple chain segments"
        )
    if entries[0]["bytes"] != cut:
        raise ChainSourceError("legacy cut length does not match chain entry 0")
    try:
        _plain_single_link_file(generation_path)
    except FileNotFoundError as exc:
        raise ChainSourceError("legacy events.generation.json is missing") from exc
    try:
        observed = bridge._read_generation(generation_path)
    except bridge._GenerationError as exc:
        raise ChainSourceError("legacy events.generation.json is invalid") from exc
    if observed != legacy_generation_token:
        raise ChainSourceError("legacy events.generation.json token mismatch")
    return cut, size, legacy_digest


def _hash_open_prefix(
    stream: BinaryIO, length: int, source_budget: Any | None = None
) -> tuple[str, int, bytes]:
    """Hash ``length`` bytes from offset 0; return (sha256, lf_count, last_byte)."""
    stream.seek(0)
    digest = hashlib.sha256()
    lf_count = 0
    remaining = length
    last_byte = b""
    while remaining > 0:
        chunk = _budgeted_stream_read(
            stream, min(_READ_CHUNK, remaining), source_budget
        )
        if not chunk:
            raise ChainSourceError("short read while verifying source")
        digest.update(chunk)
        lf_count += chunk.count(LF)
        last_byte = chunk[-1:]
        remaining -= len(chunk)
    return digest.hexdigest(), lf_count, last_byte


def check_chain_source(
    active_path: Path | str,
    *,
    pinned_chain_digest: str,
    expected_active_file_identity: str,
    expected_manifest_sha256: str | None = None,
    legacy_generation_token: str | None = None,
    end_offset: int | None = None,
    allow_rotation_extension: bool = False,
) -> dict[str, Any]:
    """Metadata, pin, identity, seal-intent and archive-layout fence (no full payload read)."""
    if not _is_hex64(pinned_chain_digest):
        raise ChainSourceError("pinned_chain_digest must be 64 lower-case hex")
    if (
        type(expected_active_file_identity) is not str
        or not expected_active_file_identity
    ):
        raise ChainSourceError("expected_active_file_identity must be a non-empty string")
    if type(allow_rotation_extension) is not bool:
        raise ChainSourceError("allow_rotation_extension must be a bool")
    if end_offset is not None and (type(end_offset) is not int or end_offset <= 0):
        raise ChainSourceError("end_offset must be a positive integer")

    active, shared = _validate_active_path(active_path)
    seal_intent = shared / SEAL_INTENT_FILENAME
    manifest_path = shared / CHAIN_MANIFEST_FILENAME
    generation_path = shared / GENERATION_FILENAME
    archive_dir = shared / ARCHIVE_DIRNAME

    _assert_positively_absent(seal_intent, "seal intent is present")
    manifest, manifest_raw, manifest_sha, manifest_id, manifest_size, manifest_mtime = (
        _read_verified_manifest(manifest_path, expected_manifest_sha256)
    )
    try:
        pin_index = chain.locate_pin(manifest, pinned_chain_digest)
    except SegmentChainError as exc:
        raise ChainSourceError(str(exc)) from exc

    entries = manifest["entries"]
    legacy = _check_generation_sidecar(
        generation_path, entries, legacy_generation_token
    )
    legacy_digest = legacy[2] if legacy is not None else None
    found_names = _verify_archive_directory_listing(archive_dir, entries, legacy_digest)

    try:
        active_stat = _plain_single_link_file(active)
    except FileNotFoundError as exc:
        raise ChainSourceError("active events.jsonl is missing") from exc

    sealed_bytes = manifest["total_bytes"]
    if end_offset is not None and end_offset <= sealed_bytes:
        running = 0
        for entry in entries:
            next_running = running + entry["bytes"]
            if end_offset <= next_running:
                seg_path = archive_dir / found_names[entry["sha256"]]
                with bridge._open_log(seg_path) as seg_stream:
                    seg_stream.seek(end_offset - running - 1)
                    if seg_stream.read(1) != LF:
                        raise ChainSourceError("sealed cursor does not end on LF")
                break
            running = next_running
    min_active = (legacy[1] - legacy[0]) if legacy is not None else 0
    if end_offset is not None and end_offset > sealed_bytes:
        min_active = max(min_active, end_offset - sealed_bytes)

    with bridge._open_log(active) as active_stream:
        opened = os.fstat(active_stream.fileno())
        if not opened.st_ino or not os.path.samestat(active_stat, opened):
            raise ChainSourceError("active events.jsonl changed while opening")
        observed_identity = bridge._file_identity(active_stream)
        if observed_identity != expected_active_file_identity:
            can_extend = (
                allow_rotation_extension
                and legacy is None
                and expected_manifest_sha256 is None
                and end_offset is not None
                and len(entries) > pin_index + 1
                and sealed_bytes >= end_offset
            )
            if not can_extend:
                raise ChainSourceError("active events.jsonl file identity mismatch")
        if opened.st_size < min_active:
            raise ChainSourceError("active events.jsonl shorter than required prefix")
        if end_offset is not None and end_offset > sealed_bytes:
            rel_end = end_offset - sealed_bytes
            active_stream.seek(rel_end - 1)
            if active_stream.read(1) != LF:
                raise ChainSourceError("active cursor does not end on LF")

    _assert_positively_absent(seal_intent, "seal intent appeared during check")
    manifest2, raw2, _, id2, size2, mtime2 = _read_verified_manifest(
        manifest_path, expected_manifest_sha256
    )
    if (
        raw2 != manifest_raw
        or id2 != manifest_id
        or size2 != manifest_size
        or mtime2 != manifest_mtime
        or manifest2 != manifest
    ):
        raise ChainSourceError("chain manifest drifted during check")
    _check_generation_sidecar(generation_path, entries, legacy_generation_token)
    return {
        "manifest": manifest,
        "manifest_sha256": manifest_sha,
        "pin_index": pin_index,
        "sealed_bytes": sealed_bytes,
        "active_file_identity": observed_identity,
        "active_size": opened.st_size,
    }


class ChainByteStream:
    """Seekable O(1)-memory read-only view across open sealed segments + active prefix."""

    def __init__(
        self,
        streams: tuple[BinaryIO, ...],
        lengths: tuple[int, ...],
        end_offset: int,
        source_budget: Any | None,
    ) -> None:
        self._streams = streams
        self._lengths = lengths
        starts = [0]
        total = 0
        for length in lengths:
            total += length
            starts.append(total)
        if end_offset > total:
            raise ChainSourceError("end_offset exceeds opened chain extent")
        self._starts = tuple(starts)
        self._end = end_offset
        self._budget = source_budget
        self._pos = 0
        self._pending = b""

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int) -> int:
        if type(offset) is not int or not 0 <= offset <= self._end:
            raise ChainSourceError("chain stream offset out of bounds")
        if offset != self._pos:
            self._pending = b""
        self._pos = offset
        return offset

    def _locate(self, global_pos: int) -> tuple[int, int]:
        idx = bisect_right(self._starts, global_pos) - 1
        while idx < len(self._lengths) and self._lengths[idx] == 0:
            idx += 1
        return idx, global_pos - self._starts[idx]

    def read(self, size: int = -1) -> bytes:
        return self._consume(size, line=False)

    def readline(self, size: int = -1) -> bytes:
        return self._consume(size, line=True)

    def _consume(self, size: int, *, line: bool) -> bytes:
        if type(size) is not int or size < -1:
            raise ChainSourceError("invalid read length")
        if size == 0 or self._pos == self._end:
            return b""
        available = self._end - self._pos
        limit = available if size == -1 else min(size, available)
        if line:
            # Each verified segment ends on LF. Never prefetch into the next.
            idx, rel = self._locate(self._pos)
            limit = min(limit, self._lengths[idx] - rel)

        # The unbuffered sources may be expensive. Carry only the already
        # paid tail of the last block and only across sequential accesses.
        cached = self._pending
        reserved = max(0, limit - len(cached))
        _reserve_budget(self._budget, reserved)
        charged = 0
        done = 0
        parts: list[bytes] = []
        try:
            while done < limit:
                if not cached:
                    idx, rel = self._locate(self._pos + done)
                    step = min(self._lengths[idx] - rel, limit - done)
                    if line:
                        step = min(step, 4096)
                    stream = self._streams[idx]
                    stream.seek(rel)
                    # Keep the whole charge if the source raises mid-read.
                    charged += step
                    cached = stream.read(step)
                    if type(cached) is not bytes or len(cached) > step:
                        raise ChainSourceError("invalid chain stream read")
                    if len(cached) != step:
                        charged -= step - len(cached)
                        raise ChainSourceError("short read from chain stream")
                take = min(len(cached), limit - done)
                nl = cached.find(LF, 0, take) if line else -1
                if nl >= 0:
                    take = nl + 1
                parts.append(cached[:take])
                cached = cached[take:]
                done += take
                if nl >= 0:
                    break
            result = parts[0] if len(parts) == 1 else b"".join(parts)
        finally:
            _refund_budget(self._budget, reserved - charged)
        self._pending = cached
        self._pos += done
        return result


@contextmanager
def _opened_verified_chain(
    active_path: Path | str,
    *,
    pinned_chain_digest: str,
    expected_active_file_identity: str,
    expected_manifest_sha256: str | None,
    legacy_generation_token: str | None,
    end_offset: int | None,
    expected_prefix_sha256: str | None,
    source_budget: Any | None,
    allow_rotation_extension: bool,
) -> Iterator[tuple[dict[str, Any], ChainByteStream]]:
    if not _is_hex64(pinned_chain_digest):
        raise ChainSourceError("pinned_chain_digest must be 64 lower-case hex")
    if (
        type(expected_active_file_identity) is not str
        or not expected_active_file_identity
    ):
        raise ChainSourceError("expected_active_file_identity must be a non-empty string")
    if expected_prefix_sha256 is not None and not _is_hex64(expected_prefix_sha256):
        raise ChainSourceError("expected_prefix_sha256 must be 64 lower-case hex")
    if type(allow_rotation_extension) is not bool:
        raise ChainSourceError("allow_rotation_extension must be a bool")
    if end_offset is not None and (type(end_offset) is not int or end_offset <= 0):
        raise ChainSourceError("end_offset must be a positive integer")

    active, shared = _validate_active_path(active_path)
    seal_intent = shared / SEAL_INTENT_FILENAME
    manifest_path = shared / CHAIN_MANIFEST_FILENAME
    generation_path = shared / GENERATION_FILENAME
    archive_dir = shared / ARCHIVE_DIRNAME

    _assert_positively_absent(seal_intent, "seal intent is present")
    manifest, manifest_raw, manifest_sha, manifest_id, manifest_size, manifest_mtime = (
        _read_verified_manifest(manifest_path, expected_manifest_sha256)
    )
    try:
        pin_index = chain.locate_pin(manifest, pinned_chain_digest)
    except SegmentChainError as exc:
        raise ChainSourceError(str(exc)) from exc

    entries = manifest["entries"]
    legacy = _check_generation_sidecar(
        generation_path, entries, legacy_generation_token
    )
    legacy_digest = legacy[2] if legacy is not None else None
    found_names = _verify_archive_directory_listing(
        archive_dir, entries, legacy_digest
    )

    with ExitStack() as stack:
        seg_streams: list[BinaryIO] = []
        seg_stats: list[tuple[Path, os.stat_result, str]] = []
        for entry in entries:
            seg_path = archive_dir / found_names[entry["sha256"]]
            info = _plain_single_link_file(seg_path)
            if info.st_size != entry["bytes"]:
                raise ChainSourceError("segment size mismatch: " + seg_path.name)
            handle = stack.enter_context(bridge._open_log(seg_path))
            opened = os.fstat(handle.fileno())
            if (
                not opened.st_ino
                or not os.path.samestat(info, opened)
                or opened.st_size != entry["bytes"]
            ):
                raise ChainSourceError("segment changed while opening: " + seg_path.name)
            seg_streams.append(handle)
            seg_stats.append((seg_path, info, bridge._file_identity(handle)))

        legacy_handle: BinaryIO | None = None
        legacy_stat: tuple[Path, os.stat_result, str] | None = None
        if legacy is not None:
            leg_path = archive_dir / found_names[legacy[2]]
            leg_info = _plain_single_link_file(leg_path)
            if leg_info.st_size != legacy[0]:
                raise ChainSourceError("legacy archive size mismatch")
            legacy_handle = stack.enter_context(bridge._open_log(leg_path))
            leg_opened = os.fstat(legacy_handle.fileno())
            if (
                not leg_opened.st_ino
                or not os.path.samestat(leg_info, leg_opened)
                or leg_opened.st_size != legacy[0]
            ):
                raise ChainSourceError("legacy archive changed while opening")
            legacy_stat = (leg_path, leg_info, bridge._file_identity(legacy_handle))

        try:
            active_info = _plain_single_link_file(active)
        except FileNotFoundError as exc:
            raise ChainSourceError("active events.jsonl is missing") from exc
        active_handle = stack.enter_context(bridge._open_log(active))
        active_opened = os.fstat(active_handle.fileno())
        if not active_opened.st_ino or not os.path.samestat(active_info, active_opened):
            raise ChainSourceError("active events.jsonl changed while opening")
        active_identity = bridge._file_identity(active_handle)

        sealed_bytes = manifest["total_bytes"]
        if active_identity != expected_active_file_identity:
            can_extend = (
                allow_rotation_extension
                and legacy is None
                and expected_manifest_sha256 is None
                and end_offset is not None
                and len(entries) > pin_index + 1
                and sealed_bytes >= end_offset
            )
            if not can_extend:
                raise ChainSourceError("active events.jsonl file identity mismatch")

        initial_active_size = active_opened.st_size
        total_available = sealed_bytes + initial_active_size
        effective_end = total_available if end_offset is None else end_offset
        if not 0 < effective_end <= total_available:
            raise ChainSourceError("end_offset out of available source bounds")

        active_prefix_len = max(0, effective_end - sealed_bytes)
        retained_len = (legacy[1] - legacy[0]) if legacy is not None else 0
        newest_bytes = entries[-1]["bytes"]
        newest_check_len = (
            newest_bytes if initial_active_size >= newest_bytes else 0
        )
        min_active_size = max(active_prefix_len, retained_len)
        if initial_active_size < min_active_size:
            raise ChainSourceError("active events.jsonl shorter than required prefix")
        active_verify_len = max(active_prefix_len, retained_len, newest_check_len)

        def fence() -> None:
            nonlocal initial_active_size
            _assert_positively_absent(seal_intent, "seal intent is present")
            m_now, raw_now, _, id_now, size_now, mtime_now = _read_verified_manifest(
                manifest_path, expected_manifest_sha256
            )
            if (
                raw_now != manifest_raw
                or id_now != manifest_id
                or size_now != manifest_size
                or mtime_now != manifest_mtime
                or m_now != manifest
            ):
                raise ChainSourceError("chain manifest drifted during read")
            _check_generation_sidecar(
                generation_path, entries, legacy_generation_token
            )
            _verify_archive_directory_listing(archive_dir, entries, legacy_digest)
            for idx, (seg_path, orig_info, orig_id) in enumerate(seg_stats):
                cur_info = _plain_single_link_file(seg_path)
                cur_open = os.fstat(seg_streams[idx].fileno())
                if (
                    not os.path.samestat(orig_info, cur_open)
                    or not os.path.samestat(cur_info, cur_open)
                    or cur_open.st_size != orig_info.st_size
                    or cur_open.st_mtime_ns != orig_info.st_mtime_ns
                    or cur_info.st_mtime_ns != orig_info.st_mtime_ns
                    or bridge._file_identity(seg_streams[idx]) != orig_id
                ):
                    raise ChainSourceError("sealed segment changed during read")
            if legacy_handle is not None and legacy_stat is not None:
                l_path, l_info, l_id = legacy_stat
                cur_l_info = _plain_single_link_file(l_path)
                cur_l_open = os.fstat(legacy_handle.fileno())
                if (
                    not os.path.samestat(l_info, cur_l_open)
                    or not os.path.samestat(cur_l_info, cur_l_open)
                    or cur_l_open.st_size != l_info.st_size
                    or cur_l_open.st_mtime_ns != l_info.st_mtime_ns
                    or cur_l_info.st_mtime_ns != l_info.st_mtime_ns
                    or bridge._file_identity(legacy_handle) != l_id
                ):
                    raise ChainSourceError("legacy archive changed during read")
            cur_act_info = _plain_single_link_file(active)
            cur_act_open = os.fstat(active_handle.fileno())
            if (
                not os.path.samestat(cur_act_info, cur_act_open)
                or bridge._file_identity(active_handle) != active_identity
                or cur_act_open.st_size < initial_active_size
            ):
                raise ChainSourceError("active events.jsonl changed or truncated")
            with bridge._open_log(active) as reopened:
                if (
                    bridge._file_identity(reopened) != active_identity
                    or os.fstat(reopened.fileno()).st_size < initial_active_size
                ):
                    raise ChainSourceError("active events.jsonl replaced during read")
            initial_active_size = cur_act_open.st_size

        def verify_bytes_pass(*, check_legacy_copy: bool) -> str:
            prefix_hasher = hashlib.sha256()
            legacy_cut_hasher = hashlib.sha256() if legacy is not None else None
            global_pos = 0

            for idx, entry in enumerate(entries):
                seg_stream = seg_streams[idx]
                seg_stream.seek(0)
                seg_hasher = hashlib.sha256()
                seg_lf = 0
                seg_rem = entry["bytes"]
                seg_last = b""
                while seg_rem > 0:
                    chunk = _budgeted_stream_read(
                        seg_stream, min(_READ_CHUNK, seg_rem), source_budget
                    )
                    if not chunk:
                        raise ChainSourceError("short read from sealed segment")
                    seg_hasher.update(chunk)
                    seg_lf += chunk.count(LF)
                    seg_last = chunk[-1:]
                    if legacy_cut_hasher is not None and idx == 0:
                        legacy_cut_hasher.update(chunk)
                    if global_pos < effective_end:
                        take = min(len(chunk), effective_end - global_pos)
                        part = chunk if take == len(chunk) else chunk[:take]
                        prefix_hasher.update(part)
                        if global_pos + take == effective_end and not part.endswith(LF):
                            raise ChainSourceError("chain prefix does not end on LF")
                    global_pos += len(chunk)
                    seg_rem -= len(chunk)
                if seg_hasher.hexdigest() != entry["sha256"]:
                    raise ChainSourceError("sealed segment digest mismatch")
                if seg_last != LF or seg_lf != entry["rows"]:
                    raise ChainSourceError("sealed segment rows mismatch")

            if check_legacy_copy and legacy_handle is not None and legacy is not None:
                # Independent bounded read to verify archive/<D>.jsonl == archive/<S>.jsonl
                # without distorting the 2 * extent Mind source_budget contract.
                leg_sha, _, leg_last = _hash_open_prefix(
                    legacy_handle, legacy[0], source_budget=None
                )
                if leg_sha != entries[0]["sha256"] or leg_last != LF:
                    raise ChainSourceError(
                        "legacy archive bytes do not match entry 0 segment"
                    )

            if active_verify_len > 0:
                active_handle.seek(0)
                newest_hasher = hashlib.sha256() if newest_check_len > 0 else None
                act_pos = 0
                while act_pos < active_verify_len:
                    step = min(_READ_CHUNK, active_verify_len - act_pos)
                    # Only charge source_budget up to max(active_prefix_len, retained_len)
                    # so an unreset-active probe past end_offset does not over-bill Mind's 2*extent budget.
                    billed_end = max(active_prefix_len, retained_len)
                    billed = max(0, min(act_pos + step, billed_end) - act_pos)
                    _reserve_budget(source_budget, billed)
                    chunk = active_handle.read(step)
                    if type(chunk) is not bytes or len(chunk) != step:
                        actual_billed = max(
                            0,
                            min(act_pos + (len(chunk) if type(chunk) is bytes else 0), billed_end)
                            - act_pos,
                        )
                        _refund_budget(source_budget, billed - actual_billed)
                        raise ChainSourceError("short read from active events.jsonl")

                    if newest_hasher is not None and act_pos < newest_check_len:
                        take_new = min(len(chunk), newest_check_len - act_pos)
                        newest_hasher.update(chunk[:take_new])

                    if legacy_cut_hasher is not None and act_pos < retained_len:
                        take_ret = min(len(chunk), retained_len - act_pos)
                        ret_part = chunk[:take_ret]
                        legacy_cut_hasher.update(ret_part)
                        if act_pos + take_ret == retained_len and not ret_part.endswith(LF):
                            raise ChainSourceError(
                                "legacy retained suffix in active file does not end on LF"
                            )

                    if act_pos < active_prefix_len:
                        take_pre = min(len(chunk), active_prefix_len - act_pos)
                        pre_part = chunk[:take_pre]
                        prefix_hasher.update(pre_part)
                        if act_pos + take_pre == active_prefix_len and not pre_part.endswith(LF):
                            raise ChainSourceError(
                                "active prefix in events.jsonl does not end on LF"
                            )
                    act_pos += len(chunk)

                if (
                    newest_hasher is not None
                    and newest_hasher.hexdigest() == entries[-1]["sha256"]
                ):
                    raise ChainSourceError(
                        "unreset active events.jsonl duplicates newest sealed segment"
                    )

            if (
                legacy_cut_hasher is not None
                and legacy is not None
                and not hmac.compare_digest(legacy_cut_hasher.hexdigest(), legacy[2])
            ):
                raise ChainSourceError(
                    "legacy cut digest mismatch across segment 0 and retained prefix"
                )

            computed_prefix_sha = prefix_hasher.hexdigest()
            if expected_prefix_sha256 is not None and not hmac.compare_digest(
                computed_prefix_sha, expected_prefix_sha256
            ):
                raise ChainSourceError("prefix SHA-256 mismatch")
            return computed_prefix_sha

        fence()
        first_prefix_sha = verify_bytes_pass(check_legacy_copy=True)
        fence()

        streams_tuple = tuple(seg_streams) + (active_handle,)
        lengths_tuple = tuple(entry["bytes"] for entry in entries) + (active_prefix_len,)
        reader_stream = ChainByteStream(
            streams=streams_tuple,
            lengths=lengths_tuple,
            end_offset=effective_end,
            source_budget=source_budget,
        )
        meta = {
            "manifest": manifest,
            "manifest_sha256": manifest_sha,
            "pinned_chain_digest": pinned_chain_digest,
            "pin_index": pin_index,
            "head_chain_digest": manifest["head"],
            "sealed_bytes": sealed_bytes,
            "active_bytes_length": active_prefix_len,
            "end_offset": effective_end,
            "active_file_identity": active_identity,
            "prefix_sha256": first_prefix_sha,
            "legacy_generation_token": legacy_generation_token,
        }
        yield meta, reader_stream
        fence()
        second_prefix_sha = verify_bytes_pass(check_legacy_copy=True)
        if not hmac.compare_digest(second_prefix_sha, first_prefix_sha):
            raise ChainSourceError("source prefix mutated during read")
        fence()


@contextmanager
def open_chain_source(
    active_path: Path | str,
    *,
    end_cursor: bridge.BridgeCursor,
    expected_prefix_sha256: str,
    expected_manifest_sha256: str | None = None,
    legacy_generation_token: str | None = None,
    source_budget: Any | None = None,
    allow_rotation_extension: bool = False,
) -> Iterator[ChainByteStream]:
    """Yield a seekable, double-fenced ``ChainByteStream`` for Mind cursor bindings.

    Drop-in counterpart to ``tools.wd_mind_history_prefix_readonly.open_history``:
    ``end_cursor`` carries ``generation = "wd-history-chain-v1-<sealed_bytes>-<pin>"``,
    ``offset = global_end_offset``, and ``file_identity = active_file_identity``.
    Callers must discard any read state unless this context exits cleanly.
    """
    if (
        type(end_cursor) is not bridge.BridgeCursor
        or bridge._validate_cursor(end_cursor) is not None
        or type(end_cursor.offset) is not int
        or end_cursor.offset <= 0
        or type(end_cursor.file_identity) is not str
        or not end_cursor.file_identity
    ):
        raise ChainSourceError("invalid BridgeCursor for chain source")
    if not _is_hex64(expected_prefix_sha256):
        raise ChainSourceError("expected_prefix_sha256 must be 64 lower-case hex")
    token_sealed_bytes, pinned_chain_digest = parse_chain_generation_token(
        end_cursor.generation
    )

    with _opened_verified_chain(
        active_path,
        pinned_chain_digest=pinned_chain_digest,
        expected_active_file_identity=end_cursor.file_identity,
        expected_manifest_sha256=expected_manifest_sha256,
        legacy_generation_token=legacy_generation_token,
        end_offset=end_cursor.offset,
        expected_prefix_sha256=expected_prefix_sha256,
        source_budget=source_budget,
        allow_rotation_extension=allow_rotation_extension,
    ) as (meta, stream):
        manifest = meta["manifest"]
        pin_index = meta["pin_index"]
        sealed_at_pin = sum(
            entry["bytes"] for entry in manifest["entries"][: pin_index + 1]
        )
        if sealed_at_pin != token_sealed_bytes:
            raise ChainSourceError(
                "cursor token sealed_bytes does not match pinned chain entry"
            )
        if not allow_rotation_extension and manifest["total_bytes"] != token_sealed_bytes:
            raise ChainSourceError(
                "chain extended after cursor was bound while allow_rotation_extension=False"
            )
        yield stream


def scan_chain_source(
    active_path: Path | str,
    *,
    pinned_chain_digest: str,
    expected_active_file_identity: str,
    expected_manifest_sha256: str | None = None,
    legacy_generation_token: str | None = None,
    end_offset: int | None = None,
    expected_prefix_sha256: str | None = None,
    source_budget: Any | None = None,
    allow_rotation_extension: bool = False,
) -> ChainSourceSnapshot:
    """Perform a full double-fenced verified scan of sealed segments + active prefix."""
    with _opened_verified_chain(
        active_path,
        pinned_chain_digest=pinned_chain_digest,
        expected_active_file_identity=expected_active_file_identity,
        expected_manifest_sha256=expected_manifest_sha256,
        legacy_generation_token=legacy_generation_token,
        end_offset=end_offset,
        expected_prefix_sha256=expected_prefix_sha256,
        source_budget=source_budget,
        allow_rotation_extension=allow_rotation_extension,
    ) as (meta, stream):
        manifest = meta["manifest"]
        effective_end = meta["end_offset"]
        # Materialize the verified slices inside the double-fenced context so the
        # post-yield verification pass proves nothing drifted during materialization.
        seg_bytes_list: list[bytes] = []
        stream.seek(0)
        for entry in manifest["entries"]:
            rem_to_end = max(0, effective_end - stream.tell())
            take = min(entry["bytes"], rem_to_end)
            seg_bytes_list.append(stream.read(take) if take > 0 else b"")
        rem_active = max(0, effective_end - stream.tell())
        act_bytes = stream.read(rem_active) if rem_active > 0 else b""
        if stream.tell() != effective_end:
            raise ChainSourceError("materialized snapshot length mismatch")

    active_identity = meta["active_file_identity"]
    sealed_bytes = meta["sealed_bytes"]
    # Bind the returned BridgeCursor to the verified manifest head and total sealed bytes.
    bridge_cursor = bridge.BridgeCursor(
        offset=effective_end,
        file_identity=active_identity,
        generation=make_chain_generation_token(
            sealed_bytes, meta["head_chain_digest"]
        ),
    )
    rel_cursor = resolve_chain_cursor(manifest, active_identity, effective_end)
    return ChainSourceSnapshot(
        manifest=manifest,
        manifest_sha256=meta["manifest_sha256"],
        pinned_chain_digest=meta["pinned_chain_digest"],
        pin_index=meta["pin_index"],
        head_chain_digest=meta["head_chain_digest"],
        sealed_bytes=sealed_bytes,
        active_bytes_length=len(act_bytes),
        end_offset=effective_end,
        active_file_identity=active_identity,
        prefix_sha256=meta["prefix_sha256"],
        legacy_generation_token=legacy_generation_token,
        segment_bytes=tuple(seg_bytes_list),
        active_bytes=act_bytes,
        bridge_cursor=bridge_cursor,
        chain_cursor=rel_cursor,
    )


def _logical_tail(stream, end: int, rows: int, cap: int):
    """Select complete LF rows, preserving CR for the normal parser.

    Keep one extra byte to prove the oldest selected row starts at a boundary.
    A short window caused by the byte cap cannot establish an empty inbox.
    """
    if type(rows) is not int or not 1 <= rows <= bridge.MAX_MAX_ROWS:
        raise ChainSourceError("invalid tail row limit")
    if type(cap) is not int or not 1 <= cap <= bridge.MAX_MAX_BYTES:
        raise ChainSourceError("invalid tail byte limit")
    pos = end
    floor = max(0, end - cap - 1)
    parts = []
    delimiters = 0
    while pos > floor and delimiters <= rows:
        take = min(65536, pos - floor)
        pos -= take
        stream.seek(pos)
        piece = stream.read(take)
        if len(piece) != take or (not parts and not piece.endswith(LF)):
            raise ChainSourceError("incomplete chain tail")
        delimiters += piece.count(LF)
        parts.append(piece)
    buf = b"".join(reversed(parts))
    del parts
    if pos or len(buf) > cap:
        # The first fragment may be partial, even when it looks like JSON.
        buf = buf.partition(LF)[2]
    selected = buf.rsplit(LF, rows + 1)[:-1][-rows:]
    cut = len(selected) < rows and end > len(buf)
    return selected, cut, end - pos


_TAIL_PIN = "WD_BRIDGE_EXPECTED_HISTORY"
_TAIL_CHAIN = re.compile(
    r"(wd-history-chain-v1-([1-9][0-9]{0,8})-([0-9a-f]{64}))\|"
    r"(windows-v1:[0-9a-f]{8}:[0-9a-f]{16})\|([1-9][0-9]{0,8})\|([0-9a-f]{64})"
)
_TAIL_LEGACY = re.compile(r"wd-history-v1-([1-9][0-9]{0,8})-([1-9][0-9]{0,8})-[0-9a-f]{64}")


def _blocked_tail(reason="chain_history_unavailable"):
    return bridge.BridgeLineReadResult(bridge.BridgeReadStatus.BLOCKED, reason)


def _chain_marker_present(path):
    for name in ("events.chain.json", SEAL_INTENT_FILENAME):
        try:
            path.with_name(name).lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def chain_read_required(path: Path) -> bool:
    """Never infer a chain binding from files beside the active log."""
    pin = os.environ.get(_TAIL_PIN)
    legacy = _TAIL_LEGACY.fullmatch(pin or "")
    if pin is None or (legacy and int(legacy[1]) < int(legacy[2]) <= 640 * 1024**2):
        if _chain_marker_present(path):
            raise ChainSourceError("chain_history_unavailable")
        return False
    if not _TAIL_CHAIN.fullmatch(pin):
        raise ChainSourceError("chain_history_unavailable")
    return True


@contextmanager
def _bound_tail_stream(path: Path):
    match = _TAIL_CHAIN.fullmatch(os.environ.get(_TAIL_PIN, ""))
    if not match or path.name != "events.jsonl":
        raise ChainSourceError("invalid chain binding")
    token, sealed, head, identity, size, expected = match.groups()
    offset = int(size)
    if not int(sealed) <= offset <= 640 * 1024**2:
        raise ChainSourceError("invalid binding offset")
    with _opened_verified_chain(
        path.absolute(), pinned_chain_digest=head,
        expected_active_file_identity=identity, expected_manifest_sha256=None,
        legacy_generation_token=None, end_offset=None, expected_prefix_sha256=None,
        source_budget=None, allow_rotation_extension=False,
    ) as (meta, stream):
        if (meta["sealed_bytes"] != int(sealed) or meta["head_chain_digest"] != head
                or meta["active_file_identity"] != identity or meta["end_offset"] < offset):
            raise ChainSourceError("chain launch binding changed")
        yield token, meta, stream, offset, expected


class ViewPositionError(ChainSourceError):
    """The remembered position cannot be applied to this verified chain."""


def _check_marks(stream, meta, offset, expected, cursor):
    marks = [(offset, expected, ChainSourceError)]
    if cursor is not None:
        try:
            chain.locate_pin(meta["manifest"], cursor["pin"])
        except ValueError as exc:
            raise ViewPositionError("unknown cursor chain") from exc
        if not 0 <= cursor["offset"] <= meta["end_offset"]:
            raise ViewPositionError("cursor offset out of range")
        marks.append((cursor["offset"], cursor["prefix_sha256"], ViewPositionError))
    prefix = hashlib.sha256()
    stream.seek(0)
    pos, last, saved = 0, b"", None
    for target, digest, failure in sorted(marks, key=lambda mark: mark[0]):
        while pos < target:
            block = stream.read(min(target-pos, 1 << 20))
            if not block:
                raise failure("short prefix")
            prefix.update(block)
            last = block[-1:]
            pos += len(block)
        if (target and last != LF) or prefix.hexdigest() != digest:
            raise failure("prefix mismatch")
        if failure is ViewPositionError:
            saved = prefix.copy()
    return saved


def read_chain_window(path: Path, rows: int, cap: int, cursor=None):
    """Publish a bounded tail or forward delta only after both source checks."""
    if type(rows) is not int or not 1 <= rows <= bridge.MAX_MAX_ROWS:
        raise ChainSourceError("invalid row limit")
    if type(cap) is not int or not 1 <= cap <= bridge.MAX_MAX_BYTES:
        raise ChainSourceError("invalid byte limit")
    with _bound_tail_stream(path) as (token, meta, stream, offset, expected):
        saved = _check_marks(stream, meta, offset, expected, cursor)
        end = meta["end_offset"]
        if cursor is None:
            raw, cut, scanned = _logical_tail(stream, end, rows, cap)
            pos, digest = end, meta["prefix_sha256"]
        else:
            pos = cursor["offset"]
            stream.seek(pos)
            raw, scanned, cut = [], 0, False
            while len(raw) < rows and pos < end:
                line = stream.readline(cap - scanned + 1)
                if len(line) > cap - scanned:
                    if not raw:
                        cut = True
                    break
                if not line.endswith(LF):
                    raise ChainSourceError("incomplete chain record")
                raw.append(line[:-1])
                scanned += len(line)
                pos += len(line)
                saved.update(line)
            digest = saved.hexdigest()
        result = bridge.BridgeLineReadResult(
            bridge.BridgeReadStatus.OK, "rows_available",
            lines=tuple(row.removesuffix(b"\r").decode("utf-8") for row in raw),
            bytes_read=scanned, snapshot_length=end,
            file_identity=meta["active_file_identity"], generation=token, end_offset=pos)
    if cut:
        return _blocked_tail("tail_exceeds_max_bytes"), None
    return result, dict(v=2, offset=pos, pin=meta["head_chain_digest"], prefix_sha256=digest)


def read_pinned_tail(path: Path, rows: int, *, cap: int, legacy_reader):
    try:
        if chain_read_required(path):
            return read_chain_window(path, rows, cap)[0]
        result = legacy_reader(
            path, tail_rows=rows, max_bytes=cap,
            generation_path=path.with_name("events.generation.json"))
        return _blocked_tail() if chain_read_required(path) else result
    except (OSError, ValueError):
        return _blocked_tail()
