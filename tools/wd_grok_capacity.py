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

from datetime import datetime
import json
import math
import re
from typing import Any, Callable

SCHEMA = "wd.grok-usage-probe.v1"
PLAN_ARGV = ("grok", "usage", "--json")
SESSION_ID = re.compile(r"^[A-Za-z0-9._:-]+\Z")
STDERR_CAP = 200
WINDOW_KEYS = frozenset({"used_percent", "resets_at"})
REASONS = frozenset({"ok", "plan_read_failed", "plan_unparseable", "plan_unreadable"})
Runner = Callable[[list[str]], tuple[int, str, str]]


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
