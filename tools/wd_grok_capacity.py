#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Read-only Grok usage probe. Records a plan read and one session. Never shells out itself.

``read_grok_usage`` asks the injected ``runner`` for ``grok usage --json`` and
``grok usage <session-id>``. A non-zero plan read is
``reason=plan_read_failed``. An exit-0 body that does not parse, including
a ``ValueError`` from an integer past the active digit limit, is
``plan_unparseable``. The same failure on the session body leaves the
session fields empty. A percent outside 0 to 100, a non-finite percent, or a
parsed object whose ``windows`` member is missing or not a list, is
``plan_unreadable``. Those reasons store ``windows=None``. Plan stderr is
stored as at most the first 200 characters, with ``stderr_length`` holding
the full length. Session token
totals stay activity fields. They never become ``used_percent``.
``effort_observed`` stays None: this CLI does not expose effort.

``normalize_usage`` is the contract the collector imports. It returns
``provider``, ``source``, ``received_at``, ``windows`` and ``reason``. It
copies plan windows only when ``reason`` is ``ok``. Otherwise ``windows`` is
null. It copies no token total into a window.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import re
import os
import stat
from pathlib import Path, PureWindowsPath
from urllib.parse import quote
from uuid import UUID
from typing import Any, Callable

SCHEMA = "wd.grok-usage-probe.v1"
PLAN_ARGV = ("grok", "usage", "--json")
SESSION_ID = re.compile(r"^[A-Za-z0-9._:-]+\Z")
STDERR_CAP = 200
WINDOW_KEYS = frozenset({"used_percent", "resets_at"})
GROK_PLAN_UNSUPPORTED_REASON = "scheduled_plan_unsupported"
GROK_PLAN_TEMP_UNAVAILABLE_REASON = "plan_temporarily_unavailable"
REASONS = frozenset({
    "ok",
    "plan_read_failed",
    "plan_unparseable",
    "plan_unreadable",
    GROK_PLAN_UNSUPPORTED_REASON,
    GROK_PLAN_TEMP_UNAVAILABLE_REASON,
})
_UNSUPPORTED_PLAN_MARKERS = (
    "can't show your plan's usage here yet",
    "cannot show your plan's usage here yet",
    "run /usage inside grok",
)
_TEMP_UNAVAILABLE_PLAN_MARKERS = (
    "timed out",
    "temporarily unavailable",
    "service unavailable",
    "connection refused",
    "background service",
    "no background leader",
    "too many requests",
    "rate limit",
    "try again",
)
_TEMP_UNAVAILABLE_PLAN_PATTERNS = (
    re.compile(
        r"\b(?:no\s+daemon"
        r"|daemon\s+(?:is\s+)?(?:not\s+running|unavailable|stopped|unreachable|offline|failed)"
        r"|(?:failed\s+to\s+connect|cannot\s+connect|could\s+not\s+connect|unable\s+to\s+connect|connect(?:ing)?)"
        r"\s+to\s+(?:the\s+)?(?:grok\s+)?(?:background\s+)?daemon)\b"
    ),
    re.compile(r"\b(?:(?:request|connection|command|rpc)\s+timeout|timeout\s+(?:expired|exceeded|waiting|connecting|reached))\b"),
    re.compile(r"\b(?:http(?:/[0-9.]+)?|status(?:\s+code)?)\s*[:=]?\s*(?:429|502|503|504)\b"),
)
Runner = Callable[[list[str]], tuple[int, str, str]]


