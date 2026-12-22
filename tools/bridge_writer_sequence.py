# SPDX-License-Identifier: Apache-2.0
"""Read-only shadow observer for accepted-queue sequence journals.

Standalone dependency for tools/bridge_watermark.py:shadow_sequence_read.
Strictly read-only: provides inspect_sequence and observed_sequence only.
No reserve, confirm, repair, gap filling, or merge/gate authority.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import stat

_GEN_RE = re.compile(r"[0-9a-f]{64}")
_WAL_LEAF_RE = re.compile(r"bridge-wal-v1-([0-9a-f]{32})\.jsonl")
_REPARSE_ATTR = 0x400


def _is_plain_dir(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)


def _read(path: Path) -> bytes:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR
        or info.st_size > 256
    ):
        raise ValueError("unsafe sequence record")
    return path.read_bytes()


def _checksum(raw: bytes) -> bytes:
    return hashlib.sha256(raw).hexdigest().encode("ascii") + b"\n"


def inspect_sequence(folder: Path, generation: str) -> tuple[int, int, set[str]]:
    """Return (accepted_ceiling, contiguous_delivery_frontier, unique_wal_ids).

    Fails closed (raises ValueError) on invalid generation, reparse points,
    wrong genesis, gaps, missing/mismatched checksums, duplicate WAL IDs,
    out-of-order deliveries, or unknown files in folder.
    """
    folder = Path(folder)
    if type(generation) is not str or not _GEN_RE.fullmatch(generation) or folder.name != generation:
        raise ValueError("invalid generation")
    for directory in (folder.parent.parent, folder.parent, folder):
        if not _is_plain_dir(directory):
            raise ValueError("unsafe sequence directory")
    if _read(folder / "genesis") != (generation + "\n").encode("ascii"):
        raise ValueError("wrong genesis")

    names = {p.name for p in folder.iterdir()}
    if "genesis" not in names:
        raise ValueError("missing genesis")
    names.remove("genesis")

    count = sum(name.endswith(".counter") for name in names)
    frontier = 0
    seen: set[str] = set()
    line_re = re.compile(rf"wd-seq-v1\|{generation}\|([0-9]+)\|([0-9a-f]{{32}})\|[0-9a-f]{{64}}\n")

    for number in range(1, count + 1):
        stem = f"{number:019d}"
        counter_name = stem + ".counter"
        accepted_name = stem + ".accepted"
        if counter_name not in names or accepted_name not in names:
            raise ValueError("sequence gap or missing accepted record")
        names.remove(counter_name)
        names.remove(accepted_name)

        raw = _read(folder / accepted_name)
        match = line_re.fullmatch(raw.decode("ascii"))
        if (
            not match
            or match[1] != str(number)
            or match[2] in seen
            or _read(folder / counter_name) != _checksum(raw)
        ):
            raise ValueError("invalid sequence binding")
        seen.add(match[2])

        delivered_name = stem + ".delivered"
        if delivered_name in names:
            names.remove(delivered_name)
            if _read(folder / delivered_name) != raw:
                raise ValueError("unbound delivery")
            if number != frontier + 1:
                raise ValueError("delivery beyond sequence gap")
            frontier = number

    if names:
        raise ValueError("unknown or incomplete sequence state")
    return count, frontier, seen


def observed_sequence(root: Path, generation: str, *, inventory_complete: bool) -> int | None:
    """Return verified contiguous delivered sequence count, or None (HOLD).

    The caller must bracket this scan with fenced snapshots and attest inventory_complete=True
    (absence of unsequenced/legacy ingress). Returns None on any unknown
    inventory, mixed generation, pending/ready/quarantine items, unbound
    markers, sequence gaps, or replayed WAL digest drift.
    """
    if inventory_complete is not True:
        return None
    try:
        if type(generation) is not str or not _GEN_RE.fullmatch(generation):
            return None
        root = Path(root)
        spool = root / "spool"
        if not _is_plain_dir(spool):
            return None
        if {p.name for p in spool.iterdir()} != {"sequence-v1", "accepted-v1"}:
            return None

        seq_root = spool / "sequence-v1"
        if not _is_plain_dir(seq_root):
            return None
        if {p.name for p in seq_root.iterdir()} != {generation}:
            return None

        queue = spool / "accepted-v1"
        expected = {"ready", "pending", "quarantine", "replayed"}
        if not _is_plain_dir(queue) or {p.name for p in queue.iterdir()} != expected:
            return None
        for sub_name in expected:
            sub_path = queue / sub_name
            if not _is_plain_dir(sub_path):
                return None
            if sub_name in {"ready", "pending", "quarantine"} and any(sub_path.iterdir()):
                return None

        folder = seq_root / generation
        count, frontier, seen = inspect_sequence(folder, generation)
        if count != frontier:
            return None

        replayed: dict[str, str] = {}
        for path in (queue / "replayed").iterdir():
            match = _WAL_LEAF_RE.fullmatch(path.name)
            info = path.lstat()
            if (
                not match
                or match[1] not in seen
                or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR
            ):
                return None
            with path.open("rb") as stream:
                sha = hashlib.sha256()
                for block in iter(lambda: stream.read(65536), b""):
                    sha.update(block)
                replayed[match[1]] = sha.hexdigest()

        if replayed:
            for number in range(1, count + 1):
                raw = _read(folder / f"{number:019d}.accepted")
                wal_id, digest = raw.decode("ascii").rstrip("\n").split("|")[3:]
                if wal_id in replayed and replayed.pop(wal_id) != digest:
                    return None
            if replayed:
                return None
        return count
    except (OSError, KeyError, ValueError, TypeError, UnicodeError):
        return None
