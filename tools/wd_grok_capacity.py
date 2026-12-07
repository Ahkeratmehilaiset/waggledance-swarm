#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Read-only Grok usage probe. Records a plan read and one session. Never shells out itself.

``read_grok_usage`` asks the injected ``runner`` for ``grok usage --json`` and
``grok usage <session-id>``. A non-zero plan read is stored as
``quota_state=unreadable``, ``windows=None`` and ``reason=plan_read_failed``.
Session token totals stay activity fields. They never become ``used_percent``.
``effort_observed`` stays None: this CLI does not expose effort.

``normalize_usage`` is the contract the collector imports. It returns
``provider``, ``source``, ``received_at``, ``windows`` and ``reason``, and it
copies no token total into a window.
"""
from __future__ import annotations

from datetime import datetime
import json
import re
from typing import Any, Callable

SCHEMA = "wd.grok-usage-probe.v1"
PLAN_ARGV = ("grok", "usage", "--json")
SESSION_ID = re.compile(r"^[A-Za-z0-9._:-]+\Z")
WINDOW_KEYS = frozenset({"used_percent", "resets_at"})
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
    failed = plan_code != 0
    windows = None if failed else _parsed_windows(plan_out)
    return {
        "schema": SCHEMA,
        "observed_at": now.isoformat(),
        "session_id": session_id,
        "plan": {
            "command": "grok usage --json",
            "exit_code": plan_code,
            "stderr": plan_err,
            "quota_state": "unreadable" if windows is None else "parsed",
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
        "reason": "plan_read_failed" if failed else "ok",
    }


def normalize_usage(payload: dict, *, received_at: datetime) -> dict[str, Any]:
    """Map one probe record to the collector contract. Token totals are not windows."""
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise GrokUsageError("payload must be a grok usage probe")
    if not isinstance(received_at, datetime) or received_at.tzinfo is None or received_at.utcoffset() is None:
        raise GrokUsageError("received_at must be timezone-aware")
    reason = payload.get("reason")
    if reason not in ("plan_read_failed", "ok"):
        raise GrokUsageError("reason is not a probe reason")
    plan = payload.get("plan")
    if not isinstance(plan, dict):
        raise GrokUsageError("plan is required")
    return {
        "provider": "grok",
        "source": "grok-usage-probe",
        "received_at": received_at.isoformat(),
        "windows": _public_windows(plan.get("windows")),
        "reason": reason,
    }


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
    except json.JSONDecodeError:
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


def _parsed_windows(stdout: str) -> list[dict[str, Any]] | None:
    """Copy an explicit window list. Token totals and any other shape are not windows."""
    try:
        body = json.loads(stdout) if stdout.strip() else None
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict) or not isinstance(body.get("windows"), list):
        return None
    try:
        return _public_windows(body.get("windows"))
    except GrokUsageError:
        return None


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
