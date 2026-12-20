#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Read-only Antigravity (agy) capacity usage helper for gemini-build-1.

This module is pure and read-only:
- Parses and normalizes ``agy usage --json`` output into the shared
  ``wd.capacity-lane-view.v1`` window shape (``normalize_usage`` /
  ``parse_agy_usage_bytes``).
- Optionally invokes ``[agy_executable, "usage", "--json"]`` with bounded
  timeout and output size (``collect_gemini_usage``). It NEVER runs an
  inference turn, NEVER reads credentials, and NEVER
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
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
import time
from typing import Any, Callable

PROVIDER = "gemini"
USAGE_SOURCE = "agy:usage"
STREAM_INIT_SOURCE = "agy:stream_json_init"
TRANSCRIPT_OBSERVED_SOURCE = "agy:transcript_planner_response"
GEMINI_GROUP_NAME = "Gemini Models"

_LOG_PREFIX = rb"I(\d{4}) (\d{2}:\d{2}:\d{2}\.\d{6}) +\d+ "
_SERVER_STARTED = re.compile(_LOG_PREFIX + rb"server\.go:\d+\] Starting language server process with pid (\d+)")
_SELECTED_OVERRIDE = re.compile(_LOG_PREFIX + rb"model_config_manager\.go:\d+\] Propagating selected model override to backend:(.*)")
_CONVERSATION_BOUND = re.compile(
    _LOG_PREFIX
    + rb"(?:server\.go:\d+\] (?:Created conversation|GetConversationDetail: found conversation"
    + rb"|Starting conversation update stream for|Sending user message to conversation)"
    + rb"|conversation_manager\.go:\d+\] (?:Streaming conversation|Forwarding user message to conversation)) "
    + rb"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?: .*)?"
)
_MAX_TRANSCRIPT_BYTES = 2 * 1024 * 1024


def _log_time(record, start):
    # Native log filenames and records use machine-local wall time and omit the year.
    # Reject ambiguous clocks instead of assigning evidence to the wrong instant.
    month_day, clock = (field.decode("ascii") for field in record.groups()[:2])
    year = start.astimezone().year
    if start.astimezone().month == 12 and month_day.startswith("01"):
        year += 1
    local = datetime.strptime(str(year) + month_day + clock, "%Y%m%d%H:%M:%S.%f")
    if local.replace(fold=0).astimezone() != local.replace(fold=1).astimezone():
        raise ValueError("ambiguous local timestamp")
    return local.astimezone(timezone.utc)


