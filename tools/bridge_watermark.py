"""Shadow-only accepted queue accounting. Never issues a merge authorization.

The caller supplies snapshots taken under the same producer publication fence,
with the canonical append fence nested inside, and a verified history reader.
EOF and prefix digest cover *logical* bytes, including every sealed segment.
Counters are per generation. Unsequenced ingress must count as unknown.
Do not reset, synthesize or skip missing sequence numbers after a crash.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Callable, Iterable


def _number(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**63


@dataclass(frozen=True)
class Sequence:
    accepted: int
    delivered: int
    ahead: tuple[int, ...] = ()

    def __post_init__(self):
        if not (_number(self.accepted) and _number(self.delivered)
                and self.delivered <= self.accepted and type(self.ahead) is tuple):
            raise ValueError("invalid accepted queue sequence")
        previous = self.delivered + 1
        for seq in self.ahead:
            if not _number(seq) or not previous < seq <= self.accepted:
                raise ValueError("noncanonical delivery frontier")
            previous = seq

    def reserve(self) -> Sequence:
        return Sequence(self.accepted + 1, self.delivered, self.ahead)

    def confirm(self, seq: int) -> Sequence:
        """Only after proving this exact ingress was durably appended."""
        if not _number(seq) or not self.delivered < seq <= self.accepted or seq in self.ahead:
            raise ValueError("unexpected delivery")
        frontier = self.delivered
        ahead = set(self.ahead)
        ahead.add(seq)
        while frontier + 1 in ahead:
            frontier += 1
            ahead.remove(frontier)
        return Sequence(self.accepted, frontier, tuple(sorted(ahead)))


@dataclass(frozen=True)
class Snapshot:
    generation: str
    identity: str
    eof: int
    prefix_sha256: str
    accepted: int
    delivered: int
    epoch: int
    ready: int
    pending: int
    unknown: int
    heartbeat_ns: int


@dataclass(frozen=True)
class Shadow:
    observed: bool = False
    sequence: int | None = None
    eof: int | None = None
    digest: str | None = None
    authorized: bool = field(default=False, init=False)


def shadow_read(capture: Callable[[], Snapshot],
                history: Callable[[Snapshot], Iterable[bytes]], *,
                pin: str, expected_identity: str, epoch: int,
                minimum_sequence: int, now_ns: Callable[[], int],
                max_age_ns: int) -> Shadow:
    """Compare two consistent cuts bracketing the exact bytes scanned.

    A shadow observation cannot authorize a task. Existing task-specific veto
    and exact-head review checks remain mandatory, even on a matching cut.
    The heartbeat is only a freshness test and may advance within one epoch.
    """
    def cut():
        s = capture()
        now = now_ns()
        if type(s) is not Snapshot or not all(_number(n) for n in (
            s.eof, s.accepted, s.delivered, s.epoch, s.ready, s.pending,
            s.unknown, s.heartbeat_ns, now, max_age_ns, epoch, minimum_sequence
        )):
            raise ValueError("invalid watermark input")
        if not all(type(v) is str and v for v in (
            pin, expected_identity, s.identity, s.generation, s.prefix_sha256
        )):
            raise ValueError("unbound watermark")
        if (s.generation != pin or s.identity != expected_identity or not epoch
                or s.epoch != epoch or not s.eof or not max_age_ns or not s.heartbeat_ns
                or not 0 <= now - s.heartbeat_ns <= max_age_ns
                or s.ready or s.pending or s.unknown or s.accepted != s.delivered
                or s.accepted < minimum_sequence
                or not re.fullmatch("[0-9a-f]{64}", s.prefix_sha256)):
            raise ValueError("pending")
        key = (s.generation, s.identity, s.eof, s.prefix_sha256, s.accepted, s.epoch)
        return s, key, now

    try:
        before, key, started = cut()
        digest = hashlib.sha256()
        total = 0
        terminated = False
        for chunk in history(before):
            if type(chunk) is not bytes or not chunk or total + len(chunk) > before.eof:
                return Shadow()
            total += len(chunk)
            digest.update(chunk)
            terminated = chunk.endswith(b"\n")
        if total != before.eof or not terminated or digest.hexdigest() != before.prefix_sha256:
            return Shadow()
        after, final_key, ended = cut()
        if key != final_key or started > ended or before.heartbeat_ns > after.heartbeat_ns:
            return Shadow()
        encoded = json.dumps(["wd.shadow-cut.v1", *key], separators=(",", ":")).encode("ascii")
        return Shadow(True, before.accepted, total, hashlib.sha256(encoded).hexdigest())
    except (OSError, ValueError, RuntimeError, TypeError, OverflowError, StopIteration):
        return Shadow()