def classify_plan_source_reason(exit_code: int, stdout: str, stderr: str) -> str:
    """Classify Grok plan-read evidence without guessing unsupported on generic failures.

    Returns ``scheduled_plan_unsupported`` ONLY when actual documented CLI output
    establishes that non-interactive/scheduled plan output is unsupported,
    ``plan_temporarily_unavailable`` for unavailable daemon/background service or
    transient network/timeout/rate-limit failures, ``ok``/``plan_unparseable``/
    ``plan_unreadable`` on exit 0, and ``plan_read_failed`` otherwise.
    """
    if type(exit_code) is not int or not isinstance(stdout, str) or not isinstance(stderr, str):
        return "plan_read_failed"
    if exit_code == 0:
        _, _, reason = _classify_plan(0, stdout)
        return reason
    combined = " ".join(f"{stderr} {stdout}".lower().split())
    if any(marker in combined for marker in _UNSUPPORTED_PLAN_MARKERS):
        return GROK_PLAN_UNSUPPORTED_REASON
    if (
        any(marker in combined for marker in _TEMP_UNAVAILABLE_PLAN_MARKERS)
        or any(pattern.search(combined) is not None for pattern in _TEMP_UNAVAILABLE_PLAN_PATTERNS)
    ):
        return GROK_PLAN_TEMP_UNAVAILABLE_REASON
    return "plan_read_failed"


def classify_plan_nonzero_exit(exit_code: int, stdout_bytes: bytes, stderr_bytes: bytes) -> str:
    """Classify bounded raw bytes from a non-zero ``grok usage --json`` exit into a reason token."""
    if type(exit_code) is not int or exit_code == 0:
        return "plan_read_failed"
    stdout_text = (
        bytes(stdout_bytes[:4096]).decode("utf-8", errors="replace")
        if isinstance(stdout_bytes, (bytes, bytearray))
        else ""
    )
    stderr_text = (
        bytes(stderr_bytes[:4096]).decode("utf-8", errors="replace")
        if isinstance(stderr_bytes, (bytes, bytearray))
        else ""
    )
    return classify_plan_source_reason(exit_code, stdout_text, stderr_text)


class GrokUsageError(ValueError):
    """The probe input cannot be recorded. The caller does not guess a window."""


def read_grok_usage(session_id: str, *, runner: Runner, now: datetime) -> dict[str, Any]:
    """Return one ``wd.grok-usage-probe.v1`` record. ``runner`` performs both reads."""
    if not isinstance(session_id, str) or SESSION_ID.fullmatch(session_id) is None:
        raise GrokUsageError("session_id is required")
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise GrokUsageError("now must be timezone-aware")
    if not callable(runner):
        raise GrokUsageError("runner is required")
    plan_code, plan_out, plan_err = _run(runner, list(PLAN_ARGV))
    session_code, session_out, _session_err = _run(runner, ["grok", "usage", session_id])
    session = _session_fields(session_code, session_out)
    windows, quota_state, reason = _classify_plan(plan_code, plan_out)
    source_reason = classify_plan_source_reason(plan_code, plan_out, plan_err)
    return {
        "schema": SCHEMA,
        "observed_at": now.isoformat(),
        "session_id": session_id,
        "plan": {
            "command": "grok usage --json",
            "exit_code": plan_code,
            "stderr": plan_err[:STDERR_CAP],
            "stderr_length": len(plan_err),
            "quota_state": quota_state,
            "windows": windows,
            "source_reason": source_reason,
        },
        "session": {
            "command": "grok usage <session-id>",
            "exit_code": session_code,
            "primary_model_id": session.get("primary_model_id"),
            "updated_at": session.get("updated_at"),
            "turn_count": session.get("turn_count"),
            "total_tokens": session.get("total_tokens"),
            "cost_usd_ticks": session.get("cost_usd_ticks"),
        },
        "effort_observed": None,
        "reason": reason,
    }


def normalize_usage(payload: dict, *, received_at: datetime) -> dict[str, Any]:
    """Map one probe record to the collector contract. Token totals are not windows."""
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise GrokUsageError("payload must be a grok usage probe")
    if not isinstance(received_at, datetime) or received_at.tzinfo is None or received_at.utcoffset() is None:
        raise GrokUsageError("received_at must be timezone-aware")
    reason = payload.get("reason")
    if reason not in REASONS:
        raise GrokUsageError("reason is not a probe reason")
    plan = payload.get("plan")
    if not isinstance(plan, dict):
        raise GrokUsageError("plan is required")
    windows = _public_windows(plan.get("windows")) if reason == "ok" else None
    return {
        "provider": "grok",
        "source": "grok-usage-probe",
        "received_at": received_at.isoformat(),
        "windows": windows,
        "reason": reason,
    }


