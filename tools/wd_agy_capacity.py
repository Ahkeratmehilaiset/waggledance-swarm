#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Read-only Antigravity (agy) capacity usage helper for gemini-build-1.

This module is pure and read-only:
- Parses and normalizes ``agy usage --json`` output into the shared
  ``wd.capacity-lane-view.v1`` window shape (``normalize_usage`` /
  ``parse_agy_usage_bytes``).
- Optionally invokes ``[agy_executable, "usage", "--json"]`` with bounded
  timeout and output size (``collect_gemini_usage``). It NEVER runs an
  inference turn, NEVER reads credentials or ``.gemini`` files, and NEVER
  switches models or efforts.
- Parses saved ``agy -p --output-format stream-json`` NDJSON offline
  (``parse_agy_stream_init``) for ``init.model`` readback while keeping
  ``effort`` strictly ``None`` (``effort_not_separately_reported``).

Every result carries ``execution_allowed: False`` (for usage results) or a
strict ``wd.capacity-lane-view.v1`` ``$defs.profile`` object (for stream init
readback). Unknown, malformed, or inference-bearing data always fails closed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import subprocess
from typing import Any, Callable

PROVIDER = "gemini"
USAGE_SOURCE = "agy:usage"
STREAM_INIT_SOURCE = "agy:stream_json_init"
GEMINI_GROUP_NAME = "Gemini Models"

MAX_PAYLOAD_BYTES = 256 * 1024
MAX_STREAM_LINES = 4096
MAX_TIMEOUT_SECONDS = 60.0

# Epoch 0 sentinel emitted by agy usage --json when a bucket has not been
# activated yet. Never treated as an expired reset or an error.
_EPOCH_ZERO_UTC = datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
# Upper bound matching tools/bridge_capacity_collector.py (9999-12-31T23:59:59Z).
_MAX_VALID_EPOCH = 253402300799

# Exact bucket mapping inside the "Gemini Models" group.
_GEMINI_BUCKETS: dict[str, tuple[str, int]] = {
    "gemini-5h": ("five_hour", 300),
    "gemini-weekly": ("seven_day", 10080),
}
_WINDOW_ORDER = ("five_hour", "seven_day")
_USAGE_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)


def _aware_utc(moment: Any) -> datetime:
    """Validate and normalize ``moment`` to aware UTC without astimezone()."""
    if type(moment) is not datetime:
        raise ValueError("received_at must be an exact timezone-aware datetime")
    try:
        offset = moment.utcoffset()
        current = (
            None
            if type(offset) is not timedelta
            else (moment.replace(tzinfo=None) - offset).replace(tzinfo=timezone.utc)
        )
    except Exception:  # noqa: BLE001
        current = None
    if current is None:
        raise ValueError("received_at must carry a real UTC offset")
    return current


def _format_utc(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _parse_iso_utc(value: Any) -> datetime | None:
    if type(value) is not str or not value or len(value) > 64:
        return None
    text = value.strip()
    if text != value:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    try:
        return _aware_utc(parsed)
    except ValueError:
        return None


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


def _loads_strict(text: str) -> Any:
    return json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
    )


def _failed_usage(received_at_iso: str, reason: str, *, ignored_groups: list[str] | None = None) -> dict[str, Any]:
    return {
        "provider": PROVIDER,
        "source": USAGE_SOURCE,
        "received_at": received_at_iso,
        "quota_group": GEMINI_GROUP_NAME,
        "ignored_groups": list(ignored_groups or []),
        "windows": [],
        "execution_allowed": False,
        "reason": reason,
    }


def _has_zero_turn_and_tokens(payload: dict[str, Any]) -> bool:
    """Hard guard: reject any output that indicates a model turn ran."""
    num_turns = payload.get("num_turns")
    if type(num_turns) is not int or num_turns != 0:
        return False
    usage = payload.get("usage")
    if type(usage) is not dict:
        return False
    total = usage.get("total_tokens")
    if type(total) is not int or total != 0:
        return False
    for field in _USAGE_TOKEN_FIELDS:
        if field in usage:
            val = usage[field]
            if type(val) is not int or val != 0:
                return False
    return True


