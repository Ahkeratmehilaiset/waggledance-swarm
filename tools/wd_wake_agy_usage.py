# SPDX-License-Identifier: BUSL-1.1
"""Offline, pure parser for Antigravity CLI ``agy usage`` tab-separated output.

This module intentionally performs no command invocation, no file I/O, no
network access, no wall-clock reads, and no wait/backoff policy decisions.
Callers execute ``agy usage`` (or decide to refuse invocation) outside this
module and pass the captured outcome here.

All parsing is fail-closed: refused calls, non-zero exits, malformed or
truncated lines, ambiguous duplicate windows, invalid timestamps/percentages,
exhausted buckets carrying the Unix-epoch sentinel, or missing required
windows return ``status="unknown"`` with ``five_hour=None`` and
``weekly=None``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Mapping


SCHEMA = "wd.wake-agy-usage.v1"
AUTHORITY = "none"
DEFAULT_BUCKET = "Gemini Models"
EPOCH_RESET_UTC = "1970-01-01T00:00:00Z"

STATUS_OBSERVED = "observed"
STATUS_UNKNOWN = "unknown"

RESET_STATUS_ACTIVE = "active"
RESET_STATUS_UNUSED_EPOCH = "unused_epoch"
RESET_STATUS_UNKNOWN = "unknown"

WINDOW_FIVE_HOUR = "five_hour"
WINDOW_WEEKLY = "weekly"
REQUIRED_WINDOWS = (WINDOW_FIVE_HOUR, WINDOW_WEEKLY)

MAX_OUTPUT_BYTES = 65536
MAX_LINES = 128

_WINDOW_LABEL_MAP = {
    "five hour limit remaining": WINDOW_FIVE_HOUR,
    "weekly limit remaining": WINDOW_WEEKLY,
}

_PCT_RE = re.compile(r"\A(100|[1-9]?[0-9])%\Z", re.ASCII)
_UTC_RE = re.compile(
    r"\A(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"T(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<frac>\d{1,9}))?"
    r"(?P<tz>Z|\+00:00)\Z",
    re.ASCII,
)
_EPOCH_DT = datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class UsageWindow:
    """One parsed quota window from ``agy usage`` output."""

    bucket: str
    window: str
    remaining_pct: int
    exhausted: bool
    reset_utc: str | None
    reset_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "window": self.window,
            "remaining_pct": self.remaining_pct,
            "exhausted": self.exhausted,
            "reset_utc": self.reset_utc,
            "reset_status": self.reset_status,
        }


@dataclass(frozen=True)
class AgyUsageParseResult:
    """Fail-closed parsed result for one ``agy usage`` capture."""

    schema: str
    authority: str
    status: str
    reason: str
    bucket: str
    exit_code: int | None
    five_hour: UsageWindow | None
    weekly: UsageWindow | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "authority": self.authority,
            "status": self.status,
            "reason": self.reason,
            "bucket": self.bucket,
            "exit_code": self.exit_code,
            "five_hour": self.five_hour.to_dict() if self.five_hour is not None else None,
            "weekly": self.weekly.to_dict() if self.weekly is not None else None,
        }


def _unknown(
    reason: str,
    *,
    bucket: str,
    exit_code: int | None,
) -> AgyUsageParseResult:
    return AgyUsageParseResult(
        schema=SCHEMA,
        authority=AUTHORITY,
        status=STATUS_UNKNOWN,
        reason=reason,
        bucket=bucket,
        exit_code=exit_code,
        five_hour=None,
        weekly=None,
    )


def _validate_text_blob(value: Any, *, allow_empty: bool) -> tuple[bool, str]:
    if type(value) is not str:
        return False, "invalid_input"
    try:
        raw = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False, "invalid_input"
    if len(raw) > MAX_OUTPUT_BYTES:
        return False, "output_too_large"
    if "\x00" in value:
        return False, "malformed_line"
    if not allow_empty and not value.strip():
        return False, "empty_output"
    return True, "ok"


def _has_forbidden_control_char(line: str) -> bool:
    for ch in line:
        code = ord(ch)
        if ch == "\t":
            continue
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            return True
    return False


def _parse_percentage(text: str) -> int | None:
    match = _PCT_RE.fullmatch(text)
    if match is None:
        return None
    return int(match.group(1))


def _parse_utc_timestamp(text: str) -> tuple[str, bool] | None:
    match = _UTC_RE.fullmatch(text)
    if match is None:
        return None
    year = int(match.group("year"))
    month = int(match.group("month"))
    day = int(match.group("day"))
    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    second = int(match.group("second"))
    frac = match.group("frac") or ""
    microsecond = int((frac + "000000")[:6]) if frac else 0
    try:
        dt = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=timezone.utc)
    except ValueError:
        return None
    if dt < _EPOCH_DT:
        return None
    is_epoch = dt == _EPOCH_DT and (not frac or set(frac) == {"0"})
    if is_epoch:
        return EPOCH_RESET_UTC, True
    if frac:
        trimmed = frac.rstrip("0")
        canonical = (
            f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}"
            + (f".{trimmed}Z" if trimmed else "Z")
        )
    else:
        canonical = f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}Z"
    return canonical, False


def _split_lines_strict(stdout: str) -> list[str] | None:
    text = stdout[1:] if stdout.startswith("\ufeff") else stdout
    normalized = text.replace("\r\n", "\n")
    if "\r" in normalized:
        return None
    lines = normalized.split("\n")
    if len(lines) > MAX_LINES:
        return None
    return [line for line in lines if line != ""]


def parse_agy_usage_output(
    stdout: str,
    *,
    exit_code: int = 0,
    stderr: str = "",
    refused: bool = False,
    refusal_reason: str | None = None,
    bucket: str = DEFAULT_BUCKET,
) -> AgyUsageParseResult:
    """Parse captured ``agy usage`` TSV output fail-closed.

    Parameters
    ----------
    stdout:
        Captured standard output string from ``agy usage``.
    exit_code:
        Process exit code as an exact ``int`` (booleans are rejected).
    stderr:
        Captured standard error string (validated for type/size/NUL only;
        never parsed as quota data).
    refused:
        Set ``True`` when the caller refused or could not run ``agy usage``
        (for example binary missing, timeout, or invocation disabled).
    refusal_reason:
        Optional non-empty string indicating a refused call; also forces
        ``status="unknown", reason="call_refused"``.
    bucket:
        Target model-bucket label to extract (default ``"Gemini Models"``).
    """
    if type(bucket) is not str or not bucket.strip() or "\t" in bucket or "\n" in bucket or "\r" in bucket:
        return _unknown("invalid_input", bucket=DEFAULT_BUCKET, exit_code=None)
    target_bucket = bucket.strip()
    target_key = target_bucket.casefold()

    if type(refused) is not bool:
        return _unknown("invalid_input", bucket=target_bucket, exit_code=None)
    if refusal_reason is not None and type(refusal_reason) is not str:
        return _unknown("invalid_input", bucket=target_bucket, exit_code=None)

    normalized_exit: int | None
    if exit_code is None and (refused or bool(refusal_reason and refusal_reason.strip())):
        normalized_exit = None
    elif type(exit_code) is int:
        normalized_exit = exit_code
    else:
        return _unknown("invalid_input", bucket=target_bucket, exit_code=None)

    if refused or (refusal_reason is not None and refusal_reason.strip() != ""):
        return _unknown("call_refused", bucket=target_bucket, exit_code=normalized_exit)

    ok_err, err_reason = _validate_text_blob(stderr, allow_empty=True)
    if not ok_err:
        return _unknown(err_reason, bucket=target_bucket, exit_code=normalized_exit)

    if normalized_exit != 0:
        return _unknown("nonzero_exit", bucket=target_bucket, exit_code=normalized_exit)

    ok_out, out_reason = _validate_text_blob(stdout, allow_empty=False)
    if not ok_out:
        return _unknown(out_reason, bucket=target_bucket, exit_code=normalized_exit)

    lines = _split_lines_strict(stdout)
    if lines is None:
        return _unknown("malformed_line", bucket=target_bucket, exit_code=normalized_exit)
    if not lines:
        return _unknown("empty_output", bucket=target_bucket, exit_code=normalized_exit)

    parsed_target: dict[str, UsageWindow] = {}
    saw_target_bucket = False

    for line in lines:
        if _has_forbidden_control_char(line):
            return _unknown("malformed_line", bucket=target_bucket, exit_code=normalized_exit)
        parts = line.split("\t")
        if len(parts) != 4:
            return _unknown("malformed_line", bucket=target_bucket, exit_code=normalized_exit)
        raw_bucket, raw_window, raw_pct, raw_reset = parts
        if not raw_bucket or not raw_window or raw_bucket != raw_bucket.strip() or raw_window != raw_window.strip():
            return _unknown("malformed_line", bucket=target_bucket, exit_code=normalized_exit)

        pct = _parse_percentage(raw_pct)
        if pct is None:
            return _unknown("invalid_percentage", bucket=target_bucket, exit_code=normalized_exit)

        ts_parsed = _parse_utc_timestamp(raw_reset)
        if ts_parsed is None:
            return _unknown("invalid_timestamp", bucket=target_bucket, exit_code=normalized_exit)
        canonical_ts, is_epoch = ts_parsed

        if raw_bucket.casefold() != target_key:
            continue

        saw_target_bucket = True
        window_kind = _WINDOW_LABEL_MAP.get(raw_window.casefold())
        if window_kind is None:
            return _unknown(
                "unknown_window_in_target_bucket",
                bucket=target_bucket,
                exit_code=normalized_exit,
            )
        if window_kind in parsed_target:
            return _unknown(
                "ambiguous_duplicate_window",
                bucket=target_bucket,
                exit_code=normalized_exit,
            )

        if is_epoch:
            if pct != 100:
                return _unknown(
                    "ambiguous_epoch_reset",
                    bucket=target_bucket,
                    exit_code=normalized_exit,
                )
            reset_utc = None
            reset_status = RESET_STATUS_UNUSED_EPOCH
        else:
            reset_utc = canonical_ts
            reset_status = RESET_STATUS_ACTIVE

        parsed_target[window_kind] = UsageWindow(
            bucket=raw_bucket,
            window=window_kind,
            remaining_pct=pct,
            exhausted=(pct == 0),
            reset_utc=reset_utc,
            reset_status=reset_status,
        )

    if not saw_target_bucket:
        return _unknown("target_bucket_missing", bucket=target_bucket, exit_code=normalized_exit)

    for required_window in REQUIRED_WINDOWS:
        if required_window not in parsed_target:
            return _unknown(
                "missing_required_window",
                bucket=target_bucket,
                exit_code=normalized_exit,
            )

    return AgyUsageParseResult(
        schema=SCHEMA,
        authority=AUTHORITY,
        status=STATUS_OBSERVED,
        reason="ok",
        bucket=target_bucket,
        exit_code=normalized_exit,
        five_hour=parsed_target[WINDOW_FIVE_HOUR],
        weekly=parsed_target[WINDOW_WEEKLY],
    )


def parse_agy_usage_result(
    invocation: Mapping[str, Any],
    *,
    bucket: str = DEFAULT_BUCKET,
) -> AgyUsageParseResult:
    """Parse a structured invocation mapping produced outside this module.

    Expected keys:
    - ``stdout`` (``str``, defaults to ``""`` when ``refused`` is ``True``)
    - ``exit_code`` (exact ``int``, optional when ``refused`` is ``True``)
    - ``stderr`` (optional ``str``, default ``""``)
    - ``refused`` (optional ``bool``, default ``False``)
    - ``refusal_reason`` (optional ``str | None``, default ``None``)
    """
    if not isinstance(invocation, Mapping):
        safe_bucket = bucket.strip() if type(bucket) is str and bucket.strip() else DEFAULT_BUCKET
        return _unknown("invalid_input", bucket=safe_bucket, exit_code=None)

    refused = invocation.get("refused", False)
    refusal_reason = invocation.get("refusal_reason", None)
    is_refused = (type(refused) is bool and refused) or (
        type(refusal_reason) is str and refusal_reason.strip() != ""
    )

    if "exit_code" not in invocation:
        if not is_refused:
            safe_bucket = bucket.strip() if type(bucket) is str and bucket.strip() else DEFAULT_BUCKET
            return _unknown("invalid_input", bucket=safe_bucket, exit_code=None)
        exit_code = None
    else:
        exit_code = invocation["exit_code"]

    if "stdout" not in invocation:
        if not is_refused:
            safe_bucket = bucket.strip() if type(bucket) is str and bucket.strip() else DEFAULT_BUCKET
            return _unknown("invalid_input", bucket=safe_bucket, exit_code=None)
        stdout = ""
    else:
        stdout = invocation["stdout"]

    stderr = invocation.get("stderr", "")
    return parse_agy_usage_output(
        stdout,
        exit_code=exit_code,
        stderr=stderr,
        refused=refused,
        refusal_reason=refusal_reason,
        bucket=bucket,
    )