def _session_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _unique_session_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous usage field")
        result[key] = value
    return result


SESSION_BINDING_ABSENT = "session_binding_absent"
SESSION_USAGE_ABSENT = "session_usage_absent"
COMPLETED_TURN_ABSENT = "completed_turn_absent"
MODEL_AMBIGUOUS = "model_ambiguous"
EVIDENCE_INVALID = "evidence_invalid"
SESSION_MODEL_REASONS = frozenset({
    SESSION_BINDING_ABSENT, SESSION_USAGE_ABSENT, COMPLETED_TURN_ABSENT, MODEL_AMBIGUOUS, EVIDENCE_INVALID,
})


def read_session_model(home: Path, worktree: str, session_id: str, process_start: str, now: datetime) -> dict:
    """Read only Grok's persisted usage metadata for the exact launched session and worktree.

    Returns the evidence, or an empty dict when there is none. The reason for an
    empty result comes from ``read_session_model_evidence``.
    """
    evidence, _ = read_session_model_evidence(home, worktree, session_id, process_start, now)
    return evidence


def read_session_model_evidence(
    home: Path, worktree: str, session_id: str, process_start: str, now: datetime
) -> tuple[dict, str | None]:
    """Return ``(evidence, reason)``. ``reason`` is None exactly when evidence is present.

    ``session_binding_absent``: no valid session id, worktree or process start.
    ``session_usage_absent``: the usage file of that session does not exist.
    ``completed_turn_absent``: no turn, the latest turn has not ended, it ended
    before the worker process started, or it made no model call.
    ``model_ambiguous``: the latest turn used more than one model.
    ``evidence_invalid``: any other unsafe, unreadable, changing or malformed evidence.
    The success conditions and every path, size and binding guard are unchanged.
    """
    start = _session_time(process_start)
    try:
        if not isinstance(session_id, str) or not start or start > now:
            return {}, SESSION_BINDING_ABSENT
        identifier = UUID(session_id)
        if not identifier.int or str(identifier) != session_id:
            return {}, SESSION_BINDING_ABSENT
        if not PureWindowsPath(worktree).is_absolute():
            return {}, SESSION_BINDING_ABSENT
    except (ValueError, TypeError):
        return {}, SESSION_BINDING_ABSENT
    try:
        root = home / "sessions"
        path = root / quote(worktree, safe="") / session_id / "usage.json"
        # Grok stores sessions beneath the percent-encoded Windows worktree. No glob,
        # search index, transcript, session token, or provider call is needed.
        for entry in (*reversed(path.parents), path):
            try:
                info = entry.lstat()
            except FileNotFoundError:
                return {}, SESSION_USAGE_ABSENT
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return {}, EVIDENCE_INVALID
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 2 * 1024 * 1024:
            return {}, EVIDENCE_INVALID
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened):
                return {}, EVIDENCE_INVALID
            raw = stream.read(2 * 1024 * 1024 + 1)
            final = os.fstat(stream.fileno())
            if (len(raw) != opened.st_size or final.st_size != opened.st_size
                    or final.st_mtime_ns != opened.st_mtime_ns or not os.path.samestat(final, path.lstat())):
                return {}, EVIDENCE_INVALID
        body = json.loads(raw, object_pairs_hook=_unique_session_fields)
        if not isinstance(body, dict) or body.get("sessionId") != session_id:
            return {}, EVIDENCE_INVALID
        turns = body.get("turns")
        if not isinstance(turns, list):
            return {}, EVIDENCE_INVALID
        if not turns:
            return {}, COMPLETED_TURN_ABSENT
        # A session-wide primary model can outlive a model switch. Require Grok's
        # latest numbered, completed turn and an unambiguous per-model breakdown.
        turn = turns[-1]
        if (not all(isinstance(item, dict) and type(item.get("turnNumber")) is int for item in turns)
                or turn["turnNumber"] <= 0 or any(item["turnNumber"] >= turn["turnNumber"] for item in turns[:-1])):
            return {}, EVIDENCE_INVALID
        if turn.get("endedAt") is None:
            return {}, COMPLETED_TURN_ABSENT
        ended, updated = _session_time(turn.get("endedAt")), _session_time(body.get("updatedAt"))
        if not ended or not updated or not ended <= updated <= now:
            return {}, EVIDENCE_INVALID
        if ended < start:
            return {}, COMPLETED_TURN_ABSENT
        model = turn.get("primaryModelId")
        usage = turn.get("modelUsage")
        if (not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", model)
                or not isinstance(usage, dict) or model not in usage):
            return {}, EVIDENCE_INVALID
        if set(usage) != {model}:
            return {}, MODEL_AMBIGUOUS
        counters = usage[model]
        if not isinstance(counters, dict) or type(counters.get("modelCalls")) is not int or counters["modelCalls"] < 0:
            return {}, EVIDENCE_INVALID
        if counters["modelCalls"] == 0:
            return {}, COMPLETED_TURN_ABSENT
        return {"observed_model": model, "profile_observed_at": ended.isoformat()}, None
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return {}, EVIDENCE_INVALID