def read_native_profile(pid, started_at, *, now=None):
    """Return a timestamped requested label from this agy process's own diagnostic log."""
    if type(pid) is not int or pid <= 0 or not isinstance(started_at, str):
        return None
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if start.utcoffset() is None:
            return None
        start = start.astimezone(timezone.utc)
        now = now or datetime.now(timezone.utc)
        base = Path.home() / ".gemini" / "antigravity-cli" / "log"
        for component in (*reversed(base.parents), base):
            info = component.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return None
        profile = None
        matched = False
        for seconds in range(4):
            stamp = (start + timedelta(seconds=seconds)).astimezone()
            path = base / stamp.strftime("cli-%Y%m%d_%H%M%S.log")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
                return None
            with path.open("rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    return None
                if info.st_size <= 2 * 1024 * 1024:
                    data = stream.read(info.st_size)
                else:
                    # Preserve the PID header; model changes across the unread gap are unknown.
                    header = stream.read(64 * 1024).rpartition(b"\n")[0]
                    stream.seek(info.st_size - 256 * 1024)
                    tail = stream.read(256 * 1024).partition(b"\n")[2]
                    starts = [line for line in header.splitlines() if _SERVER_STARTED.fullmatch(line)]
                    data = b"\n".join([*starts, tail])
                if os.fstat(stream.fileno()).st_size < info.st_size or not os.path.samestat(info, path.lstat()):
                    return None
            if not data.endswith(b"\n"):
                return None
            own_log = False
            for line in data.splitlines():
                record = _SERVER_STARTED.fullmatch(line)
                if record:
                    if own_log:
                        return None
                    if int(record[3]) != pid:
                        break
                    if matched or not start <= _log_time(record, start) < start + timedelta(seconds=4):
                        return None
                    matched = own_log = True
                    continue
                record = _SELECTED_OVERRIDE.fullmatch(line) if own_log else None
                if record:
                    observed = _log_time(record, start)
                    if not start <= observed <= now:
                        return None
                    label = re.fullmatch(rb' label="([A-Za-z0-9][A-Za-z0-9 ._()/+-]{0,127})"', record[3])
                    profile = (dict(provider="gemini", native_pid=pid, model=label[1].decode("ascii"),
                                    effort=None, observed_at=observed.isoformat(), source="agy:selected_model_override")
                               if label else None)
        return profile
    except (OSError, ValueError, OverflowError):
        return None


def _is_plain_dir_chain(directory: Path) -> bool:
    for component in (*reversed(directory.parents), directory):
        info = component.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            return False
    return True


def _read_plain_bounded_file(path: Path, *, max_bytes: int) -> bytes | None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
        return None
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            return None
        if info.st_size <= max_bytes:
            data = stream.read(info.st_size)
        else:
            stream.seek(info.st_size - max_bytes)
            data = stream.read(max_bytes).partition(b"\n")[2]
        if os.fstat(stream.fileno()).st_size < info.st_size or not os.path.samestat(info, path.lstat()):
            return None
    if not data.endswith(b"\n"):
        return None
    return data


def _transcript_profile_result(
    *,
    model: str | None,
    observed_at: str,
    freshness: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "model": model,
        "effort": None,
        "source": TRANSCRIPT_OBSERVED_SOURCE,
        "observed_at": observed_at,
        "freshness": freshness,
        "reason": reason,
    }


def parse_agy_transcript_model(
    raw: bytes | str,
    *,
    started_at: datetime,
    now: datetime,
    max_bytes: int = _MAX_TRANSCRIPT_BYTES,
) -> dict[str, Any]:
    """Parse captured Antigravity ``transcript.jsonl`` NDJSON for observed model readback.

    Accepts only completed ``PLANNER_RESPONSE`` rows (``source == "MODEL"``,
    ``status == "DONE"``) whose ``created_at`` lies in ``[started_at, now]``.
    Never promotes requested model overrides and always keeps ``effort`` as ``None``.
    """
    start_utc = _aware_utc(started_at)
    now_utc = _aware_utc(now)
    now_iso = _format_utc(now_utc)
    if start_utc > now_utc:
        return _transcript_profile_result(
            model=None, observed_at=now_iso, freshness="unknown", reason="invalid_time_window",
        )
    if type(max_bytes) is not int or max_bytes <= 0 or max_bytes > _MAX_TRANSCRIPT_BYTES:
        raise ValueError("max_bytes must be a positive integer within _MAX_TRANSCRIPT_BYTES")

    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > max_bytes:
            return _transcript_profile_result(
                model=None, observed_at=now_iso, freshness="unknown", reason="transcript_payload_too_large",
            )
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return _transcript_profile_result(
                model=None, observed_at=now_iso, freshness="unknown", reason="transcript_invalid_utf8",
            )
    elif type(raw) is str:
        if len(raw.encode("utf-8")) > max_bytes:
            return _transcript_profile_result(
                model=None, observed_at=now_iso, freshness="unknown", reason="transcript_payload_too_large",
            )
        text = raw
    else:
        return _transcript_profile_result(
            model=None, observed_at=now_iso, freshness="unknown", reason="transcript_invalid_input",
        )

    latest_dt: datetime | None = None
    latest_model: str | None = None
    conflicting = False

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = _loads_strict(stripped)
        except ValueError:
            return _transcript_profile_result(
                model=None, observed_at=now_iso, freshness="unknown", reason="transcript_json_invalid",
            )
        if type(obj) is not dict:
            return _transcript_profile_result(
                model=None, observed_at=now_iso, freshness="unknown", reason="transcript_json_invalid",
            )
        if obj.get("type") != "PLANNER_RESPONSE" or obj.get("source") != "MODEL" or obj.get("status") != "DONE":
            continue
        created_dt = _parse_iso_utc(obj.get("created_at"))
        if created_dt is None:
            return _transcript_profile_result(
                model=None, observed_at=now_iso, freshness="unknown", reason="invalid_transcript_timestamp",
            )
        if created_dt > now_utc:
            return _transcript_profile_result(
                model=None, observed_at=now_iso, freshness="unknown", reason="future_transcript_timestamp",
            )
        if created_dt < start_utc:
            continue
        model_id = obj.get("model")
        if not _is_valid_model_id(model_id):
            return _transcript_profile_result(
                model=None, observed_at=now_iso, freshness="unknown", reason="invalid_transcript_model",
            )
        if latest_dt is None or created_dt > latest_dt:
            latest_dt = created_dt
            latest_model = model_id
            conflicting = False
        elif created_dt == latest_dt and model_id != latest_model:
            latest_model = None
            conflicting = True

    if conflicting:
        return _transcript_profile_result(
            model=None, observed_at=now_iso, freshness="unknown", reason="conflicting_transcript_models",
        )
    if latest_dt is None or latest_model is None:
        return _transcript_profile_result(
            model=None,
            observed_at=now_iso,
            freshness="unknown",
            reason="transcript_model_missing",
        )
    return _transcript_profile_result(
        model=latest_model,
        observed_at=_format_utc(latest_dt),
        freshness="fresh",
        reason="effort_not_separately_reported",
    )


def read_native_observed_model(pid, started_at, *, now=None):
    """Return observed runtime model from the bound agy process's own transcript.jsonl.

    Binds ``pid`` and ``started_at`` via the process's ``cli-*.log`` to its active
    conversation UUID, then reads only completed ``PLANNER_RESPONSE`` records from
    ``brain/<conversation_id>/.system_generated/logs/transcript.jsonl``.
    Never promotes ``agy:selected_model_override`` to observed model.
    """
    if type(pid) is not int or pid <= 0 or not isinstance(started_at, str):
        return None
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if start.utcoffset() is None:
            return None
        start = start.astimezone(timezone.utc)
        now_utc = _aware_utc(now) if now is not None else datetime.now(timezone.utc)
        if start > now_utc:
            return None
        root = Path.home() / ".gemini" / "antigravity-cli"
        log_dir = root / "log"
        if not _is_plain_dir_chain(log_dir):
            return None

        matched = False
        conversation_id = None
        conv_span_start = None
        for seconds in range(4):
            stamp = (start + timedelta(seconds=seconds)).astimezone()
            path = log_dir / stamp.strftime("cli-%Y%m%d_%H%M%S.log")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x400:
                return None
            truncated = False
            with path.open("rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    return None
                if info.st_size <= 2 * 1024 * 1024:
                    data = stream.read(info.st_size)
                else:
                    truncated = True
                    header = stream.read(64 * 1024).rpartition(b"\n")[0]
                    stream.seek(info.st_size - 256 * 1024)
                    tail = stream.read(256 * 1024).partition(b"\n")[2]
                    starts = [
                        line for line in header.splitlines()
                        if _SERVER_STARTED.fullmatch(line)
                    ]
                    data = b"\n".join([*starts, tail])
                if os.fstat(stream.fileno()).st_size < info.st_size or not os.path.samestat(info, path.lstat()):
                    return None
            if not data.endswith(b"\n"):
                return None
            own_log = False
            server_started_at = None
            conv_events: list[tuple[datetime, str]] = []
            for line in data.splitlines():
                record = _SERVER_STARTED.fullmatch(line)
                if record:
                    if own_log:
                        return None
                    if int(record[3]) != pid:
                        break
                    srv_time = _log_time(record, start)
                    if matched or not start <= srv_time < start + timedelta(seconds=4):
                        return None
                    matched = own_log = True
                    server_started_at = srv_time
                    continue
                record = _CONVERSATION_BOUND.fullmatch(line) if own_log else None
                if record:
                    observed = _log_time(record, start)
                    if server_started_at is None or not server_started_at <= observed <= now_utc:
                        return None
                    if conv_events and observed < conv_events[-1][0]:
                        return None
                    cid = record[3].decode("ascii")
                    if conv_events and observed == conv_events[-1][0] and cid != conv_events[-1][1]:
                        return None
                    conv_events.append((observed, cid))
            if own_log:
                if not conv_events:
                    return None
                active_cid = conv_events[-1][1]
                # Fail closed if a truncated log has no unambiguous active span in the bounded tail.
                if truncated and len({cid for _, cid in conv_events}) > 1:
                    return None
                span_start = conv_events[-1][0]
                for obs_ts, obs_cid in reversed(conv_events[:-1]):
                    if obs_cid != active_cid:
                        break
                    span_start = obs_ts
                conversation_id = active_cid
                conv_span_start = span_start

        if not matched or not conversation_id or conv_span_start is None:
            return None

        transcript_dir = root / "brain" / conversation_id / ".system_generated" / "logs"
        if not _is_plain_dir_chain(transcript_dir):
            return None
        transcript_path = transcript_dir / "transcript.jsonl"
        raw = _read_plain_bounded_file(transcript_path, max_bytes=_MAX_TRANSCRIPT_BYTES)
        if raw is None:
            return None

        profile = parse_agy_transcript_model(raw, started_at=conv_span_start, now=now_utc)
        if profile["freshness"] != "fresh" or not profile["model"]:
            return None
        return {
            "provider": PROVIDER,
            "native_pid": pid,
            "conversation_id": conversation_id,
            "model": profile["model"],
            "effort": None,
            "observed_at": profile["observed_at"],
            "source": TRANSCRIPT_OBSERVED_SOURCE,
            "reason": profile["reason"],
        }
    except (OSError, ValueError, OverflowError):
        return None

MAX_PAYLOAD_BYTES = 256 * 1024
MAX_ERROR_BYTES = 4096
READ_CHUNK_BYTES = 8192
MAX_STREAM_LINES = 4096
MAX_TIMEOUT_SECONDS = 60.0
READER_JOIN_GRACE_SECONDS = 0.05
JOB_DRAIN_TIMEOUT_SECONDS = 5.0
_CLASSIFIER_REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")

_WIN_CREATE_NO_WINDOW = 0x08000000
_WIN_CREATE_SUSPENDED = 0x00000004
_WIN_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_WIN_STARTF_USESTDHANDLES = 0x00000100
_WIN_HANDLE_FLAG_INHERIT = 0x00000001
_WIN_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_WIN_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_WIN_JOB_INFO_BASIC_ACCOUNTING = 1
_WIN_JOB_INFO_BASIC_PROCESS_ID_LIST = 3
_WIN_JOB_INFO_ASSOCIATE_COMPLETION_PORT = 7
_WIN_JOB_INFO_EXTENDED_LIMIT = 9
_WIN_JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO = 4
_WIN_GENERIC_READ = 0x80000000
_WIN_GENERIC_WRITE = 0x40000000
_WIN_FILE_SHARE_READ = 0x00000001
_WIN_FILE_SHARE_WRITE = 0x00000002
_WIN_OPEN_EXISTING = 3
_WIN_FILE_ATTRIBUTE_NORMAL = 0x00000080
_WIN_SYNCHRONIZE = 0x00100000
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_WAIT_OBJECT_0 = 0x00000000
_WIN_WAIT_TIMEOUT = 0x00000102
_WIN_INFINITE = 0xFFFFFFFF
_WIN_RESUME_FAILED = 0xFFFFFFFF
_WIN_ERROR_FILE_NOT_FOUND = 2
_WIN_ERROR_PATH_NOT_FOUND = 3
_WIN_ERROR_INVALID_PARAMETER = 87
_WIN_ERROR_MORE_DATA = 234
_WIN_MAX_JOB_PIDS = 4096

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
    if type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    return False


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


def _check_zero_turn_and_tokens(payload: dict[str, Any]) -> str | None:
    """Hard guard: reject unrecognized usage format or any non-zero model turn."""
    if "num_turns" not in payload:
        return "usage_format_unrecognized"
    num_turns = payload["num_turns"]
    if type(num_turns) is not int:
        return "usage_format_unrecognized"
    if num_turns != 0:
        return "unexpected_model_turn"
    usage = payload.get("usage")
    if type(usage) is not dict or "total_tokens" not in usage:
        return "usage_format_unrecognized"
    total = usage["total_tokens"]
    if type(total) is not int:
        return "usage_format_unrecognized"
    if total != 0:
        return "unexpected_model_turn"
    for field in _USAGE_TOKEN_FIELDS:
        if field in usage:
            val = usage[field]
            if type(val) is not int:
                return "usage_format_unrecognized"
            if val != 0:
                return "unexpected_model_turn"
    return None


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
    if not _is_finite_number(frac) or not (0 <= frac <= 1):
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
    turn_err = _check_zero_turn_and_tokens(payload)
    if turn_err is not None:
        return _failed_usage(received_at_iso, turn_err)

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


def _build_win32_kernel32() -> Any:
    """Configure kernel32 Win32 process/job APIs (mirrors Invoke-WdLaneTurnLoop.ps1)."""
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    api.CreateJobObjectW.restype = wintypes.HANDLE
    api.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    api.SetInformationJobObject.restype = wintypes.BOOL
    api.QueryInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    api.QueryInformationJobObject.restype = wintypes.BOOL
    api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    api.AssignProcessToJobObject.restype = wintypes.BOOL
    api.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    api.TerminateJobObject.restype = wintypes.BOOL
    api.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    api.CreateFileW.restype = wintypes.HANDLE
    api.SetHandleInformation.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
    api.SetHandleInformation.restype = wintypes.BOOL
    api.InitializeProcThreadAttributeList.argtypes = (
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t),
    )
    api.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    api.UpdateProcThreadAttribute.argtypes = (
        wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t, wintypes.LPVOID,
        ctypes.c_size_t, wintypes.LPVOID, wintypes.LPVOID,
    )
    api.UpdateProcThreadAttribute.restype = wintypes.BOOL
    api.DeleteProcThreadAttributeList.argtypes = (wintypes.LPVOID,)
    api.DeleteProcThreadAttributeList.restype = None
    api.CreateProcessW.argtypes = (
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID,
        wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
        wintypes.LPVOID, wintypes.LPVOID,
    )
    api.CreateProcessW.restype = wintypes.BOOL
    api.ResumeThread.argtypes = (wintypes.HANDLE,)
    api.ResumeThread.restype = wintypes.DWORD
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    api.GetExitCodeProcess.restype = wintypes.BOOL
    api.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    api.TerminateProcess.restype = wintypes.BOOL
    api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    api.OpenProcess.restype = wintypes.HANDLE
    api.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    api.IsProcessInJob.restype = wintypes.BOOL
    api.CreateIoCompletionPort.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.c_size_t, wintypes.DWORD)
    api.CreateIoCompletionPort.restype = wintypes.HANDLE
    api.GetQueuedCompletionStatus.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(wintypes.LPVOID),
        wintypes.DWORD,
    )
    api.GetQueuedCompletionStatus.restype = wintypes.BOOL
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.CloseHandle.restype = wintypes.BOOL
    return api


