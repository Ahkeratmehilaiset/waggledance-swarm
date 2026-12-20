#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Standalone opt-in shadow mirror and reporter for non-decision lane liveness.

Separates high-frequency per-lane liveness traffic (heartbeats, liveness states,
consumer polling ticks, and pure lane-idle/active status) from canonical bridge
decision history without activating any live runtime hook or touching canonical
bridge namespaces.

Safety & fail-closed invariants:
  1. Explicit opt-in only: every mirror/audit operation requires ``opt_in=True``
     (``--opt-in-shadow`` on CLI). No environment variable enables or configures
     this module.
  2. Live-namespace isolation: ``shadow_dir`` must be a local absolute path
     outside ``.agent-bridge``, ``wd-reboot-bundles``, ``shared``, ``spool``,
     ``work_queue``, ``claims``, ``heartbeats``, and ``accepted-v1``, must not
     traverse symlinks/reparse points, and must not contain canonical bridge
     artifacts (``events.jsonl``, ``events.chain.json``, etc.).
  3. Zero authority: every mirrored per-lane record and every report carries
     ``authority="none"``, ``decision_authority=False``, and ``shadow_only=True``.
     Claim-lease protection remains exclusively in ``ClaimLeaseHeartbeat.ps1``.
  4. Strict non-decision filtering: refuses decisions/gate verdicts, requests
     and addressed traffic, ACKs and reply bindings, held work / claims /
     scoped paths / task-bound rows, and any unknown or mixed envelope/payload
     fields or mixed prose tokens.
  5. Lane / generation / freshness gating: gates both mirroring and read-only
     reporting on enrolled fleet lane IDs (plus optional expected writer lane
     and UUID map), exact bundle/runtime generation match, monotonic per-lane
     timestamps/sequences, clock-skew bounds, and capped TTL freshness.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat as stat_module
import sys
import time
from typing import Any, Iterable, Mapping, Sequence
import uuid

if os.name == "nt":
    import msvcrt
else:
    import fcntl

LANE_RECORD_SCHEMA = "wd.bridge-heartbeat-shadow-lane.v1"
REPORT_SCHEMA = "wd.bridge-heartbeat-shadow-report.v1"
AUDIT_SCHEMA = "wd.bridge-heartbeat-shadow-audit.v1"
PAYLOAD_SCHEMA = "wd.bridge-liveness-payload.v1"
INTEGRATION_PLAN_SCHEMA = "wd.bridge-heartbeat-shadow-integration-plan.v1"
DESCRIPTION = "Standalone opt-in shadow mirror and reporter for non-decision lane liveness."

# Enrolled active + on-demand fleet lanes (matches BridgeRoster.ps1; legacy
# shared aliases such as 'codex', 'claude', 'operator', 'system' are excluded).
DEFAULT_ALLOWED_LANES: tuple[str, ...] = (
    "codex-lead-1",
    "codex-tools-1",
    "claude-rco-1",
    "claude-rco-2",
    "claude-rco-3",
    "fable-5",
    "gemini-build-1",
    "grok-build-1",
    "grok-scout-1",
)

DEFAULT_TTL_SECONDS = 180
MAX_TTL_SECONDS = 900
MAX_FUTURE_SKEW_SECONDS = 60
MAX_JSON_DEPTH = 8
MAX_EVENT_BYTES = 16 * 1024
MAX_SIDECAR_BYTES = 16 * 1024
MAX_AUDIT_LINES = 250_000
MAX_AUDIT_BYTES = 512 * 1024 * 1024
MAX_MESSAGE_CHARS = 160
MAX_SAFE_INTEGER = 9_007_199_254_740_991
DEFAULT_LOCK_TIMEOUT_MS = 3000

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

AGENT_ID_RE = re.compile(r"[a-z][a-z0-9_-]{1,32}\Z")
UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
SESSION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
CAPABILITY_RE = re.compile(r"[a-z][a-z0-9_.:-]{1,64}\Z")
GENERATION_RE = re.compile(r"(?:[0-9a-f]{40}|wd-[a-z0-9][a-z0-9._-]{2,120})\Z")
WINDOWS_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/]")
TIMESTAMP_RE = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})\Z"
)

# Split canary literals so source diffs never carry raw canary tokens.
_CANARY_MARKERS: tuple[str, ...] = (
    ("PRIVATE" + "_MARKER").lower(),
    ("_DO" + "_NOT" + "_LEAK").lower(),
)

# Closed mapping: (event.type, event.status) -> canonical non-decision lane state.
ALLOWED_LIVENESS_STATES: dict[str, dict[str, str]] = {
    "heartbeat": {
        "active": "active",
        "idle": "idle",
        "ok": "active",
    },
    "liveness": {
        "active": "active",
        "sleeping": "sleeping",
        "idle": "idle",
    },
    "consumer_tick": {
        "active": "polling",
        "idle": "idle",
        "ok": "polling",
        "tick": "polling",
        "polling": "polling",
    },
    "status": {
        "active": "active",
        "idle": "idle",
        "sleeping": "sleeping",
        "polling": "polling",
        "monitoring": "polling",
        "ready_for_work": "idle",
    },
}

ALLOWED_WATCHER_STATES = frozenset(
    {"listening", "sleeping", "polling", "draining_idle"}
)

ALLOWED_ENVELOPE_KEYS = frozenset(
    {
        "ts_utc",
        "agent",
        "type",
        "task_id",
        "status",
        "severity",
        "to",
        "message",
        "paths",
        "write_scope",
        "run_id",
        "role",
        "agent_uuid",
        "session_id",
        "capabilities",
        "pid",
        "cwd",
        "payload",
        "request_id",
        "in_reply_to_request_id",
        "request_digest",
        "in_reply_to_request_digest",
        "in_reply_to_requester",
        "expected_responders",
    }
)
_CANONICAL_ENVELOPE_CASE = {key.casefold(): key for key in ALLOWED_ENVELOPE_KEYS}

ALLOWED_LIVENESS_PAYLOAD_KEYS = frozenset(
    {
        "schema",
        "generation",
        "ttl_seconds",
        "sequence",
        "poll_interval_seconds",
        "watcher_state",
    }
)
_CANONICAL_PAYLOAD_CASE = {
    key.casefold(): key for key in ALLOWED_LIVENESS_PAYLOAD_KEYS
}

LANE_RECORD_KEYS = frozenset(
    {
        "schema",
        "authority",
        "decision_authority",
        "shadow_only",
        "lane",
        "generation",
        "canonical_state",
        "event_type",
        "event_status",
        "ts_utc",
        "instant_utc",
        "mirrored_at_utc",
        "ttl_seconds",
        "sequence",
        "poll_interval_seconds",
        "watcher_state",
        "session_id",
        "agent_uuid",
        "role",
        "summary",
        "event_sha256",
    }
)

DECISION_EVENT_TYPES = frozenset(
    {
        "decision",
        "finding",
        "blocked",
        "rco_review",
        "test",
        "done",
        "handoff",
        "triage_disposition",
    }
)

DECISION_STATUSES = frozenset(
    {
        "rco_pass",
        "build_consensus_pass",
        "no_changes_requested",
        "operator_sign",
        "changes_requested",
        "changes_requested_resolved",
        "changes_requested_cleared",
        "changes_requested_retracted",
        "changes_requested_withdrawn",
        "block_retracted",
        "finding",
        "finding_retracted",
        "finding_withdrawn",
        "rco_finding_retracted",
        "rco_finding_withdrawn",
        "veto",
        "blocked",
        "autonomous_merge_receipt",
        "merged",
        "merged_observed",
        "merged_with_magma_receipt",
        "approved",
        "pass",
        "fail",
        "failed",
        "pushed",
        "fix-pushed",
        "fix-branch-pushed",
        "done",
        "retracted",
        "withdrawn",
    }
)

DECISION_PAYLOAD_KEYS = frozenset(
    {
        "decision_status",
        "head_sha",
        "exact_head",
        "head",
        "pr",
        "pr_number",
        "pr_head_sha",
        "reviewed_head_sha",
        "target_head_sha",
        "verdict",
        "approvals",
        "blocking",
        "veto",
        "supersedes_event_id",
        "result",
        "result_validation",
        "execution_evidence",
    }
)

REQUEST_STATUSES = frozenset(
    {
        "request",
        "requested",
        "open",
        "proposal",
        "ready",
        "ready_for_implementation",
        "handoff_ready",
        "rco_requested",
        "review_requested",
    }
)

