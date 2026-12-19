"""Read one sealed Bridge split under an independently approved global cursor.

Private, unscreened bytes. No discovery, authority, side effects or activation.
Callers must supply the approved paths, cursor and digest and discard results
unless the context exits successfully. Checks at discrete points do not
establish continuous identity against same-user changes between observations.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import os
from pathlib import Path
import re

from tools import wd_mind_absent_generation_prefix_readonly as prefix
from waggledance.core import bridge_log_reader as bridge

_TOKEN = re.compile(r"wd-history-v1-([1-9][0-9]*)-([1-9][0-9]*)-([0-9a-f]{64})")


def _leaf(path):
    prefix._plain(path, directory=False)
    info = path.lstat()
    if info.st_nlink != 1:
        raise ValueError("history_link")
    return info


def _check_file(path, stream, identity, minimum, *, sealed):
    info = _leaf(path)
    opened = os.fstat(stream.fileno())
    if (not opened.st_ino or not os.path.samestat(info, opened)
            or bridge._file_identity(stream) != identity
            or opened.st_size < minimum or (sealed and opened.st_size != minimum)):
        raise ValueError("history_changed")
    return opened.st_size


class _History:
    """Absolute byte offsets. One allowance covers both files and both checks."""

    def __init__(self, archive, active, cut, end, budget):
        self._archive = archive
        self._active = active
        self._cut = cut
        self._end = end
        self._budget = budget
        self._pos = 0

    def tell(self):
        return self._pos

    def seek(self, offset):
        if type(offset) is not int or not 0 <= offset <= self._end:
            raise ValueError("history_offset")
        self._pos = offset
        return offset

    def _part(self, size, line):
        if type(size) is not int or size < 0:
            raise ValueError("history_length")
        if not size or self._pos == self._end:
            return b""
        if self._pos < self._cut:
            stream, relative, limit = self._archive, self._pos, min(self._cut, self._end)
        else:
            stream, relative, limit = self._active, self._pos - self._cut, self._end
        stream.seek(relative)
        count = min(size, limit - self._pos)
        data = prefix._budgeted_read(stream, count, self._budget, line=line)
        if len(data) != count and not (line and data.endswith(b"\n")):
            raise ValueError("history_short_read")
        self._pos += len(data)
        return data

    def read(self, size):
        first = self._part(size, False)
        if len(first) < size and self._pos == self._cut:
            return first + self._part(size - len(first), False)
        return first

    def readline(self, size):
        # Both the archive and the approved global prefix end on LF.
        return self._part(size, True)

    def verify(self, sealed_size, original_digest, end, expected):
        self.seek(0)
        digest = hashlib.sha256()
        for boundary in sorted({self._cut, sealed_size, end}):
            while self._pos < boundary:
                data = self.read(min(prefix.CHUNK_BYTES, boundary - self._pos))
                digest.update(data)
                if self._pos == boundary and not data.endswith(b"\n"):
                    raise ValueError("history_row")
            if boundary == sealed_size and not hmac.compare_digest(digest.hexdigest(), original_digest):
                raise ValueError("history_original")
            if boundary == end and not hmac.compare_digest(digest.hexdigest(), expected):
                raise ValueError("history_prefix")
        self.seek(0)


@contextmanager
def _parts(source_path, generation_path, end_cursor, expected_prefix_sha256):
    """Check both identities and the sidecar before and after each operation."""
    source, marker = Path(source_path), Path(generation_path)
    if (source.name != "events.jsonl" or marker != source.with_name("events.generation.json")
            or type(end_cursor) is not bridge.BridgeCursor or type(end_cursor.offset) is not int
            or type(end_cursor.file_identity) is not str
            or type(end_cursor.generation) is not str or len(end_cursor.generation) > 128
            or type(expected_prefix_sha256) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", expected_prefix_sha256)):
        raise ValueError("history_binding")
    match = _TOKEN.fullmatch(end_cursor.generation)
    if not match:
        raise ValueError("history_generation")
    cut, size, digest = int(match[1]), int(match[2]), match[3]
    if cut >= size or end_cursor.offset <= 0:
        raise ValueError("history_bounds")
    archive = source.parent / "archive" / f"{digest}.jsonl"
    initial = _leaf(archive)
    _leaf(source)
    _leaf(marker)
    with bridge._open_log(archive) as sealed, bridge._open_log(source) as active:
        identity = bridge._file_identity(sealed)
        extent = max(end_cursor.offset, size)
        minimum = extent - cut

        def fence():
            nonlocal minimum
            _leaf(marker)
            try:
                generation = bridge._read_generation(marker)
            except bridge._GenerationError:
                raise ValueError("history_generation") from None
            if generation != end_cursor.generation:
                raise ValueError("history_generation")
            _check_file(archive, sealed, identity, cut, sealed=True)
            after = os.fstat(sealed.fileno())
            if not os.path.samestat(initial, after) or initial.st_mtime_ns != after.st_mtime_ns:
                raise ValueError("history_archive")
            minimum = _check_file(source, active, end_cursor.file_identity, minimum, sealed=False)

        fence()
        yield sealed, active, cut, size, digest, extent, fence
        fence()


def check_history(source_path, generation_path, end_cursor, expected_prefix_sha256):
    """Metadata fence only. Reading any rows still requires open_history."""
    with _parts(source_path, generation_path, end_cursor, expected_prefix_sha256):
        pass


def open_history(source_path, generation_path, end_cursor, expected_prefix_sha256, *, source_budget=None):
    """Return a context for bounded reads. Charge source reads here only."""
    parts = _parts(source_path, generation_path, end_cursor, expected_prefix_sha256)
    return _verified_history(parts, end_cursor, expected_prefix_sha256, source_budget)


@contextmanager
def _verified_history(parts, end_cursor, expected_prefix_sha256, source_budget):
    with parts as (sealed, active, cut, size, digest, extent, fence):
        # A re-approved historical cursor may precede the cut. Only the
        # verifier reads through the original seal, never the exposed stream.
        verifier = _History(sealed, active, cut, extent, source_budget)
        verifier.verify(size, digest, end_cursor.offset, expected_prefix_sha256)
        fence()
        yield _History(sealed, active, cut, end_cursor.offset, source_budget)
        fence()
        verifier.verify(size, digest, end_cursor.offset, expected_prefix_sha256)
