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
GEMINI_GROUP_NAME = "Gemini Models"

_LOG_PREFIX = rb"I(\d{4}) (\d{2}:\d{2}:\d{2}\.\d{6}) +\d+ "
_SERVER_STARTED = re.compile(_LOG_PREFIX + rb"server\.go:\d+\] Starting language server process with pid (\d+)")
_SELECTED_OVERRIDE = re.compile(_LOG_PREFIX + rb"model_config_manager\.go:\d+\] Propagating selected model override to backend:(.*)")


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

MAX_PAYLOAD_BYTES = 256 * 1024
MAX_ERROR_BYTES = 4096
READ_CHUNK_BYTES = 8192
MAX_STREAM_LINES = 4096
MAX_TIMEOUT_SECONDS = 60.0
READER_JOIN_GRACE_SECONDS = 0.05
_CLASSIFIER_REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")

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
    and reads no credentials or ``.gemini`` files.
    """
    raw, reason = read_usage_json(agy_executable, timeout_seconds=timeout_seconds,
                                  max_bytes=max_bytes, popen=popen)
    received = _aware_utc(datetime.now(timezone.utc) if clock is None else clock())
    if reason:
        return _failed_usage(_format_utc(received), reason if reason == "payload_too_large" else "agy_" + reason)
    return parse_agy_usage_bytes(raw, received_at=received, max_bytes=max_bytes)


def read_usage_json(
    executable: str, *, timeout_seconds: float = 20.0, max_bytes: int = MAX_PAYLOAD_BYTES,
    popen: Callable[..., Any] | None = None,
    classify_nonzero_exit: Callable[[int, bytes, bytes], str | None] | None = None,
) -> tuple[bytes, str | None]:
    """Read only the native usage subcommand, with the same stream bound for either worker.

    When ``classify_nonzero_exit`` is supplied, stderr is drained in a bounded pipe
    and inspected in-memory on non-zero exit to return a bounded reason token only;
    raw stderr is never returned or stored. By default stderr goes to ``DEVNULL``.
    """
    if type(executable) is not str or not executable.strip() or "\x00" in executable:
        raise ValueError("executable must be a non-empty string without NUL bytes")
    if not _is_finite_number(timeout_seconds) or not (0 < timeout_seconds <= MAX_TIMEOUT_SECONDS):
        raise ValueError("timeout_seconds must be a finite number in (0, 60]")
    if type(max_bytes) is not int or max_bytes <= 0 or max_bytes > MAX_PAYLOAD_BYTES:
        raise ValueError("max_bytes must be a positive integer within MAX_PAYLOAD_BYTES")
    if classify_nonzero_exit is not None and not callable(classify_nonzero_exit):
        raise ValueError("classify_nonzero_exit must be callable or None")

    timeout_f = float(timeout_seconds)
    capture_stderr = classify_nonzero_exit is not None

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