ACK_OR_REPLY_STATUSES = frozenset(
    {
        "acknowledged",
        "received",
        "seen",
        "ack",
        "acked",
        "answered",
        "answered_plus_reminder",
        "answered_after_recovery",
    }
)

HELD_WORK_EVENT_TYPES = frozenset({"claim", "release", "intent"})

HELD_WORK_STATUSES = frozenset(
    {
        "hold",
        "held",
        "claimed",
        "working",
        "in_progress",
        "running",
        "processing",
        "started",
        "pending",
        "queued",
        "queued_for_processing",
        "queue_accepted",
        "accepted",
        "accepted_for_processing",
        "waiting_for_result",
    }
)

HELD_WORK_PAYLOAD_KEYS = frozenset(
    {
        "held_work",
        "active_claims",
        "active_claim_count",
        "claim_id",
        "claimed_paths",
        "write_scope",
        "paths",
        "lease_seconds",
        "claim_lease_expires_utc",
        "task_id",
    }
)

# Reject free-text smuggling of PR verdicts, requests, ACKs, or held work inside
# the short human summary of an otherwise valid liveness envelope.
MIXED_MESSAGE_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:"
    r"pr\s*#?[0-9]+|"
    r"#[0-9]{3,6}|"
    r"rco[_-]?pass|"
    r"build[_-]?consensus|"
    r"changes[_-]?requested|"
    r"operator[_-]?sign|"
    r"veto|verdict|approved|merged|pushed|"
    r"blocked|finding|"
    r"hold|held|claim|claimed|write_scope|"
    r"request_id|in_reply_to|wake_request|"
    r"ack|acked|acknowledged|answered"
    r")(?:[^A-Za-z0-9_]|$)",
    re.IGNORECASE,
)

FORBIDDEN_PATH_SEGMENTS = frozenset({".agent-bridge", "wd-reboot-bundles"})
FORBIDDEN_SHADOW_LEAF_NAMES = frozenset(
    {
        "shared",
        "spool",
        "work_queue",
        "claims",
        "heartbeats",
        "accepted-v1",
        "ready",
        "pending",
        "replayed",
    }
)
FORBIDDEN_CANONICAL_ENTRIES = frozenset(
    {
        "events.jsonl",
        "events.chain.json",
        "events.generation.json",
        "archive",
        "shared",
        "spool",
        "work_queue",
        "claims",
        "accepted-v1",
    }
)


class HeartbeatShadowError(ValueError):
    """Base fail-closed error for the standalone heartbeat shadow module."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ShadowNotOptedInError(HeartbeatShadowError):
    """Raised when a mirror or stream-audit operation lacks explicit opt-in."""


class ShadowNamespaceError(HeartbeatShadowError):
    """Raised when shadow_dir is invalid, unsafe, or overlaps a live namespace."""


class _SidecarSkip(Exception):
    """Internal marker carrying a deterministic sidecar refusal code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise HeartbeatShadowError("invalid_cli_arguments")


@dataclass(frozen=True)
class CandidateClassification:
    admitted: bool
    reason: str
    normalized: dict[str, Any] | None = None


@dataclass(frozen=True)
class MirrorOutcome:
    mirrored: bool
    status: str
    reason: str
    lane: str
    lane_path: Path | None = None
    event_sha256: str = ""


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    folded_seen: set[str] = set()
    for key, value in pairs:
        if type(key) is not str:
            raise ValueError("non_string_key")
        folded = key.casefold()
        if key in out or folded in folded_seen:
            raise ValueError("duplicate_key")
        folded_seen.add(folded)
        out[key] = value
    return out


def _reject_constant(value: str) -> Any:
    raise ValueError("non_finite_constant")


def _check_json_text_depth(text: str, limit: int = MAX_JSON_DEPTH) -> bool:
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > limit:
                return False
        elif ch in "]}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_string


def _check_value_tree(value: Any, depth: int = 0) -> bool:
    if depth > MAX_JSON_DEPTH:
        return False
    if value is None or type(value) is bool:
        return True
    if type(value) is int:
        return -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is str:
        lower = value.lower()
        if any(marker in lower for marker in _CANARY_MARKERS):
            return False
        return "\0" not in value
    if type(value) is list:
        return all(_check_value_tree(item, depth + 1) for item in value)
    if type(value) is dict:
        for k, v in value.items():
            if type(k) is not str or "\0" in k:
                return False
            lower_k = k.lower()
            if any(marker in lower_k for marker in _CANARY_MARKERS):
                return False
            if not _check_value_tree(v, depth + 1):
                return False
        return True
    return False


def _contains_canary(value: Any) -> bool:
    if type(value) is str:
        lower = value.lower()
        return any(marker in lower for marker in _CANARY_MARKERS)
    if type(value) is list:
        return any(_contains_canary(item) for item in value)
    if type(value) is dict:
        return any(
            (type(k) is str and _contains_canary(k)) or _contains_canary(v)
            for k, v in value.items()
        )
    return False


def _utc_parts(value: Any) -> tuple[datetime, str] | None:
    if type(value) is not str or len(value) > 40:
        return None
    match = TIMESTAMP_RE.match(value)
    if match is None:
        return None
    base, fraction, zone = match.groups()
    offset = timedelta(0)
    if zone != "Z":
        hours, minutes = int(zone[1:3]), int(zone[4:6])
        if hours > 23 or minutes > 59:
            return None
        offset = timedelta(hours=hours, minutes=minutes) * (
            -1 if zone[0] == "-" else 1
        )
    try:
        whole = datetime.fromisoformat(base) - offset
    except (ValueError, OverflowError):
        return None
    return whole.replace(tzinfo=timezone.utc), fraction or ""


def parse_utc(value: Any) -> datetime | None:
    """Strict ASCII ISO-8601 UTC parser preserving microseconds for arithmetic."""
    parts = _utc_parts(value)
    if parts is None:
        return None
    whole, fraction = parts
    try:
        return whole + timedelta(microseconds=int((fraction + "000000")[:6]))
    except OverflowError:
        return None


def instant_token(value: Any) -> str | None:
    """Canonical 9-digit nanosecond UTC instant string for exact ordering."""
    parts = _utc_parts(value)
    if parts is None or parse_utc(value) is None:
        return None
    whole, fraction = parts
    return (
        f"{whole.year:04d}-{whole.month:02d}-{whole.day:02d}T"
        f"{whole.hour:02d}:{whole.minute:02d}:{whole.second:02d}."
        f"{fraction.ljust(9, '0')}Z"
    )


