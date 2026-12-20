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


def shadow_sequence_read(root, capture, history, *, pin, expected_identity, epoch,
                         minimum_sequence, now_ns, max_age_ns, publication=None,
                         append=None, inspect=None) -> Shadow:
    """Compare the writer journal with independently bound canonical cuts.

    The producer of capture must check actual lease ownership, the queue
    inventory (including legacy writers), and the logical source binding.
    No history scan, WAL replay or repair occurs under these two locks.
    Until all writers are upgraded this remains a shadow measurement only.
    """
    try:
        if publication is None or append is None:
            from tools import bridge_accepted_queue_preflight as queue
            publication = queue._bridge_queue_publication_lease
            append = queue._bridge_append_mutex_lease
        if inspect is None:
            from tools.bridge_writer_sequence import observed_sequence as inspect
    except ImportError:
        return Shadow()

    def short_cut():
        with publication(), append():
            cut = capture()
            if (type(cut) is not Snapshot or type(pin) is not str
                    or not re.fullmatch("[0-9a-f]{64}", pin)
                    or cut.generation != pin or cut.unknown or cut.pending or cut.ready
                    or cut.accepted != cut.delivered):
                raise ValueError("unverified inventory")
            return cut

    def fenced():
        # Inspect the potentially large archive outside BOTH writer locks.
        # Contiguous, generation-scoped counters cannot advance and revert.
        # Bind the scan at both ends even for the final post-history cut.
        first = short_cut()
        directory = root / "spool" / "sequence-v1"
        if {item.name for item in directory.iterdir()} != {pin}:
            raise ValueError("mixed ingress generations")
        frontier = inspect(root, pin, inventory_complete=True)
        if not _number(frontier) or frontier != first.accepted:
            raise ValueError("journal mismatch")
        last = short_cut()
        if (first != last or not all(_number(v) for v in (
                first.accepted, first.delivered, first.ready, first.pending, first.unknown,
                first.epoch, first.eof, first.heartbeat_ns))):
            raise ValueError("unstable journal cut")
        return last

    return shadow_read(fenced, history, pin=pin, expected_identity=expected_identity,
                       epoch=epoch, minimum_sequence=minimum_sequence,
                       now_ns=now_ns, max_age_ns=max_age_ns)