def _normalize_bucket(bucket: Any, received_at_iso: str) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Normalize one bucket inside Gemini Models. Returns (bucket_id, window_dict, error)."""
    if type(bucket) is not dict:
        return None, None, "invalid_bucket_object"
    bucket_id = bucket.get("id")
    if type(bucket_id) is not str or not bucket_id:
        return None, None, "invalid_bucket_id"
    if bucket_id not in _GEMINI_BUCKETS:
        return None, None, None
    name, duration_minutes = _GEMINI_BUCKETS[bucket_id]
    expected_window = "5h" if bucket_id == "gemini-5h" else "weekly"
    raw_window = bucket.get("window")
    if raw_window is not None and raw_window != expected_window:
        return bucket_id, {
            "limit_id": PROVIDER,
            "name": name,
            "duration_minutes": duration_minutes,
            "used_percent": None,
            "remaining_percent": None,
            "resets_at_utc": None,
            "provider_observed_at": None,
            "received_at": received_at_iso,
            "source": USAGE_SOURCE,
            "freshness": "unknown",
            "state": "unknown",
            "reason": "window_label_mismatch",
        }, None

    frac = bucket.get("remaining_fraction")
    if not _is_finite_number(frac) or not (0.0 <= float(frac) <= 1.0):
        return bucket_id, {
            "limit_id": PROVIDER,
            "name": name,
            "duration_minutes": duration_minutes,
            "used_percent": None,
            "remaining_percent": None,
            "resets_at_utc": None,
            "provider_observed_at": None,
            "received_at": received_at_iso,
            "source": USAGE_SOURCE,
            "freshness": "unknown",
            "state": "unknown",
            "reason": "invalid_remaining_fraction",
        }, None

    frac_f = float(frac)
    remaining_percent = round(frac_f * 100.0, 4)
    used_percent = round((1.0 - frac_f) * 100.0, 4)

    reset_dt = _parse_iso_utc(bucket.get("reset_time"))
    if reset_dt is None:
        return bucket_id, {
            "limit_id": PROVIDER,
            "name": name,
            "duration_minutes": duration_minutes,
            "used_percent": None,
            "remaining_percent": None,
            "resets_at_utc": None,
            "provider_observed_at": None,
            "received_at": received_at_iso,
            "source": USAGE_SOURCE,
            "freshness": "unknown",
            "state": "unknown",
            "reason": "invalid_reset_time",
        }, None

    if reset_dt == _EPOCH_ZERO_UTC:
        return bucket_id, {
            "limit_id": PROVIDER,
            "name": name,
            "duration_minutes": duration_minutes,
            "used_percent": used_percent,
            "remaining_percent": remaining_percent,
            "resets_at_utc": None,
            "provider_observed_at": None,
            "received_at": received_at_iso,
            "source": USAGE_SOURCE,
            "freshness": "fresh",
            "state": "inactive",
            "reason": "window_inactive_epoch_sentinel",
        }, None

    reset_epoch = reset_dt.timestamp()
    if reset_epoch < 0 or reset_epoch > _MAX_VALID_EPOCH:
        return bucket_id, {
            "limit_id": PROVIDER,
            "name": name,
            "duration_minutes": duration_minutes,
            "used_percent": None,
            "remaining_percent": None,
            "resets_at_utc": None,
            "provider_observed_at": None,
            "received_at": received_at_iso,
            "source": USAGE_SOURCE,
            "freshness": "unknown",
            "state": "unknown",
            "reason": "invalid_reset_time",
        }, None

    return bucket_id, {
        "limit_id": PROVIDER,
        "name": name,
        "duration_minutes": duration_minutes,
        "used_percent": used_percent,
        "remaining_percent": remaining_percent,
        "resets_at_utc": _format_utc(reset_dt),
        "provider_observed_at": None,
        "received_at": received_at_iso,
        "source": USAGE_SOURCE,
        "freshness": "fresh",
        "state": "active",
        "reason": None,
    }, None


def normalize_usage(payload: dict[str, Any], *, received_at: datetime) -> dict[str, Any]:
    """Normalize a decoded ``agy usage --json`` payload for Gemini Models only.

    Matches the collector normalizer contract ``(provider, source, received_at,
    windows, reason)`` and emits ``wd.capacity-lane-view.v1`` ``$defs.window``
    objects. Non-Gemini groups (such as ``Claude and GPT models`` / ``3p-*``)
    are isolated in ``ignored_groups`` and never contribute to ``windows``.
    """
    received_utc = _aware_utc(received_at)
    received_at_iso = _format_utc(received_utc)

    if type(payload) is not dict:
        return _failed_usage(received_at_iso, "invalid_usage_payload")
    if payload.get("status") != "SUCCESS":
        return _failed_usage(received_at_iso, "usage_status_not_success")
    if not _has_zero_turn_and_tokens(payload):
        return _failed_usage(received_at_iso, "unexpected_model_turn")

    command = payload.get("command")
    if type(command) is not dict or command.get("name") != "usage":
        return _failed_usage(received_at_iso, "invalid_usage_command")
    data = command.get("data")
    if type(data) is not dict:
        return _failed_usage(received_at_iso, "missing_usage_data")
    groups = data.get("groups")
    if type(groups) is not list:
        return _failed_usage(received_at_iso, "missing_usage_groups")

    gemini_groups: list[dict[str, Any]] = []
    ignored_groups: list[str] = []
    for group in groups:
        if type(group) is not dict:
            return _failed_usage(received_at_iso, "invalid_group_object")
        group_name = group.get("name")
        if type(group_name) is not str or not group_name:
            return _failed_usage(received_at_iso, "invalid_group_name")
        if group_name == GEMINI_GROUP_NAME:
            gemini_groups.append(group)
        elif group_name not in ignored_groups:
            ignored_groups.append(group_name)

    if len(gemini_groups) != 1:
        return _failed_usage(
            received_at_iso,
            "gemini_group_missing_or_ambiguous",
            ignored_groups=ignored_groups,
        )

    buckets = gemini_groups[0].get("buckets")
    if type(buckets) is not list or not buckets:
        return _failed_usage(
            received_at_iso,
            "missing_gemini_buckets",
            ignored_groups=ignored_groups,
        )

    seen_ids: set[str] = set()
    by_name: dict[str, dict[str, Any]] = {}
    for bucket in buckets:
        bucket_id, window_obj, err = _normalize_bucket(bucket, received_at_iso)
        if err is not None:
            return _failed_usage(received_at_iso, err, ignored_groups=ignored_groups)
        if bucket_id is None or window_obj is None:
            continue
        if bucket_id in seen_ids:
            return _failed_usage(
                received_at_iso,
                "duplicate_gemini_window",
                ignored_groups=ignored_groups,
            )
        seen_ids.add(bucket_id)
        by_name[window_obj["name"]] = window_obj

    windows = [by_name[name] for name in _WINDOW_ORDER if name in by_name]
    if not windows:
        return _failed_usage(
            received_at_iso,
            "missing_gemini_buckets",
            ignored_groups=ignored_groups,
        )

    top_reason = (
        "window_validation_incomplete"
        if any(win["state"] == "unknown" for win in windows)
        else None
    )
    return {
        "provider": PROVIDER,
        "source": USAGE_SOURCE,
        "received_at": received_at_iso,
        "quota_group": GEMINI_GROUP_NAME,
        "ignored_groups": ignored_groups,
        "windows": windows,
        "execution_allowed": False,
        "reason": top_reason,
    }


def parse_agy_usage_bytes(
    raw: bytes,
    *,
    received_at: datetime,
    max_bytes: int = MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Decode bounded UTF-8 ``agy usage --json`` bytes and normalize them."""
    received_utc = _aware_utc(received_at)
    received_at_iso = _format_utc(received_utc)

    if type(max_bytes) is not int or max_bytes <= 0 or max_bytes > MAX_PAYLOAD_BYTES:
        raise ValueError("max_bytes must be a positive integer within MAX_PAYLOAD_BYTES")
    if not isinstance(raw, (bytes, bytearray)):
        return _failed_usage(received_at_iso, "invalid_raw_bytes")
    if len(raw) > max_bytes:
        return _failed_usage(received_at_iso, "payload_too_large")
    if not raw.strip():
        return _failed_usage(received_at_iso, "empty_usage_output")

    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return _failed_usage(received_at_iso, "invalid_utf8_output")

    try:
        decoded = _loads_strict(text)
    except ValueError as exc:
        if "duplicate JSON key" in str(exc):
            return _failed_usage(received_at_iso, "duplicate_json_key")
        if "invalid JSON constant" in str(exc):
            return _failed_usage(received_at_iso, "invalid_json_constant")
        return _failed_usage(received_at_iso, "malformed_json_output")

    if type(decoded) is not dict:
        return _failed_usage(received_at_iso, "invalid_usage_payload")
    return normalize_usage(decoded, received_at=received_utc)