def _coerce_now_utc(now_utc: datetime | str | None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if isinstance(now_utc, datetime):
        if now_utc.tzinfo is None or now_utc.utcoffset() is None:
            raise HeartbeatShadowError("now_utc_requires_timezone")
        return now_utc.astimezone(timezone.utc)
    if type(now_utc) is str:
        parsed = parse_utc(now_utc)
        if parsed is None:
            raise HeartbeatShadowError("now_utc_invalid")
        return parsed
    raise HeartbeatShadowError("now_utc_invalid")


def _is_local_absolute(raw: str) -> bool:
    if not raw or "\0" in raw:
        return False
    if os.name == "nt":
        if raw.startswith("\\\\"):
            return False
        return WINDOWS_DRIVE_PATH_RE.match(raw) is not None
    return raw.startswith("/") and not raw.startswith("//")


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat_module.S_ISLNK(st.st_mode):
        return True
    attrs = st.st_file_attributes if hasattr(st, "st_file_attributes") else 0
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def validate_shadow_dir(
    shadow_dir: Path | str,
    *,
    forbidden_paths: Sequence[Path | str] = (),
) -> Path:
    """Fail-closed validation proving shadow_dir is an isolated local shadow path."""
    raw = str(shadow_dir) if isinstance(shadow_dir, (Path, str)) else ""
    if not _is_local_absolute(raw):
        raise ShadowNamespaceError("shadow_dir_not_local_absolute")
    candidate = Path(raw)

    # Check every existing ancestor and the target itself for symlinks/reparse
    # points BEFORE resolving, so a junction into .agent-bridge cannot hide.
    probe = candidate
    chain: list[Path] = []
    while True:
        chain.append(probe)
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    for item in reversed(chain):
        if item.exists() or _is_reparse_or_symlink(item):
            if _is_reparse_or_symlink(item):
                raise ShadowNamespaceError("shadow_dir_reparse_or_symlink")

    resolved = candidate.resolve(strict=False)
    for path_view in (candidate, resolved):
        parts_lower = [part.lower() for part in path_view.parts if part]
        if any(seg in FORBIDDEN_PATH_SEGMENTS for seg in parts_lower):
            raise ShadowNamespaceError("shadow_dir_inside_live_namespace")
        if path_view.name.lower() in FORBIDDEN_SHADOW_LEAF_NAMES:
            raise ShadowNamespaceError("shadow_dir_reserved_bridge_leaf")
        if FORBIDDEN_SHADOW_LEAF_NAMES.intersection(parts_lower[:-1]):
            raise ShadowNamespaceError("shadow_dir_reserved_bridge_ancestor")

    for raw_forbidden in forbidden_paths:
        f_path = Path(str(raw_forbidden)).resolve(strict=False)
        if (
            resolved == f_path
            or resolved.is_relative_to(f_path)
            or f_path.is_relative_to(resolved)
        ):
            raise ShadowNamespaceError("shadow_dir_overlaps_forbidden_path")

    if resolved.exists():
        try:
            st = os.lstat(resolved)
        except OSError as exc:
            raise ShadowNamespaceError("shadow_dir_unreadable") from exc
        if _is_reparse_or_symlink(resolved) or not stat_module.S_ISDIR(st.st_mode):
            raise ShadowNamespaceError("shadow_dir_not_directory")
        try:
            existing_names = {entry.name.lower() for entry in os.scandir(resolved)}
        except OSError as exc:
            raise ShadowNamespaceError("shadow_dir_unreadable") from exc
        if existing_names & FORBIDDEN_CANONICAL_ENTRIES:
            raise ShadowNamespaceError("shadow_dir_contains_canonical_artifacts")
        lanes_dir = resolved / "lanes"
        if lanes_dir.exists() or _is_reparse_or_symlink(lanes_dir):
            if _is_reparse_or_symlink(lanes_dir) or not lanes_dir.is_dir():
                raise ShadowNamespaceError("shadow_lanes_dir_invalid")

    return resolved


def _is_single_line_printable(text: str, *, max_len: int) -> bool:
    if len(text) > max_len or "\r" in text or "\n" in text or "\0" in text:
        return False
    return text == "" or text.isprintable()


def _is_synthetic_liveness_task_id(agent: str, task_id: str) -> bool:
    if task_id == "":
        return True
    pattern = (
        rf"{re.escape(agent)}-"
        r"(?:heartbeat|liveness|consumer_tick|status)-"
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z"
    )
    return re.match(pattern, task_id) is not None


def _validate_allowed_lanes(allowed_lanes: Sequence[str]) -> tuple[str, ...]:
    if not allowed_lanes:
        raise HeartbeatShadowError("allowed_lanes_empty")
    normalized: list[str] = []
    seen: set[str] = set()
    for lane in allowed_lanes:
        if type(lane) is not str or not AGENT_ID_RE.match(lane):
            raise HeartbeatShadowError("allowed_lane_invalid")
        if lane not in seen:
            seen.add(lane)
            normalized.append(lane)
    return tuple(normalized)


def parse_event_json_line(line: str | bytes) -> CandidateClassification | dict[str, Any]:
    """Parse one raw JSON line strictly before structural classification."""
    if isinstance(line, bytes):
        if len(line) > MAX_EVENT_BYTES:
            return CandidateClassification(False, "event_oversized")
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            return CandidateClassification(False, "event_not_utf8")
    elif type(line) is str:
        if len(line.encode("utf-8", errors="replace")) > MAX_EVENT_BYTES:
            return CandidateClassification(False, "event_oversized")
        text = line
    else:
        return CandidateClassification(False, "envelope_not_object")

    stripped = text.strip()
    if not stripped or not stripped.startswith("{"):
        return CandidateClassification(False, "envelope_not_json_object")
    if not _check_json_text_depth(stripped, MAX_JSON_DEPTH):
        return CandidateClassification(False, "envelope_too_deep_or_malformed")
    try:
        parsed = json.loads(
            stripped,
            object_pairs_hook=_unique_object_pairs,
            parse_constant=_reject_constant,
        )
    except ValueError as exc:
        code = str(exc)
        if code in {"duplicate_key", "non_string_key", "non_finite_constant"}:
            return CandidateClassification(False, f"envelope_{code}")
        return CandidateClassification(False, "envelope_invalid_json")
    if type(parsed) is not dict:
        return CandidateClassification(False, "envelope_not_object")
    return parsed


def classify_shadow_candidate(
    event: Any,
    *,
    allowed_lanes: Sequence[str] = DEFAULT_ALLOWED_LANES,
    expected_lane: str | None = None,
    expected_generation: str | None = None,
    writer_generation: str | None = None,
    expected_lane_uuids: Mapping[str, str] | None = None,
    now_utc: datetime | str | None = None,
    max_age_seconds: int = DEFAULT_TTL_SECONDS,
    require_fresh: bool = False,
    caller_holds_work: bool = False,
) -> CandidateClassification:
    """Classify one event for the non-decision liveness shadow plane (fail-closed)."""
    lanes = _validate_allowed_lanes(allowed_lanes)
    if expected_lane is not None and (
        type(expected_lane) is not str or not AGENT_ID_RE.match(expected_lane)
    ):
        raise HeartbeatShadowError("expected_lane_invalid")
    if expected_generation is not None and (
        type(expected_generation) is not str
        or not GENERATION_RE.match(expected_generation)
    ):
        raise HeartbeatShadowError("expected_generation_invalid")
    if writer_generation is not None and (
        type(writer_generation) is not str
        or not GENERATION_RE.match(writer_generation)
    ):
        raise HeartbeatShadowError("writer_generation_invalid")
    if type(max_age_seconds) is not int or max_age_seconds <= 0:
        raise HeartbeatShadowError("max_age_seconds_invalid")

    if type(event) is not dict:
        return CandidateClassification(False, "envelope_not_object")
    if _contains_canary(event):
        return CandidateClassification(False, "private_marker_refused")
    if not _check_value_tree(event):
        return CandidateClassification(False, "envelope_value_invalid")

    seen_folded: set[str] = set()
    for key in event:
        if type(key) is not str:
            return CandidateClassification(False, "envelope_non_string_key")
        folded = key.casefold()
        if folded in seen_folded:
            return CandidateClassification(False, "envelope_duplicate_key")
        seen_folded.add(folded)
        if folded in _CANONICAL_ENVELOPE_CASE:
            if key != _CANONICAL_ENVELOPE_CASE[folded]:
                return CandidateClassification(False, "envelope_case_mismatch")
        else:
            return CandidateClassification(False, "unknown_or_mixed_envelope_key")

    for req_key in ("ts_utc", "agent", "type", "status"):
        if req_key not in event or type(event[req_key]) is not str:
            return CandidateClassification(False, "envelope_missing_required_field")

    for str_key in (
        "task_id",
        "severity",
        "to",
        "message",
        "run_id",
        "role",
        "agent_uuid",
        "session_id",
        "cwd",
    ):
        if str_key in event and type(event[str_key]) is not str:
            return CandidateClassification(False, "envelope_field_type_invalid")
        val = event.get(str_key, "")
        if not _is_single_line_printable(val, max_len=1024):
            return CandidateClassification(False, "envelope_field_characters_invalid")

    for list_key in ("paths", "write_scope", "capabilities"):
        if list_key in event:
            items = event[list_key]
            if type(items) is not list or any(
                type(item) is not str or not _is_single_line_printable(item, max_len=512)
                for item in items
            ):
                return CandidateClassification(False, "envelope_list_field_invalid")

    if "pid" in event:
        pid = event["pid"]
        if type(pid) is not int or pid <= 0:
            return CandidateClassification(False, "envelope_pid_invalid")

    ts_raw = event["ts_utc"]
    agent = event["agent"]
    event_type = event["type"]
    status = event["status"]
    status_lower = status.lower()
    task_id = event.get("task_id", "")
    severity = event.get("severity", "")
    to_field = event.get("to", "")
    message = event.get("message", "")
    paths = event.get("paths", [])
    write_scope = event.get("write_scope", [])
    role = event.get("role", "")
    agent_uuid = event.get("agent_uuid", "")
    session_id = event.get("session_id", "")
    capabilities = event.get("capabilities", [])
    payload = event.get("payload", {})

    if not _is_single_line_printable(event_type, max_len=64) or not event_type.strip():
        return CandidateClassification(False, "envelope_type_invalid")
    if not _is_single_line_printable(status, max_len=128) or not status.strip():
        return CandidateClassification(False, "envelope_status_invalid")

    payload_dict = payload if type(payload) is dict else None
    payload_keys_folded = (
        {str(k).casefold(): k for k in payload_dict if type(k) is str}
        if payload_dict is not None
        else {}
    )

    # 1. Refuse decisions, reviews, test outcomes, handoffs, and gate verdicts.
    if event_type in DECISION_EVENT_TYPES or status_lower in DECISION_STATUSES:
        return CandidateClassification(False, "decision_event_refused")
    if any(k in payload_keys_folded for k in DECISION_PAYLOAD_KEYS):
        return CandidateClassification(False, "decision_event_refused")

    # 2. Refuse ACKs and reply-bound traffic before generic request checks so
    # an ACK never misclassifies as a request or liveness beat.
    if status_lower in ACK_OR_REPLY_STATUSES:
        return CandidateClassification(False, "ack_or_reply_refused")
    for reply_key in (
        "in_reply_to_request_id",
        "in_reply_to_request_digest",
        "in_reply_to_requester",
    ):
        if event.get(reply_key) not in (None, ""):
            return CandidateClassification(False, "ack_or_reply_refused")
        if reply_key in payload_keys_folded:
            return CandidateClassification(False, "ack_or_reply_refused")

    # 3. Refuse requests, wake nudges, and any addressed traffic.
    if event_type == "wake_request" or to_field.strip() != "":
        return CandidateClassification(False, "request_event_refused")
    if status_lower in REQUEST_STATUSES or "proposal" in status_lower:
        return CandidateClassification(False, "request_event_refused")
    for req_key in ("request_id", "request_digest", "expected_responders", "requires_reply"):
        if event.get(req_key) not in (None, ""):
            return CandidateClassification(False, "request_event_refused")
        if req_key in payload_keys_folded:
            return CandidateClassification(False, "request_event_refused")
    if payload_dict is not None and payload_dict.get("schema") == "wd.role-request.v1":
        return CandidateClassification(False, "request_event_refused")

    # 4. Refuse held work, claims, releases, scoped paths, severity, or task-bound rows.
    if caller_holds_work:
        return CandidateClassification(False, "held_work_refused")
    if event_type in HELD_WORK_EVENT_TYPES or status_lower in HELD_WORK_STATUSES:
        return CandidateClassification(False, "held_work_refused")
    if paths or write_scope or severity.strip() != "":
        return CandidateClassification(False, "held_work_refused")
    if any(k in payload_keys_folded for k in HELD_WORK_PAYLOAD_KEYS):
        return CandidateClassification(False, "held_work_refused")
    if not _is_synthetic_liveness_task_id(agent, task_id):
        return CandidateClassification(False, "held_work_refused")

    # 5. Strictly typed closed (type, status) matrix (note: 'message' is excluded).
    allowed_statuses = ALLOWED_LIVENESS_STATES.get(event_type)
    if allowed_statuses is None or status not in allowed_statuses:
        return CandidateClassification(False, "unsupported_liveness_type_or_status")
    canonical_state = allowed_statuses[status]

    # 6. Refuse unknown or mixed payloads and mixed summary prose.
    if type(payload) is not dict:
        return CandidateClassification(False, "unknown_or_mixed_payload")
    seen_payload_folded: set[str] = set()
    for p_key in payload:
        if type(p_key) is not str:
            return CandidateClassification(False, "unknown_or_mixed_payload")
        folded_p = p_key.casefold()
        if folded_p in seen_payload_folded:
            return CandidateClassification(False, "unknown_or_mixed_payload")
        seen_payload_folded.add(folded_p)
        if (
            folded_p not in _CANONICAL_PAYLOAD_CASE
            or p_key != _CANONICAL_PAYLOAD_CASE[folded_p]
        ):
            return CandidateClassification(False, "unknown_or_mixed_payload")

    if "schema" in payload and payload["schema"] != PAYLOAD_SCHEMA:
        return CandidateClassification(False, "unknown_or_mixed_payload")

    ttl_seconds = DEFAULT_TTL_SECONDS
    if "ttl_seconds" in payload:
        raw_ttl = payload["ttl_seconds"]
        if type(raw_ttl) is not int or not (1 <= raw_ttl <= MAX_TTL_SECONDS):
            return CandidateClassification(False, "unknown_or_mixed_payload")
        ttl_seconds = raw_ttl

    sequence: int | None = None
    if "sequence" in payload:
        raw_seq = payload["sequence"]
        if type(raw_seq) is not int or not (0 <= raw_seq <= MAX_SAFE_INTEGER):
            return CandidateClassification(False, "unknown_or_mixed_payload")
        sequence = raw_seq

    poll_interval: int | None = None
    if "poll_interval_seconds" in payload:
        raw_poll = payload["poll_interval_seconds"]
        if type(raw_poll) is not int or not (1 <= raw_poll <= 3600):
            return CandidateClassification(False, "unknown_or_mixed_payload")
        poll_interval = raw_poll

    watcher_state: str | None = None
    if "watcher_state" in payload:
        raw_watcher = payload["watcher_state"]
        if type(raw_watcher) is not str or raw_watcher not in ALLOWED_WATCHER_STATES:
            return CandidateClassification(False, "unknown_or_mixed_payload")
        watcher_state = raw_watcher

    if not _is_single_line_printable(message, max_len=MAX_MESSAGE_CHARS):
        return CandidateClassification(False, "unknown_or_mixed_payload")
    if message and MIXED_MESSAGE_RE.search(message) is not None:
        return CandidateClassification(False, "unknown_or_mixed_payload")

    # 7. Gate on lane format, enrollment, writer lane match, and optional UUID pin.
    if not AGENT_ID_RE.match(agent):
        return CandidateClassification(False, "lane_invalid")
    if agent not in lanes:
        return CandidateClassification(False, "lane_not_enrolled")
    if expected_lane is not None and agent != expected_lane:
        return CandidateClassification(False, "lane_mismatch")
    if role and not AGENT_ID_RE.match(role):
        return CandidateClassification(False, "envelope_role_invalid")
    if agent_uuid and not UUID_RE.match(agent_uuid):
        return CandidateClassification(False, "envelope_uuid_invalid")
    if session_id and not SESSION_ID_RE.match(session_id):
        return CandidateClassification(False, "envelope_session_invalid")
    if any(not CAPABILITY_RE.match(cap) for cap in capabilities):
        return CandidateClassification(False, "envelope_capability_invalid")
    if expected_lane_uuids is not None and agent in expected_lane_uuids:
        expected_uuid = expected_lane_uuids[agent]
        if not agent_uuid or agent_uuid.lower() != expected_uuid.lower():
            return CandidateClassification(False, "lane_identity_mismatch")

    # 8. Gate on generation binding.
    payload_gen = payload.get("generation")
    if payload_gen is not None and (
        type(payload_gen) is not str or not GENERATION_RE.match(payload_gen)
    ):
        return CandidateClassification(False, "generation_invalid")
    if (
        payload_gen is not None
        and writer_generation is not None
        and payload_gen != writer_generation
    ):
        return CandidateClassification(False, "generation_conflict")
    resolved_gen = (
        payload_gen
        if payload_gen is not None
        else (writer_generation if writer_generation is not None else expected_generation)
    )
    if resolved_gen is None:
        return CandidateClassification(False, "generation_missing")
    if expected_generation is not None and resolved_gen != expected_generation:
        return CandidateClassification(False, "generation_mismatch")

    # 9. Gate on strict UTC timestamp and freshness / clock skew.
    event_dt = parse_utc(ts_raw)
    event_instant = instant_token(ts_raw)
    if event_dt is None or event_instant is None:
        return CandidateClassification(False, "timestamp_invalid")
    if now_utc is not None:
        now_dt = _coerce_now_utc(now_utc)
        if event_dt > now_dt + timedelta(seconds=MAX_FUTURE_SKEW_SECONDS):
            return CandidateClassification(False, "future_timestamp")
        if require_fresh:
            effective_limit = min(ttl_seconds, max_age_seconds)
            if (now_dt - event_dt).total_seconds() > effective_limit:
                return CandidateClassification(False, "stale_heartbeat")

    event_sha256 = hashlib.sha256(_canonical_json(event).encode("utf-8")).hexdigest()
    normalized = {
        "schema": LANE_RECORD_SCHEMA,
        "authority": "none",
        "decision_authority": False,
        "shadow_only": True,
        "lane": agent,
        "generation": resolved_gen,
        "canonical_state": canonical_state,
        "event_type": event_type,
        "event_status": status,
        "ts_utc": ts_raw,
        "instant_utc": event_instant,
        "ttl_seconds": ttl_seconds,
        "sequence": sequence,
        "poll_interval_seconds": poll_interval,
        "watcher_state": watcher_state,
        "session_id": session_id,
        "agent_uuid": agent_uuid.lower() if agent_uuid else "",
        "role": role,
        "summary": message,
        "event_sha256": event_sha256,
    }
    return CandidateClassification(True, "admitted", normalized)


class _LaneFileLock:
    """Exclusive persistent sibling file lock (<lane>.json.lock) for one lane."""

    def __init__(self, lock_path: Path, timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS) -> None:
        self._lock_path = lock_path
        self._timeout_ms = max(1, timeout_ms)
        self._fd: int | None = None

    def __enter__(self) -> "_LaneFileLock":
        deadline = time.monotonic() + (self._timeout_ms / 1000.0)
        flags = os.O_CREAT | os.O_RDWR | (os.O_BINARY if hasattr(os, "O_BINARY") else 0)
        while True:
            if _is_reparse_or_symlink(self._lock_path):
                raise ShadowNamespaceError("shadow_lock_reparse_or_symlink")
            fd = os.open(self._lock_path, flags, 0o600)
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd
                return self
            except OSError as exc:
                os.close(fd)
                if time.monotonic() >= deadline:
                    raise HeartbeatShadowError("lane_lock_timeout") from exc
                time.sleep(0.015)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_sidecar_json(path: Path) -> dict[str, Any]:
    if _is_reparse_or_symlink(path):
        raise _SidecarSkip("reparse_or_symlink")
    flags = os.O_RDONLY | (os.O_BINARY if hasattr(os, "O_BINARY") else 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise _SidecarSkip("unreadable") from None
    with os.fdopen(fd, "rb") as stream:
        try:
            st = os.fstat(stream.fileno())
            if not stat_module.S_ISREG(st.st_mode):
                raise _SidecarSkip("not_a_regular_file")
            raw = stream.read(MAX_SIDECAR_BYTES + 1)
        except OSError:
            raise _SidecarSkip("unreadable") from None
    if len(raw) > MAX_SIDECAR_BYTES:
        raise _SidecarSkip("oversized")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _SidecarSkip("not_utf8") from None
    stripped = text.strip()
    if not stripped.startswith("{") or not _check_json_text_depth(stripped, MAX_JSON_DEPTH):
        raise _SidecarSkip("not_json_object")
    try:
        parsed = json.loads(
            stripped,
            object_pairs_hook=_unique_object_pairs,
            parse_constant=_reject_constant,
        )
    except ValueError as exc:
        code = str(exc)
        if code in {"duplicate_key", "non_string_key", "non_finite_constant"}:
            raise _SidecarSkip(code) from None
        raise _SidecarSkip("not_json_object") from None
    if type(parsed) is not dict:
        raise _SidecarSkip("not_json_object")
    return parsed


def _validate_lane_sidecar(
    record: dict[str, Any],
    *,
    expected_filename_lane: str,
) -> dict[str, Any]:
    if _contains_canary(record) or not _check_value_tree(record):
        raise _SidecarSkip("invalid_value")
    if set(record) != LANE_RECORD_KEYS:
        raise _SidecarSkip("keys_mismatch")
    if record["schema"] != LANE_RECORD_SCHEMA:
        raise _SidecarSkip("schema_mismatch")
    if (
        record["authority"] != "none"
        or record["decision_authority"] is not False
        or record["shadow_only"] is not True
    ):
        raise _SidecarSkip("authority_claimed")
    lane = record["lane"]
    if type(lane) is not str or not AGENT_ID_RE.match(lane):
        raise _SidecarSkip("lane_invalid")
    if lane != expected_filename_lane:
        raise _SidecarSkip("lane_filename_mismatch")
    generation = record["generation"]
    if type(generation) is not str or not GENERATION_RE.match(generation):
        raise _SidecarSkip("generation_invalid")
    event_type = record["event_type"]
    event_status = record["event_status"]
    if (
        type(event_type) is not str
        or type(event_status) is not str
        or event_type not in ALLOWED_LIVENESS_STATES
        or event_status not in ALLOWED_LIVENESS_STATES[event_type]
    ):
        raise _SidecarSkip("unsupported_liveness_type_or_status")
    if record["canonical_state"] != ALLOWED_LIVENESS_STATES[event_type][event_status]:
        raise _SidecarSkip("canonical_state_mismatch")
    ts_utc = record["ts_utc"]
    instant_utc = record["instant_utc"]
    mirrored_at_utc = record["mirrored_at_utc"]
    if (
        parse_utc(ts_utc) is None
        or instant_token(ts_utc) != instant_utc
        or parse_utc(mirrored_at_utc) is None
    ):
        raise _SidecarSkip("timestamp_invalid")
    ttl = record["ttl_seconds"]
    if type(ttl) is not int or not (1 <= ttl <= MAX_TTL_SECONDS):
        raise _SidecarSkip("ttl_invalid")
    seq = record["sequence"]
    if seq is not None and (type(seq) is not int or not (0 <= seq <= MAX_SAFE_INTEGER)):
        raise _SidecarSkip("sequence_invalid")
    poll = record["poll_interval_seconds"]
    if poll is not None and (type(poll) is not int or not (1 <= poll <= 3600)):
        raise _SidecarSkip("poll_interval_invalid")
    watcher = record["watcher_state"]
    if watcher is not None and (
        type(watcher) is not str or watcher not in ALLOWED_WATCHER_STATES
    ):
        raise _SidecarSkip("watcher_state_invalid")
    session_id = record["session_id"]
    if type(session_id) is not str or (
        session_id and not SESSION_ID_RE.match(session_id)
    ):
        raise _SidecarSkip("session_invalid")
    agent_uuid = record["agent_uuid"]
    if type(agent_uuid) is not str or (agent_uuid and not UUID_RE.match(agent_uuid)):
        raise _SidecarSkip("uuid_invalid")
    role = record["role"]
    if type(role) is not str or (role and not AGENT_ID_RE.match(role)):
        raise _SidecarSkip("role_invalid")
    summary = record["summary"]
    if (
        type(summary) is not str
        or not _is_single_line_printable(summary, max_len=MAX_MESSAGE_CHARS)
        or (summary and MIXED_MESSAGE_RE.search(summary) is not None)
    ):
        raise _SidecarSkip("summary_invalid")
    digest = record["event_sha256"]
    if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise _SidecarSkip("digest_invalid")
    return record


def mirror_liveness_event(
    event: Any,
    *,
    shadow_dir: Path | str,
    opt_in: bool = False,
    allowed_lanes: Sequence[str] = DEFAULT_ALLOWED_LANES,
    expected_lane: str | None = None,
    expected_generation: str | None = None,
    writer_generation: str | None = None,
    expected_lane_uuids: Mapping[str, str] | None = None,
    now_utc: datetime | str | None = None,
    max_age_seconds: int = DEFAULT_TTL_SECONDS,
    require_fresh_on_mirror: bool = True,
    caller_holds_work: bool = False,
    forbidden_paths: Sequence[Path | str] = (),
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
) -> MirrorOutcome:
    """Validate and atomically mirror one pure liveness event into shadow_dir."""
    if opt_in is not True:
        raise ShadowNotOptedInError("opt_in_required")
    resolved_shadow = validate_shadow_dir(shadow_dir, forbidden_paths=forbidden_paths)
    eval_now = _coerce_now_utc(now_utc)

    verdict = classify_shadow_candidate(
        event,
        allowed_lanes=allowed_lanes,
        expected_lane=expected_lane,
        expected_generation=expected_generation,
        writer_generation=writer_generation,
        expected_lane_uuids=expected_lane_uuids,
        now_utc=eval_now,
        max_age_seconds=max_age_seconds,
        require_fresh=require_fresh_on_mirror,
        caller_holds_work=caller_holds_work,
    )
    raw_agent = event.get("agent", "") if type(event) is dict and type(event.get("agent")) is str else ""
    if not verdict.admitted or verdict.normalized is None:
        return MirrorOutcome(
            mirrored=False,
            status="refused",
            reason=verdict.reason,
            lane=raw_agent,
        )

    record = dict(verdict.normalized)
    record["mirrored_at_utc"] = eval_now.isoformat().replace("+00:00", "Z")
    lane = record["lane"]

    resolved_shadow.mkdir(parents=True, exist_ok=True)
    validate_shadow_dir(resolved_shadow, forbidden_paths=forbidden_paths)
    lanes_dir = resolved_shadow / "lanes"
    lanes_dir.mkdir(exist_ok=True)
    if _is_reparse_or_symlink(lanes_dir) or not lanes_dir.is_dir():
        raise ShadowNamespaceError("shadow_lanes_dir_invalid")

    lane_path = lanes_dir / f"{lane}.json"
    lock_path = lanes_dir / f"{lane}.json.lock"

    with _LaneFileLock(lock_path, timeout_ms=lock_timeout_ms):
        if lane_path.exists() or _is_reparse_or_symlink(lane_path):
            if _is_reparse_or_symlink(lane_path):
                raise ShadowNamespaceError("shadow_sidecar_reparse_or_symlink")
            try:
                existing = _validate_lane_sidecar(
                    _read_sidecar_json(lane_path),
                    expected_filename_lane=lane,
                )
            except _SidecarSkip:
                existing = None
            if existing is not None and existing["generation"] == record["generation"]:
                if existing["event_sha256"] == record["event_sha256"]:
                    return MirrorOutcome(
                        mirrored=False,
                        status="duplicate_noop",
                        reason="duplicate_event",
                        lane=lane,
                        lane_path=lane_path,
                        event_sha256=record["event_sha256"],
                    )
                if record["instant_utc"] < existing["instant_utc"]:
                    return MirrorOutcome(
                        mirrored=False,
                        status="refused",
                        reason="stale_regression",
                        lane=lane,
                        lane_path=lane_path,
                        event_sha256=record["event_sha256"],
                    )
                if existing["sequence"] is not None:
                    if record["sequence"] is None:
                        return MirrorOutcome(
                            mirrored=False,
                            status="refused",
                            reason="sequence_downgrade",
                            lane=lane,
                            lane_path=lane_path,
                            event_sha256=record["event_sha256"],
                        )
                    if record["sequence"] < existing["sequence"]:
                        return MirrorOutcome(
                            mirrored=False,
                            status="refused",
                            reason="sequence_regression",
                            lane=lane,
                            lane_path=lane_path,
                            event_sha256=record["event_sha256"],
                        )

        payload_bytes = (_canonical_json(record) + "\n").encode("utf-8")
        tmp_path = lanes_dir / f".{lane}.json.tmp.{os.getpid()}.{uuid.uuid4().hex}"
        flags = (
            os.O_CREAT
            | os.O_EXCL
            | os.O_WRONLY
            | (os.O_BINARY if hasattr(os, "O_BINARY") else 0)
        )
        try:
            fd = os.open(tmp_path, flags, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, lane_path)
        finally:
            if tmp_path.exists():
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    return MirrorOutcome(
        mirrored=True,
        status="mirrored",
        reason="admitted",
        lane=lane,
        lane_path=lane_path,
        event_sha256=record["event_sha256"],
    )


def build_shadow_liveness_report(
    *,
    shadow_dir: Path | str,
    expected_generation: str,
    now_utc: datetime | str | None = None,
    allowed_lanes: Sequence[str] = DEFAULT_ALLOWED_LANES,
    max_age_seconds: int = DEFAULT_TTL_SECONDS,
    expected_lane_uuids: Mapping[str, str] | None = None,
    forbidden_paths: Sequence[Path | str] = (),
) -> dict[str, Any]:
    """Read-only per-lane shadow liveness report gated on lane/generation/freshness."""
    resolved_shadow = validate_shadow_dir(shadow_dir, forbidden_paths=forbidden_paths)
    lanes = _validate_allowed_lanes(allowed_lanes)
    if type(expected_generation) is not str or not GENERATION_RE.match(expected_generation):
        raise HeartbeatShadowError("expected_generation_invalid")
    if type(max_age_seconds) is not int or max_age_seconds <= 0:
        raise HeartbeatShadowError("max_age_seconds_invalid")
    eval_now = _coerce_now_utc(now_utc)

    lanes_dir = resolved_shadow / "lanes"
    refused_sidecars: list[dict[str, str]] = []
    enrolled_set = set(lanes)

    if lanes_dir.exists() or _is_reparse_or_symlink(lanes_dir):
        if _is_reparse_or_symlink(lanes_dir) or not lanes_dir.is_dir():
            raise ShadowNamespaceError("shadow_lanes_dir_invalid")
        for entry in sorted(os.scandir(lanes_dir), key=lambda item: item.name):
            name = entry.name
            if name.endswith(".json.lock") and AGENT_ID_RE.match(name[:-10]):
                continue
            if name.startswith(".") and ".json.tmp." in name:
                continue
            if not name.endswith(".json"):
                refused_sidecars.append({"entry": name, "reason": "unexpected_file"})
                continue
            stem = name[:-5]
            if stem not in enrolled_set:
                refused_sidecars.append({"entry": name, "reason": "lane_not_enrolled"})

    lane_reports: list[dict[str, Any]] = []
    fresh_count = 0
    stale_count = 0
    absent_count = 0
    gated_count = 0

    for lane in lanes:
        sidecar_path = lanes_dir / f"{lane}.json"
        if not lanes_dir.exists() or (
            not sidecar_path.exists() and not _is_reparse_or_symlink(sidecar_path)
        ):
            absent_count += 1
            lane_reports.append(
                {
                    "lane": lane,
                    "usable": False,
                    "fresh": False,
                    "effective_state": "absent",
                    "gate_reason": "missing_lane_record",
                    "generation": None,
                    "ts_utc": None,
                    "age_seconds": None,
                    "effective_ttl_seconds": None,
                    "event_type": None,
                    "event_status": None,
                    "session_id": None,
                    "agent_uuid": None,
                    "sequence": None,
                    "event_sha256": None,
                }
            )
            continue

        try:
            record = _validate_lane_sidecar(
                _read_sidecar_json(sidecar_path),
                expected_filename_lane=lane,
            )
        except _SidecarSkip as skip:
            gated_count += 1
            refused_sidecars.append({"entry": f"{lane}.json", "reason": skip.reason})
            lane_reports.append(
                {
                    "lane": lane,
                    "usable": False,
                    "fresh": False,
                    "effective_state": "unknown",
                    "gate_reason": skip.reason,
                    "generation": None,
                    "ts_utc": None,
                    "age_seconds": None,
                    "effective_ttl_seconds": None,
                    "event_type": None,
                    "event_status": None,
                    "session_id": None,
                    "agent_uuid": None,
                    "sequence": None,
                    "event_sha256": None,
                }
            )
            continue

        if record["generation"] != expected_generation:
            gated_count += 1
            refused_sidecars.append(
                {"entry": f"{lane}.json", "reason": "generation_mismatch"}
            )
            lane_reports.append(
                {
                    "lane": lane,
                    "usable": False,
                    "fresh": False,
                    "effective_state": "unknown",
                    "gate_reason": "generation_mismatch",
                    "generation": record["generation"],
                    "ts_utc": record["ts_utc"],
                    "age_seconds": None,
                    "effective_ttl_seconds": None,
                    "event_type": record["event_type"],
                    "event_status": record["event_status"],
                    "session_id": record["session_id"],
                    "agent_uuid": record["agent_uuid"],
                    "sequence": record["sequence"],
                    "event_sha256": record["event_sha256"],
                }
            )
            continue

        if expected_lane_uuids is not None and lane in expected_lane_uuids:
            if record["agent_uuid"].lower() != expected_lane_uuids[lane].lower():
                gated_count += 1
                refused_sidecars.append(
                    {"entry": f"{lane}.json", "reason": "lane_identity_mismatch"}
                )
                lane_reports.append(
                    {
                        "lane": lane,
                        "usable": False,
                        "fresh": False,
                        "effective_state": "unknown",
                        "gate_reason": "lane_identity_mismatch",
                        "generation": record["generation"],
                        "ts_utc": record["ts_utc"],
                        "age_seconds": None,
                        "effective_ttl_seconds": None,
                        "event_type": record["event_type"],
                        "event_status": record["event_status"],
                        "session_id": record["session_id"],
                        "agent_uuid": record["agent_uuid"],
                        "sequence": record["sequence"],
                        "event_sha256": record["event_sha256"],
                    }
                )
                continue

        beat_dt = parse_utc(record["ts_utc"])
        assert beat_dt is not None
        effective_ttl = min(record["ttl_seconds"], max_age_seconds, MAX_TTL_SECONDS)
        if beat_dt > eval_now + timedelta(seconds=MAX_FUTURE_SKEW_SECONDS):
            gated_count += 1
            refused_sidecars.append(
                {"entry": f"{lane}.json", "reason": "future_timestamp"}
            )
            lane_reports.append(
                {
                    "lane": lane,
                    "usable": False,
                    "fresh": False,
                    "effective_state": "unknown",
                    "gate_reason": "future_timestamp",
                    "generation": record["generation"],
                    "ts_utc": record["ts_utc"],
                    "age_seconds": None,
                    "effective_ttl_seconds": effective_ttl,
                    "event_type": record["event_type"],
                    "event_status": record["event_status"],
                    "session_id": record["session_id"],
                    "agent_uuid": record["agent_uuid"],
                    "sequence": record["sequence"],
                    "event_sha256": record["event_sha256"],
                }
            )
            continue

        age_seconds = max(0.0, round((eval_now - beat_dt).total_seconds(), 6))
        if (eval_now - beat_dt).total_seconds() > effective_ttl:
            stale_count += 1
            lane_reports.append(
                {
                    "lane": lane,
                    "usable": False,
                    "fresh": False,
                    "effective_state": "stale",
                    "gate_reason": "stale_heartbeat",
                    "generation": record["generation"],
                    "ts_utc": record["ts_utc"],
                    "age_seconds": age_seconds,
                    "effective_ttl_seconds": effective_ttl,
                    "event_type": record["event_type"],
                    "event_status": record["event_status"],
                    "session_id": record["session_id"],
                    "agent_uuid": record["agent_uuid"],
                    "sequence": record["sequence"],
                    "event_sha256": record["event_sha256"],
                }
            )
            continue

        fresh_count += 1
        lane_reports.append(
            {
                "lane": lane,
                "usable": True,
                "fresh": True,
                "effective_state": record["canonical_state"],
                "gate_reason": "ok",
                "generation": record["generation"],
                "ts_utc": record["ts_utc"],
                "age_seconds": age_seconds,
                "effective_ttl_seconds": effective_ttl,
                "event_type": record["event_type"],
                "event_status": record["event_status"],
                "session_id": record["session_id"],
                "agent_uuid": record["agent_uuid"],
                "sequence": record["sequence"],
                "event_sha256": record["event_sha256"],
            }
        )

    return {
        "schema": REPORT_SCHEMA,
        "authority": "none",
        "decision_authority": False,
        "shadow_only": True,
        "canonical_log_read": False,
        "canonical_log_modified": False,
        "expected_generation": expected_generation,
        "evaluated_at_utc": eval_now.isoformat().replace("+00:00", "Z"),
        "max_age_seconds": max_age_seconds,
        "counts": {
            "enrolled_lanes": len(lanes),
            "fresh_usable_lanes": fresh_count,
            "stale_lanes": stale_count,
            "absent_lanes": absent_count,
            "gated_or_invalid_lanes": gated_count,
            "refused_sidecars": len(refused_sidecars),
        },
        "lanes": lane_reports,
        "refused_sidecars": refused_sidecars,
    }


def _hash_readonly_file(path: Path) -> tuple[str, int]:
    if _is_reparse_or_symlink(path):
        raise HeartbeatShadowError("source_jsonl_reparse_or_symlink")
    flags = os.O_RDONLY | (os.O_BINARY if hasattr(os, "O_BINARY") else 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise HeartbeatShadowError("source_jsonl_unreadable") from exc
    digest = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat_module.S_ISREG(st.st_mode):
            raise HeartbeatShadowError("source_jsonl_not_regular_file")
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_AUDIT_BYTES:
                raise HeartbeatShadowError("source_jsonl_oversized")
            digest.update(chunk)
    return digest.hexdigest(), total


def audit_jsonl_to_shadow(
    *,
    source_jsonl: Path | str,
    shadow_dir: Path | str,
    expected_generation: str,
    opt_in: bool = False,
    now_utc: datetime | str | None = None,
    allowed_lanes: Sequence[str] = DEFAULT_ALLOWED_LANES,
    max_age_seconds: int = DEFAULT_TTL_SECONDS,
    require_fresh_on_mirror: bool = False,
    expected_lane_uuids: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only JSONL stream audit mirroring only pure liveness into shadow_dir.

    Verifies source_jsonl SHA-256 and byte length before and after the run to
    prove zero mutation of the inspected log while quantifying exact refusal
    reasons and projected canonical byte/lock savings.
    """
    if opt_in is not True:
        raise ShadowNotOptedInError("opt_in_required")
    raw_source = str(source_jsonl)
    if not _is_local_absolute(raw_source):
        raise HeartbeatShadowError("source_jsonl_not_local_absolute")
    source_path = Path(raw_source)
    resolved_shadow = validate_shadow_dir(
        shadow_dir,
        forbidden_paths=(source_path, source_path.parent),
    )
    if resolved_shadow.exists():
        try:
            with os.scandir(resolved_shadow) as entries:
                has_entries = next(entries, None) is not None
        except OSError as exc:
            raise ShadowNamespaceError("shadow_dir_unreadable") from exc
        if has_entries:
            raise ShadowNamespaceError("shadow_dir_not_empty")
    eval_now = _coerce_now_utc(now_utc)

    sha_before, bytes_before = _hash_readonly_file(source_path)

    total_lines = 0
    admitted_count = 0
    admitted_bytes = 0
    duplicate_noop_count = 0
    refused_count = 0
    refused_bytes = 0
    refused_by_reason: dict[str, int] = {}
    scan_digest = hashlib.sha256()
    scan_bytes = 0

    flags = os.O_RDONLY | (os.O_BINARY if hasattr(os, "O_BINARY") else 0)
    fd = os.open(source_path, flags)
    with os.fdopen(fd, "rb") as stream:
        for raw_line in stream:
            total_lines += 1
            if total_lines > MAX_AUDIT_LINES:
                raise HeartbeatShadowError("source_jsonl_too_many_lines")
            line_len = len(raw_line)
            scan_bytes += line_len
            if scan_bytes > MAX_AUDIT_BYTES:
                raise HeartbeatShadowError("source_jsonl_oversized")
            scan_digest.update(raw_line)
            parsed = parse_event_json_line(raw_line)
            if isinstance(parsed, CandidateClassification):
                refused_count += 1
                refused_bytes += line_len
                refused_by_reason[parsed.reason] = (
                    refused_by_reason.get(parsed.reason, 0) + 1
                )
                continue
            outcome = mirror_liveness_event(
                parsed,
                shadow_dir=resolved_shadow,
                opt_in=True,
                allowed_lanes=allowed_lanes,
                expected_generation=expected_generation,
                writer_generation=expected_generation,
                expected_lane_uuids=expected_lane_uuids,
                now_utc=eval_now,
                max_age_seconds=max_age_seconds,
                require_fresh_on_mirror=require_fresh_on_mirror,
                forbidden_paths=(source_path, source_path.parent),
            )
            if outcome.status == "mirrored":
                admitted_count += 1
                admitted_bytes += line_len
            elif outcome.status == "duplicate_noop":
                duplicate_noop_count += 1
                admitted_bytes += line_len
            else:
                refused_count += 1
                refused_bytes += line_len
                refused_by_reason[outcome.reason] = (
                    refused_by_reason.get(outcome.reason, 0) + 1
                )

    sha_scan = scan_digest.hexdigest()
    sha_after, bytes_after = _hash_readonly_file(source_path)
    if (
        sha_before != sha_after
        or bytes_before != bytes_after
        or sha_scan != sha_before
        or scan_bytes != bytes_before
    ):
        raise HeartbeatShadowError("source_jsonl_mutated_during_audit")

    report = build_shadow_liveness_report(
        shadow_dir=resolved_shadow,
        expected_generation=expected_generation,
        now_utc=eval_now,
        allowed_lanes=allowed_lanes,
        max_age_seconds=max_age_seconds,
        expected_lane_uuids=expected_lane_uuids,
        forbidden_paths=(source_path, source_path.parent),
    )

    savings_pct = (
        round((admitted_bytes / bytes_before) * 100.0, 4) if bytes_before > 0 else 0.0
    )
    return {
        "schema": AUDIT_SCHEMA,
        "authority": "none",
        "decision_authority": False,
        "shadow_only": True,
        "canonical_unchanged": True,
        "source_sha256": sha_before,
        "source_bytes": bytes_before,
        "stats": {
            "total_lines": total_lines,
            "admitted_count": admitted_count,
            "duplicate_noop_count": duplicate_noop_count,
            "admitted_bytes": admitted_bytes,
            "refused_count": refused_count,
            "refused_bytes": refused_bytes,
            "refused_by_reason": dict(sorted(refused_by_reason.items())),
            "projected_canonical_byte_savings_pct": savings_pct,
            "projected_global_lock_acquisitions_saved": admitted_count
            + duplicate_noop_count,
        },
        "report": report,
    }


def writer_integration_contract() -> dict[str, Any]:
    """Structured design for future Class-a writer integration & RCO evidence."""
    return {
        "schema": INTEGRATION_PLAN_SCHEMA,
        "current_activation_state": "dormant_standalone_opt_in_only",
        "canonical_log_effect_now": "unchanged",
        "target_root": "explicit_external_shadow_dir",
        "target_runtime_subdir_when_approved": "lanes/<lane>.json",
        "namespace_isolation_rationale": (
            "Choose a separate validated shadow directory outside the Bridge root so "
            "merge-preflight spool inventories, WAL replay, and decision/veto log "
            "readers never scan or lock per-lane liveness sidecars."
        ),
        "hook_points": [
            {
                "producer": ".agent-bridge/bin/Send-Liveness.ps1",
                "eligible_modes": ["Heartbeat", "Liveness(active|sleeping)"],
                "excluded_modes": ["Wake"],
                "ordering": (
                    "Run Update-BridgeClaimLease FIRST (ClaimLeaseHeartbeat.ps1 "
                    "remains sole claim-lease authority), then evaluate active "
                    "lane claims (caller_holds_work) and invoke shadow mirror."
                ),
            },
            {
                "producer": ".agent-bridge/bin/Start-AgentBridgeConsumerLoop.ps1",
                "eligible_modes": ["consumer_tick"],
                "excluded_modes": ["any addressed or task-bound event"],
                "ordering": "Per-lane non-blocking shadow update on idle poll tick.",
            },
        ],
        "rollout_phases": [
            {
                "phase": "1_dual_write_shadow_tee",
                "gate_class": "a",
                "behavior": (
                    "Manifest-pinned bundle descriptor enables best-effort shadow "
                    "tee alongside canonical Write-AgentEvent.ps1; shadow failures "
                    "increment a local counter and never fail canonical writes."
                ),
            },
            {
                "phase": "2_independent_review_evidence",
                "gate_class": "evidence_only",
                "acceptance_criteria": [
                    "0 decision/finding/blocked/test/done/handoff rows admitted",
                    "0 request/wake_request/addressed/reply/ACK rows admitted",
                    "0 claim/release/intent/write_scope/paths/held-work rows admitted",
                    "100% generation-mismatch and stale/future beats gated out",
                    "24h / >=1 full 3-wave cycle parity between ShowLiveness and shadow report",
                ],
            },
            {
                "phase": "3_canonical_diversion_cutover",
                "gate_class": "a",
                "behavior": (
                    "Pure non-decision, no-held-work liveness writes go only to "
                    "per-lane atomic sidecars (0 global publication/append mutex "
                    "acquisitions); any rejected candidate falls back fail-closed."
                ),
            },
        ],
    }


def _build_parser() -> _ArgumentParser:
    parser = _ArgumentParser(description=DESCRIPTION)
    sub = parser.add_subparsers(dest="command", required=True)

    rep = sub.add_parser("report", help="Read-only per-lane shadow liveness report.")
    rep.add_argument("--shadow-dir", required=True, help="Isolated absolute shadow directory.")
    rep.add_argument("--generation", required=True, help="Expected 40-hex or wd-* generation.")
    rep.add_argument("--now-utc", default=None, help="Explicit UTC evaluation timestamp.")
    rep.add_argument(
        "--max-age-seconds",
        type=int,
        default=DEFAULT_TTL_SECONDS,
        help="Maximum freshness age in seconds (capped at 900).",
    )

    mir = sub.add_parser("mirror", help="Opt-in mirror of one JSON liveness event.")
    mir.add_argument("--opt-in-shadow", action="store_true", help="Explicit opt-in required.")
    mir.add_argument("--shadow-dir", required=True, help="Isolated absolute shadow directory.")
    mir.add_argument("--generation", required=True, help="Expected/writer generation.")
    mir.add_argument("--expected-lane", default=None, help="Authenticated writer lane ID.")
    mir.add_argument("--event-json", required=True, help="Single JSON event string.")
    mir.add_argument("--now-utc", default=None, help="Explicit UTC mirror timestamp.")
    mir.add_argument(
        "--caller-holds-work",
        action="store_true",
        help="Refuse mirroring when caller currently holds active claims/work.",
    )

    aud = sub.add_parser(
        "audit-jsonl",
        help="Opt-in read-only JSONL stream audit into an isolated shadow directory.",
    )
    aud.add_argument("--opt-in-shadow", action="store_true", help="Explicit opt-in required.")
    aud.add_argument("--source-jsonl", required=True, help="Absolute path to source JSONL.")
    aud.add_argument("--shadow-dir", required=True, help="Isolated absolute shadow directory.")
    aud.add_argument("--generation", required=True, help="Expected generation token.")
    aud.add_argument("--now-utc", default=None, help="Explicit UTC evaluation timestamp.")
    aud.add_argument(
        "--max-age-seconds",
        type=int,
        default=DEFAULT_TTL_SECONDS,
        help="Maximum freshness age in seconds for the post-audit report.",
    )

    sub.add_parser(
        "integration-plan",
        help="Print structured writer integration and independent review evidence spec.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "integration-plan":
            print(json.dumps(writer_integration_contract(), indent=2, sort_keys=True))
            return 0
        if args.command == "report":
            report = build_shadow_liveness_report(
                shadow_dir=args.shadow_dir,
                expected_generation=args.generation,
                now_utc=args.now_utc,
                max_age_seconds=args.max_age_seconds,
            )
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if args.command == "mirror":
            parsed = parse_event_json_line(args.event_json)
            if isinstance(parsed, CandidateClassification):
                out = {
                    "mirrored": False,
                    "status": "refused",
                    "reason": parsed.reason,
                    "lane": "",
                }
                print(json.dumps(out, sort_keys=True))
                return 2
            outcome = mirror_liveness_event(
                parsed,
                shadow_dir=args.shadow_dir,
                opt_in=bool(args.opt_in_shadow),
                expected_lane=args.expected_lane,
                expected_generation=args.generation,
                writer_generation=args.generation,
                now_utc=args.now_utc,
                caller_holds_work=bool(args.caller_holds_work),
            )
            print(
                json.dumps(
                    {
                        "mirrored": outcome.mirrored,
                        "status": outcome.status,
                        "reason": outcome.reason,
                        "lane": outcome.lane,
                        "event_sha256": outcome.event_sha256,
                    },
                    sort_keys=True,
                )
            )
            return 0 if (outcome.mirrored or outcome.status == "duplicate_noop") else 2
        if args.command == "audit-jsonl":
            audit = audit_jsonl_to_shadow(
                source_jsonl=args.source_jsonl,
                shadow_dir=args.shadow_dir,
                expected_generation=args.generation,
                opt_in=bool(args.opt_in_shadow),
                now_utc=args.now_utc,
                max_age_seconds=args.max_age_seconds,
            )
            print(json.dumps(audit, indent=2, sort_keys=True))
            return 0
    except ShadowNotOptedInError as exc:
        print(json.dumps({"ok": False, "error": exc.reason}, sort_keys=True), file=sys.stderr)
        return 3
    except ShadowNamespaceError as exc:
        print(json.dumps({"ok": False, "error": exc.reason}, sort_keys=True), file=sys.stderr)
        return 3
    except HeartbeatShadowError as exc:
        print(json.dumps({"ok": False, "error": exc.reason}, sort_keys=True), file=sys.stderr)
        return 3
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