def parse_plan_usage(raw: bytes) -> tuple[list[dict[str, Any]] | None, str]:
    """Parse only an observed successful plan command. It carries no session identity."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        return None, "plan_unparseable"
    windows, _, reason = _classify_plan(0, text)
    return windows, reason


def _run(runner: Runner, argv: list[str]) -> tuple[int, str, str]:
    result = runner(argv)
    if not isinstance(result, tuple) or len(result) != 3:
        raise GrokUsageError("runner must return exit code, stdout and stderr")
    code, stdout, stderr = result
    if type(code) is not int or not isinstance(stdout, str) or not isinstance(stderr, str):
        raise GrokUsageError("runner streams must be text and the exit code an int")
    return code, stdout, stderr


def _session_fields(exit_code: int, stdout: str) -> dict[str, Any]:
    if exit_code != 0 or not stdout.strip():
        return {}
    try:
        body = json.loads(stdout)
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    inner = body.get("session")
    if not isinstance(inner, dict):
        inner = {}
    updated = body.get("updatedAt")
    return {
        "primary_model_id": _text(inner.get("primaryModelId")),
        "updated_at": _text(updated),
        "turn_count": _whole(inner.get("turnCount")),
        "total_tokens": _whole(inner.get("totalTokens")),
        "cost_usd_ticks": _whole(inner.get("costUsdTicks")),
    }


def _classify_plan(exit_code: int, stdout: str) -> tuple[list[dict[str, Any]] | None, str, str]:
    """Return windows, quota_state and reason. Invalid percents are not ok."""
    if exit_code != 0:
        return None, "unreadable", "plan_read_failed"
    try:
        body = json.loads(stdout, parse_constant=_json_constant) if stdout.strip() else None
    except ValueError:
        return None, "unreadable", "plan_unparseable"
    if not isinstance(body, dict):
        return None, "unreadable", "plan_unparseable"
    raw = body.get("windows")
    if not isinstance(raw, list):
        return None, "unreadable", "plan_unreadable"
    try:
        windows = _public_windows(raw)
    except GrokUsageError:
        return None, "unreadable", "plan_unreadable"
    return windows, "parsed", "ok"


def _json_constant(text: str) -> float:
    """Let NaN and infinity reach the percent check instead of failing the parse."""
    if text == "NaN":
        return float("nan")
    if text == "Infinity":
        return float("inf")
    if text == "-Infinity":
        return float("-inf")
    raise json.JSONDecodeError("unsupported JSON constant", text, 0)


def _public_windows(value: Any) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise GrokUsageError("windows must be null or a non-empty list")
    copied: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict) or set(item) != WINDOW_KEYS:
            raise GrokUsageError("a window may carry only used_percent and resets_at")
        used = item.get("used_percent")
        reset = item.get("resets_at")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not isinstance(reset, str):
            raise GrokUsageError("a window needs a number and a reset time")
        # Range before finiteness: a huge int must not reach float conversion.
        if not (0 <= used <= 100) or not math.isfinite(used):
            raise GrokUsageError("used_percent must be finite and from 0 to 100")
        copied.append({"used_percent": used, "resets_at": reset})
    return copied


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _whole(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None