_WIN32_KERNEL32: Any = None


def _get_win32_kernel32() -> Any:
    global _WIN32_KERNEL32
    if _WIN32_KERNEL32 is None:
        _WIN32_KERNEL32 = _build_win32_kernel32()
    return _WIN32_KERNEL32


def _win32_last_error(api: Any) -> int:
    import ctypes

    getter = getattr(api, "get_last_error", None)
    if callable(getter):
        return int(getter())
    return int(ctypes.get_last_error())


class _WindowsContainedUsageProcess:
    """Windows Job-Object-contained process for Gemini quota queries only.

    Creates the child suspended with an explicit stdio-only handle list,
    assigns it to an owned Job Object (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``
    without breakaway) before resuming the primary thread, and on cleanup
    terminates the job and confirms every process in the job has exited
    before returning.
    """

    def __init__(
        self,
        cmd: list[str],
        *,
        capture_stderr: bool,
        api: Any | None = None,
    ) -> None:
        import ctypes
        from ctypes import wintypes
        import msvcrt

        class _SecurityAttributes(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", wintypes.LPVOID),
                ("bInheritHandle", wintypes.BOOL),
            ]

        class _StartupInfoW(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD),
                ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD),
                ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD),
                ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE),
            ]

        class _StartupInfoExW(ctypes.Structure):
            _fields_ = [
                ("StartupInfo", _StartupInfoW),
                ("lpAttributeList", wintypes.LPVOID),
            ]

        class _ProcessInformation(ctypes.Structure):
            _fields_ = [
                ("hProcess", wintypes.HANDLE),
                ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_uint64)
                for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )
            ]

        class _BasicLimitInfo(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _ExtendedLimitInfo(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimitInfo),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        class _AssociateCompletionPort(ctypes.Structure):
            _fields_ = [
                ("CompletionKey", wintypes.LPVOID),
                ("CompletionPort", wintypes.HANDLE),
            ]

        class _AccountingInfo(ctypes.Structure):
            _fields_ = [
                ("TotalUserTime", ctypes.c_int64),
                ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64),
                ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD),
                ("TotalTerminatedProcesses", wintypes.DWORD),
            ]

        self._ctypes = ctypes
        self._wintypes = wintypes
        self._AccountingInfo = _AccountingInfo
        self._cmd = list(cmd)
        self._api = _get_win32_kernel32() if api is None else api
        self._job: int | None = None
        self._iocp: int | None = None
        self._job_zero_seen = False
        self._process: int | None = None
        self.pid: int | None = None
        self.returncode: int | None = None
        self.stdout: Any = None
        self.stderr: Any = None

        invalid_handle = ctypes.c_void_p(-1).value
        nul_handle: int | None = None
        out_r_fd: int | None = None
        out_w_fd: int | None = None
        err_r_fd: int | None = None
        err_w_fd: int | None = None
        thread_handle: int | None = None
        attr_buf: Any = None
        attr_initialized = False

        try:
            job = self._api.CreateJobObjectW(None, None)
            if not job or job == invalid_handle:
                raise OSError(_win32_last_error(self._api), "CreateJobObjectW failed")
            self._job = int(job)

            limits = _ExtendedLimitInfo()
            limits.BasicLimitInformation.LimitFlags = _WIN_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self._api.SetInformationJobObject(
                self._job, _WIN_JOB_INFO_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits),
            ):
                raise OSError(_win32_last_error(self._api), "SetInformationJobObject failed")

            iocp = self._api.CreateIoCompletionPort(invalid_handle, None, 0, 1)
            if not iocp or iocp == invalid_handle:
                raise OSError(_win32_last_error(self._api), "CreateIoCompletionPort failed")
            self._iocp = int(iocp)

            assoc = _AssociateCompletionPort(CompletionKey=ctypes.c_void_p(1), CompletionPort=self._iocp)
            if not self._api.SetInformationJobObject(
                self._job,
                _WIN_JOB_INFO_ASSOCIATE_COMPLETION_PORT,
                ctypes.byref(assoc),
                ctypes.sizeof(assoc),
            ):
                raise OSError(_win32_last_error(self._api), "SetInformationJobObject(IOCP) failed")

            sa_inherit = _SecurityAttributes(
                nLength=ctypes.sizeof(_SecurityAttributes),
                lpSecurityDescriptor=None,
                bInheritHandle=1,
            )
            nul = self._api.CreateFileW(
                "NUL",
                _WIN_GENERIC_READ | _WIN_GENERIC_WRITE,
                _WIN_FILE_SHARE_READ | _WIN_FILE_SHARE_WRITE,
                ctypes.byref(sa_inherit),
                _WIN_OPEN_EXISTING,
                _WIN_FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if not nul or nul == invalid_handle:
                raise OSError(_win32_last_error(self._api), "CreateFileW(NUL) failed")
            nul_handle = int(nul)

            out_r_fd, out_w_fd = os.pipe()
            out_w_handle = int(msvcrt.get_osfhandle(out_w_fd))
            if not self._api.SetHandleInformation(out_w_handle, _WIN_HANDLE_FLAG_INHERIT, _WIN_HANDLE_FLAG_INHERIT):
                raise OSError(_win32_last_error(self._api), "SetHandleInformation(stdout) failed")

            if capture_stderr:
                err_r_fd, err_w_fd = os.pipe()
                err_w_handle = int(msvcrt.get_osfhandle(err_w_fd))
                if not self._api.SetHandleInformation(
                    err_w_handle, _WIN_HANDLE_FLAG_INHERIT, _WIN_HANDLE_FLAG_INHERIT,
                ):
                    raise OSError(_win32_last_error(self._api), "SetHandleInformation(stderr) failed")
            else:
                err_w_handle = nul_handle

            inherit_list = list(dict.fromkeys([nul_handle, out_w_handle, err_w_handle]))
            handle_array = (wintypes.HANDLE * len(inherit_list))(*inherit_list)
            attr_size = ctypes.c_size_t(0)
            self._api.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
            if attr_size.value == 0:
                raise OSError(_win32_last_error(self._api), "InitializeProcThreadAttributeList size failed")
            attr_buf = ctypes.create_string_buffer(attr_size.value)
            if not self._api.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
                raise OSError(_win32_last_error(self._api), "InitializeProcThreadAttributeList failed")
            attr_initialized = True
            if not self._api.UpdateProcThreadAttribute(
                attr_buf,
                0,
                _WIN_PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                handle_array,
                ctypes.sizeof(handle_array),
                None,
                None,
            ):
                raise OSError(_win32_last_error(self._api), "UpdateProcThreadAttribute failed")

            siex = _StartupInfoExW()
            siex.StartupInfo.cb = ctypes.sizeof(_StartupInfoExW)
            siex.StartupInfo.dwFlags = _WIN_STARTF_USESTDHANDLES
            siex.StartupInfo.hStdInput = nul_handle
            siex.StartupInfo.hStdOutput = out_w_handle
            siex.StartupInfo.hStdError = err_w_handle
            siex.lpAttributeList = ctypes.cast(attr_buf, wintypes.LPVOID)

            cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(self._cmd))
            pi = _ProcessInformation()
            creation_flags = (
                _WIN_CREATE_NO_WINDOW | _WIN_CREATE_SUSPENDED | _WIN_EXTENDED_STARTUPINFO_PRESENT
            )
            ok = self._api.CreateProcessW(
                self._cmd[0],
                cmdline,
                None,
                None,
                True,
                creation_flags,
                None,
                None,
                ctypes.byref(siex),
                ctypes.byref(pi),
            )
            if not ok:
                err_code = _win32_last_error(self._api)
                if err_code in (_WIN_ERROR_FILE_NOT_FOUND, _WIN_ERROR_PATH_NOT_FOUND):
                    raise FileNotFoundError(err_code, "executable not found", self._cmd[0])
                raise OSError(err_code, "CreateProcessW failed")

            self._process = int(pi.hProcess)
            thread_handle = int(pi.hThread)
            self.pid = int(pi.dwProcessId)

            if not self._api.AssignProcessToJobObject(self._job, self._process):
                raise OSError(_win32_last_error(self._api), "AssignProcessToJobObject failed")

            if int(self._api.ResumeThread(thread_handle)) == _WIN_RESUME_FAILED:
                raise OSError(_win32_last_error(self._api), "ResumeThread failed")

            self.stdout = os.fdopen(out_r_fd, "rb")
            out_r_fd = None
            if err_r_fd is not None:
                self.stderr = os.fdopen(err_r_fd, "rb")
                err_r_fd = None
        except Exception:
            if self._process is not None:
                try:
                    self._api.TerminateProcess(self._process, 125)
                    self._api.WaitForSingleObject(self._process, 5000)
                except Exception:  # noqa: BLE001
                    pass
            if self._job is not None:
                try:
                    self._api.TerminateJobObject(self._job, 125)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self._api.CloseHandle(self._job)
                except Exception:  # noqa: BLE001
                    pass
                self._job = None
            if self._iocp is not None:
                try:
                    self._api.CloseHandle(self._iocp)
                except Exception:  # noqa: BLE001
                    pass
                self._iocp = None
            if self._process is not None:
                try:
                    self._api.CloseHandle(self._process)
                except Exception:  # noqa: BLE001
                    pass
                self._process = None
            for stream in (self.stdout, self.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            self.stdout = None
            self.stderr = None
            for fd in (out_r_fd, err_r_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            raise
        finally:
            if attr_initialized and attr_buf is not None:
                try:
                    self._api.DeleteProcThreadAttributeList(attr_buf)
                except Exception:  # noqa: BLE001
                    pass
            if thread_handle is not None:
                try:
                    self._api.CloseHandle(thread_handle)
                except Exception:  # noqa: BLE001
                    pass
            if nul_handle is not None:
                try:
                    self._api.CloseHandle(nul_handle)
                except Exception:  # noqa: BLE001
                    pass
            for fd in (out_w_fd, err_w_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def _read_exit_code(self) -> int:
        code = self._wintypes.DWORD(0)
        if not self._api.GetExitCodeProcess(self._process, self._ctypes.byref(code)):
            raise OSError(_win32_last_error(self._api), "GetExitCodeProcess failed")
        self.returncode = int(code.value)
        return self.returncode

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        if self._process is None:
            return None
        res = int(self._api.WaitForSingleObject(self._process, 0))
        if res == _WIN_WAIT_TIMEOUT:
            return None
        if res != _WIN_WAIT_OBJECT_0:
            raise OSError(_win32_last_error(self._api), "WaitForSingleObject failed")
        return self._read_exit_code()

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is not None:
            return self.returncode
        if self._process is None:
            raise OSError("process handle closed")
        ms = _WIN_INFINITE if timeout is None else max(0, int(math.ceil(timeout * 1000.0)))
        res = int(self._api.WaitForSingleObject(self._process, ms))
        if res == _WIN_WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(self._cmd, timeout if timeout is not None else 0.0)
        if res != _WIN_WAIT_OBJECT_0:
            raise OSError(_win32_last_error(self._api), "WaitForSingleObject failed")
        return self._read_exit_code()

    def kill(self) -> None:
        killed_job = False
        if self._job is not None:
            try:
                killed_job = bool(self._api.TerminateJobObject(self._job, 1))
            except Exception:  # noqa: BLE001
                killed_job = False
        if not killed_job and self._process is not None:
            try:
                self._api.TerminateProcess(self._process, 1)
            except Exception:  # noqa: BLE001
                pass

    def _query_job_pids(self) -> tuple[list[int], bool]:
        if self._job is None:
            return [], True
        ctypes = self._ctypes
        wintypes = self._wintypes
        capacity = 64
        while capacity <= _WIN_MAX_JOB_PIDS:
            class _PidList(ctypes.Structure):
                _fields_ = [
                    ("NumberOfAssignedProcesses", wintypes.DWORD),
                    ("NumberOfProcessIdsInList", wintypes.DWORD),
                    ("ProcessIdList", ctypes.c_size_t * capacity),
                ]

            buf = _PidList()
            ok = bool(
                self._api.QueryInformationJobObject(
                    self._job, _WIN_JOB_INFO_BASIC_PROCESS_ID_LIST,
                    ctypes.byref(buf), ctypes.sizeof(buf), None,
                )
            )
            if ok:
                count = min(int(buf.NumberOfProcessIdsInList), capacity)
                return [int(buf.ProcessIdList[i]) for i in range(count)], True
            err = _win32_last_error(self._api)
            if err == _WIN_ERROR_MORE_DATA and capacity < _WIN_MAX_JOB_PIDS:
                needed = max(capacity * 2, int(buf.NumberOfAssignedProcesses) + 16)
                capacity = min(_WIN_MAX_JOB_PIDS, needed)
                continue
            return [], False
        return [], False

    def _snapshot_job_handles(self) -> tuple[list[int], bool]:
        """Open SYNCHRONIZE handles for currently assigned job PIDs before TerminateJobObject."""
        if self._job is None:
            return [], True
        pids, pid_ok = self._query_job_pids()
        if not pid_ok:
            return [], False
        handles: list[int] = []
        ctypes = self._ctypes
        wintypes = self._wintypes
        for pid in pids:
            h_child = self._api.OpenProcess(
                _WIN_SYNCHRONIZE | _WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, pid,
            )
            if not h_child:
                err = _win32_last_error(self._api)
                if err == _WIN_ERROR_INVALID_PARAMETER:
                    continue
                for h in handles:
                    try:
                        self._api.CloseHandle(h)
                    except Exception:  # noqa: BLE001
                        pass
                return [], False
            in_job = wintypes.BOOL(0)
            if self._api.IsProcessInJob(h_child, self._job, ctypes.byref(in_job)) and in_job.value:
                handles.append(int(h_child))
            else:
                try:
                    self._api.CloseHandle(h_child)
                except Exception:  # noqa: BLE001
                    pass
        return handles, True

    def close_and_drain(self, timeout: float = JOB_DRAIN_TIMEOUT_SECONDS) -> bool:
        """Terminate all job descendants and confirm every process has exited before closing handles."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        term_ok = True
        root_exited = True
        drained = False
        child_handles: list[int] = []

        try:
            ctypes = self._ctypes
            wintypes = self._wintypes

            # Snapshot live descendant handles BEFORE TerminateJobObject, because
            # Windows removes terminating PIDs from BasicProcessIdList before
            # their kernel process handles finish signaling.
            child_handles, snap_ok = self._snapshot_job_handles()
            if not snap_ok:
                term_ok = False

            if self._job is not None:
                if not self._api.TerminateJobObject(self._job, 1):
                    term_ok = False

            if self._process is not None:
                if not term_ok:
                    try:
                        self._api.TerminateProcess(self._process, 1)
                    except Exception:  # noqa: BLE001
                        pass
                rem_ms = max(0, int(math.ceil((deadline - time.monotonic()) * 1000.0)))
                res = int(self._api.WaitForSingleObject(self._process, rem_ms))
                root_exited = res == _WIN_WAIT_OBJECT_0
                if root_exited and self.returncode is None:
                    try:
                        self._read_exit_code()
                    except OSError:
                        pass

            # Wait for every pre-termination contained descendant handle to signal exit.
            children_exited = True
            for h_child in child_handles:
                rem_ms = max(0, int(math.ceil((deadline - time.monotonic()) * 1000.0)))
                if int(self._api.WaitForSingleObject(h_child, rem_ms)) != _WIN_WAIT_OBJECT_0:
                    children_exited = False

            # Wait for the kernel JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO notification on our IOCP,
            # which guarantees even grandchildren spawned immediately before TerminateJobObject
            # have completed kernel exit teardown.
            if self._iocp is not None and not self._job_zero_seen:
                while True:
                    rem_ms = max(0, int(math.ceil((deadline - time.monotonic()) * 1000.0)))
                    msg_id = wintypes.DWORD(0)
                    comp_key = ctypes.c_size_t(0)
                    overlapped = wintypes.LPVOID(0)
                    got = bool(
                        self._api.GetQueuedCompletionStatus(
                            self._iocp,
                            ctypes.byref(msg_id),
                            ctypes.byref(comp_key),
                            ctypes.byref(overlapped),
                            rem_ms,
                        )
                    )
                    if not got:
                        break
                    if int(msg_id.value) == _WIN_JOB_OBJECT_MSG_ACTIVE_PROCESS_ZERO:
                        self._job_zero_seen = True
                        break
                    if time.monotonic() >= deadline:
                        break

            if self._job is None:
                drained = root_exited and children_exited
            else:
                acct = self._AccountingInfo()
                acct_ok = bool(
                    self._api.QueryInformationJobObject(
                        self._job, _WIN_JOB_INFO_BASIC_ACCOUNTING,
                        ctypes.byref(acct), ctypes.sizeof(acct), None,
                    )
                )
                drained = bool(
                    acct_ok
                    and int(acct.ActiveProcesses) == 0
                    and children_exited
                    and (self._iocp is None or self._job_zero_seen)
                )
        except OSError:
            term_ok = False
            drained = False
        finally:
            for h_child in child_handles:
                try:
                    self._api.CloseHandle(h_child)
                except Exception:  # noqa: BLE001
                    pass
            if self._iocp is not None:
                try:
                    self._api.CloseHandle(self._iocp)
                except Exception:  # noqa: BLE001
                    pass
                self._iocp = None
            if self._job is not None:
                try:
                    self._api.CloseHandle(self._job)
                except Exception:  # noqa: BLE001
                    pass
                self._job = None
            if self._process is not None:
                try:
                    self._api.CloseHandle(self._process)
                except Exception:  # noqa: BLE001
                    pass
                self._process = None

        return bool(term_ok and root_exited and drained)


def _kill_and_reap(proc: Any) -> None:
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        pass


def collect_gemini_usage(
    *,
    agy_executable: str,
    timeout_seconds: float = 20.0,
    max_bytes: int = MAX_PAYLOAD_BYTES,
    clock: Callable[[], datetime] | None = None,
    popen: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run read-only ``[agy_executable, 'usage', '--json']`` and normalize output.

    Enforces a streaming byte cap (reads at most ``max_bytes + 1`` bytes in
    chunks, killing the child immediately if exceeded), discards stderr to
    ``DEVNULL``, closes stdin, uses ``shell=False``, makes zero model calls,
    and reads no credentials or ``.gemini`` files. On Windows, contains the
    child process tree in a dedicated Job Object when spawning directly.
    """
    raw, reason = read_usage_json(
        agy_executable,
        timeout_seconds=timeout_seconds,
        max_bytes=max_bytes,
        popen=popen,
        contain_children=(popen is None),
    )
    received = _aware_utc(datetime.now(timezone.utc) if clock is None else clock())
    if reason:
        return _failed_usage(_format_utc(received), reason if reason == "payload_too_large" else "agy_" + reason)
    return parse_agy_usage_bytes(raw, received_at=received, max_bytes=max_bytes)


def read_usage_json(
    executable: str, *, timeout_seconds: float = 20.0, max_bytes: int = MAX_PAYLOAD_BYTES,
    popen: Callable[..., Any] | None = None,
    classify_nonzero_exit: Callable[[int, bytes, bytes], str | None] | None = None,
    contain_children: bool = False,
) -> tuple[bytes, str | None]:
    """Read only the native usage subcommand, with the same stream bound for either worker.

    When ``classify_nonzero_exit`` is supplied, stderr is drained in a bounded pipe
    and inspected in-memory on non-zero exit to return a bounded reason token only;
    raw stderr is never returned or stored. By default stderr goes to ``DEVNULL``.

    When ``contain_children`` is True on Windows (used for Gemini only), the child
    is created suspended, assigned to a dedicated Win32 Job Object
    (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` without breakaway) before resuming,
    and all processes in the job are terminated and confirmed exited before this
    function returns. If the interpreter cannot import that containment (for
    example a private CPython 3.14 runtime without ``ctypes._layout``, which every
    ctypes Structure needs there), no child is started and the reason is
    ``containment_import_error``.
    """
    if type(executable) is not str or not executable.strip() or "\x00" in executable:
        raise ValueError("executable must be a non-empty string without NUL bytes")
    if not _is_finite_number(timeout_seconds) or not (0 < timeout_seconds <= MAX_TIMEOUT_SECONDS):
        raise ValueError("timeout_seconds must be a finite number in (0, 60]")
    if type(max_bytes) is not int or max_bytes <= 0 or max_bytes > MAX_PAYLOAD_BYTES:
        raise ValueError("max_bytes must be a positive integer within MAX_PAYLOAD_BYTES")
    if classify_nonzero_exit is not None and not callable(classify_nonzero_exit):
        raise ValueError("classify_nonzero_exit must be callable or None")
    if type(contain_children) is not bool:
        raise ValueError("contain_children must be a bool")

    timeout_f = float(timeout_seconds)
    capture_stderr = classify_nonzero_exit is not None
    contained_proc: _WindowsContainedUsageProcess | None = None

    if contain_children and popen is None and os.name == "nt":
        try:
            contained_proc = _WindowsContainedUsageProcess(
                [executable, "usage", "--json"],
                capture_stderr=capture_stderr,
            )
            proc: Any = contained_proc
        except FileNotFoundError:
            return b"", "not_found"
        except ImportError:
            # Only the containment's ctypes, ctypes.wintypes and msvcrt imports (and the
            # Structure layouts they define) raise this, before any handle or child
            # exists. The executable never ran.
            return b"", "containment_import_error"
        except OSError:
            return b"", "exec_error"
    else:
        popen_fn = subprocess.Popen if popen is None else popen
        try:
            proc = popen_fn(
                [executable, "usage", "--json"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError:
            return b"", "not_found"
        except OSError:
            return b"", "exec_error"

    stdout_pipe = getattr(proc, "stdout", None)
    if stdout_pipe is None:
        _kill_and_reap(proc)
        if contained_proc is not None:
            contained_proc.close_and_drain()
        return b"", "exec_error"
    stderr_pipe = getattr(proc, "stderr", None) if capture_stderr else None

    limit_plus_one = max_bytes + 1
    chunks: list[bytes] = []
    state = {"exceeded": False, "read_error": False}
    err_chunks: list[bytes] = []
    err_state = {"exceeded": False, "read_error": False}

    def _reader() -> None:
        total = 0
        try:
            while True:
                want = min(READ_CHUNK_BYTES, limit_plus_one - total)
                if want <= 0:
                    state["exceeded"] = True
                    break
                chunk = stdout_pipe.read(want)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray)):
                    state["read_error"] = True
                    break
                chunk_bytes = bytes(chunk)
                total += len(chunk_bytes)
                if total > max_bytes:
                    state["exceeded"] = True
                    break
                chunks.append(chunk_bytes)
        except (OSError, ValueError):
            state["read_error"] = True
        finally:
            try:
                stdout_pipe.close()
            except (OSError, ValueError):
                pass

    def _stderr_reader() -> None:
        total = 0
        kept = 0
        try:
            while True:
                want = min(READ_CHUNK_BYTES, limit_plus_one - total)
                if want <= 0:
                    err_state["exceeded"] = True
                    break
                chunk = stderr_pipe.read(want)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray)):
                    err_state["read_error"] = True
                    break
                chunk_bytes = bytes(chunk)
                total += len(chunk_bytes)
                if kept < MAX_ERROR_BYTES:
                    take = chunk_bytes[: MAX_ERROR_BYTES - kept]
                    err_chunks.append(take)
                    kept += len(take)
                if total > max_bytes:
                    err_state["exceeded"] = True
                    break
        except (OSError, ValueError):
            err_state["read_error"] = True
        finally:
            try:
                stderr_pipe.close()
            except (OSError, ValueError):
                pass

    deadline = time.monotonic() + timeout_f
    reader_thread = threading.Thread(target=_reader, daemon=True)
    stderr_thread = threading.Thread(target=_stderr_reader, daemon=True) if stderr_pipe is not None else None
    reader_started = False
    stderr_started = False
    cleanup_ok = True
    try:
        reader_thread.start()
        reader_started = True
        if stderr_thread is not None:
            stderr_thread.start()
            stderr_started = True
        reader_thread.join(timeout=timeout_f)
        if stderr_thread is not None:
            stderr_thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if reader_thread.is_alive() or (stderr_thread is not None and stderr_thread.is_alive()):
            _kill_and_reap(proc)
            # Each reader is the sole closer once started: never close a buffered
            # pipe from the calling thread while read() may still hold its lock.
            if reader_thread.is_alive():
                reader_thread.join(timeout=READER_JOIN_GRACE_SECONDS)
            if stderr_thread is not None and stderr_thread.is_alive():
                stderr_thread.join(timeout=READER_JOIN_GRACE_SECONDS)
            return b"", "timeout"

        if state["exceeded"] or err_state["exceeded"]:
            _kill_and_reap(proc)
            return b"", "payload_too_large"

        if state["read_error"] or err_state["read_error"]:
            _kill_and_reap(proc)
            return b"", "exec_error"

        remaining = max(0.0, deadline - time.monotonic())
        try:
            returncode = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_and_reap(proc)
            return b"", "timeout"
        except OSError:
            _kill_and_reap(proc)
            return b"", "exec_error"
    finally:
        if not reader_started or not reader_thread.is_alive():
            try:
                stdout_pipe.close()
            except (OSError, ValueError):
                pass
        if stderr_pipe is not None and (not stderr_started or not stderr_thread.is_alive()):
            try:
                stderr_pipe.close()
            except (OSError, ValueError):
                pass
        try:
            if proc.poll() is None:
                _kill_and_reap(proc)
        except OSError:
            pass
        if contained_proc is not None:
            cleanup_ok = contained_proc.close_and_drain()
            # Ensure reader threads see EOF if any descendant held a pipe open.
            if reader_started and reader_thread.is_alive():
                reader_thread.join(timeout=READER_JOIN_GRACE_SECONDS)
            if stderr_thread is not None and stderr_started and stderr_thread.is_alive():
                stderr_thread.join(timeout=READER_JOIN_GRACE_SECONDS)

    if not cleanup_ok:
        return b"", "exec_error"

    if type(returncode) is not int or returncode != 0:
        if classify_nonzero_exit is not None and type(returncode) is int:
            try:
                classified = classify_nonzero_exit(
                    returncode,
                    b"".join(chunks)[:MAX_ERROR_BYTES],
                    b"".join(err_chunks)[:MAX_ERROR_BYTES],
                )
            except Exception:  # noqa: BLE001 - fail closed on classifier error
                classified = None
            if type(classified) is str and _CLASSIFIER_REASON_RE.fullmatch(classified) is not None:
                return b"", classified
        return b"", "nonzero_exit"
    return b"".join(chunks), None


read_usage_json._accepts_nonzero_classifier = True  # type: ignore[attr-defined]
read_usage_json._accepts_timeout_seconds = True  # type: ignore[attr-defined]
read_usage_json._accepts_contain_children = True  # type: ignore[attr-defined]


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