def collect_gemini_usage(
    *,
    agy_executable: str,
    timeout_seconds: float = 20.0,
    clock: Callable[[], datetime] | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run read-only ``[agy_executable, 'usage', '--json']`` and normalize output.

    Zero model calls, no shell, no credential or ``.gemini`` file reads, and no
    raw stderr disclosure on failure.
    """
    if type(agy_executable) is not str or not agy_executable.strip() or "\x00" in agy_executable:
        raise ValueError("agy_executable must be a non-empty string without NUL bytes")
    if not _is_finite_number(timeout_seconds) or not (0.0 < float(timeout_seconds) <= MAX_TIMEOUT_SECONDS):
        raise ValueError("timeout_seconds must be a finite number in (0, 60]")

    def _now() -> datetime:
        return _aware_utc(datetime.now(timezone.utc) if clock is None else clock())

    exec_fn = subprocess.run if runner is None else runner
    try:
        completed = exec_fn(
            [agy_executable, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            timeout=float(timeout_seconds),
            check=False,
        )
    except FileNotFoundError:
        return _failed_usage(_format_utc(_now()), "agy_not_found")
    except subprocess.TimeoutExpired:
        return _failed_usage(_format_utc(_now()), "agy_timeout")
    except OSError:
        return _failed_usage(_format_utc(_now()), "agy_exec_error")

    received_utc = _now()
    received_at_iso = _format_utc(received_utc)
    returncode = getattr(completed, "returncode", None)
    if type(returncode) is not int or returncode != 0:
        return _failed_usage(received_at_iso, "agy_nonzero_exit")

    stdout = getattr(completed, "stdout", b"")
    if isinstance(stdout, str):
        stdout = stdout.encode("utf-8", errors="strict")
    return parse_agy_usage_bytes(stdout, received_at=received_utc)


def _profile_result(
    *,
    model: str | None,
    observed_at: str,
    freshness: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "model": model,
        "effort": None,
        "source": STREAM_INIT_SOURCE,
        "observed_at": observed_at,
        "freshness": freshness,
        "reason": reason,
    }


def _is_valid_model_id(value: Any) -> bool:
    if type(value) is not str or not value or len(value) > 128:
        return False
    if value.strip() != value:
        return False
    return all(32 <= ord(ch) < 127 for ch in value)


def parse_agy_stream_init(
    raw: bytes | str,
    *,
    received_at: datetime,
    max_bytes: int = MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Parse ``agy -p --output-format stream-json`` NDJSON offline for model readback.

    Returns a ``wd.capacity-lane-view.v1`` ``$defs.profile`` object. Because
    ``stream-json`` emits ``init.model`` without a separate effort enum field,
    ``effort`` is always ``None`` with ``reason="effort_not_separately_reported"``.
    """
    received_utc = _aware_utc(received_at)
    received_at_iso = _format_utc(received_utc)

    if type(max_bytes) is not int or max_bytes <= 0 or max_bytes > MAX_PAYLOAD_BYTES:
        raise ValueError("max_bytes must be a positive integer within MAX_PAYLOAD_BYTES")

    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > max_bytes:
            return _profile_result(
                model=None,
                observed_at=received_at_iso,
                freshness="unknown",
                reason="stream_payload_too_large",
            )
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return _profile_result(
                model=None,
                observed_at=received_at_iso,
                freshness="unknown",
                reason="stream_invalid_utf8",
            )
    elif type(raw) is str:
        encoded_len = len(raw.encode("utf-8"))
        if encoded_len > max_bytes:
            return _profile_result(
                model=None,
                observed_at=received_at_iso,
                freshness="unknown",
                reason="stream_payload_too_large",
            )
        text = raw
    else:
        return _profile_result(
            model=None,
            observed_at=received_at_iso,
            freshness="unknown",
            reason="stream_invalid_input",
        )

    lines = text.splitlines()
    if len(lines) > MAX_STREAM_LINES:
        return _profile_result(
            model=None,
            observed_at=received_at_iso,
            freshness="unknown",
            reason="stream_too_many_lines",
        )

    observed_models: list[str] = []
    saw_malformed = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = _loads_strict(stripped)
        except ValueError:
            saw_malformed = True
            continue
        if type(obj) is not dict or obj.get("event") != "init":
            continue
        init_obj = obj.get("init")
        if type(init_obj) is not dict:
            return _profile_result(
                model=None,
                observed_at=received_at_iso,
                freshness="unknown",
                reason="invalid_init_event",
            )
        model_id = init_obj.get("model")
        if not _is_valid_model_id(model_id):
            return _profile_result(
                model=None,
                observed_at=received_at_iso,
                freshness="unknown",
                reason="invalid_init_model",
            )
        observed_models.append(model_id)

    if not observed_models:
        return _profile_result(
            model=None,
            observed_at=received_at_iso,
            freshness="unknown",
            reason="stream_json_invalid" if saw_malformed else "init_event_missing",
        )
    if len(set(observed_models)) != 1:
        return _profile_result(
            model=None,
            observed_at=received_at_iso,
            freshness="unknown",
            reason="conflicting_init_events",
        )
    return _profile_result(
        model=observed_models[0],
        observed_at=received_at_iso,
        freshness="fresh",
        reason="effort_not_separately_reported",
    )
