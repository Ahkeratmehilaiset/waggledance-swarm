#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Deterministic unit tests for tools/wd_agy_capacity.py (Slice C)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from tools.wd_agy_capacity import (
    MAX_PAYLOAD_BYTES,
    collect_gemini_usage,
    normalize_usage,
    parse_agy_stream_init,
    parse_agy_usage_bytes,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "wd_agy_capacity"
RECEIVED_AT = datetime(2026, 12, 7, 8, 40, 5, tzinfo=timezone.utc)
RECEIVED_ISO = "2026-12-07T08:40:05Z"

WINDOW_SCHEMA_KEYS = {
    "limit_id",
    "name",
    "duration_minutes",
    "used_percent",
    "remaining_percent",
    "resets_at_utc",
    "provider_observed_at",
    "received_at",
    "source",
    "freshness",
    "state",
    "reason",
}
PROFILE_SCHEMA_KEYS = {
    "model",
    "effort",
    "source",
    "observed_at",
    "freshness",
    "reason",
}


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES_DIR / name).read_bytes()


def test_normalize_live_20261207_fixture_windows_and_schema() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_live_20261207.json"),
        received_at=RECEIVED_AT,
    )

    assert result["provider"] == "gemini"
    assert result["source"] == "agy:usage"
    assert result["received_at"] == RECEIVED_ISO
    assert result["quota_group"] == "Gemini Models"
    assert result["ignored_groups"] == ["Claude and GPT models"]
    assert result["execution_allowed"] is False
    assert result["reason"] is None

    windows = result["windows"]
    assert [w["name"] for w in windows] == ["five_hour", "seven_day"]
    for win in windows:
        assert set(win.keys()) == WINDOW_SCHEMA_KEYS
        assert win["limit_id"] == "gemini"
        assert win["source"] == "agy:usage"
        assert win["received_at"] == RECEIVED_ISO
        assert win["freshness"] == "fresh"
        assert win["state"] == "active"
        assert win["reason"] is None

    five_h, seven_d = windows
    assert five_h["duration_minutes"] == 300
    assert five_h["resets_at_utc"] == "2026-12-07T13:06:41Z"
    assert seven_d["duration_minutes"] == 10080
    assert seven_d["resets_at_utc"] == "2026-12-13T00:06:41Z"


def test_raw_remaining_fraction_precision_not_rounded_integer() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_live_20261207.json"),
        received_at=RECEIVED_AT,
    )
    by_name = {w["name"]: w for w in result["windows"]}

    # Text summary shows rounded integers 99% and 81%; raw fractions are finer.
    assert by_name["five_hour"]["remaining_percent"] == 98.6335
    assert by_name["five_hour"]["used_percent"] == 1.3665
    assert by_name["seven_day"]["remaining_percent"] == 80.5679
    assert by_name["seven_day"]["used_percent"] == 19.4321


def test_epoch_1970_sentinel_marked_inactive_not_expired() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_epoch_inactive.json"),
        received_at=RECEIVED_AT,
    )
    assert result["reason"] is None
    by_name = {w["name"]: w for w in result["windows"]}

    five_h = by_name["five_hour"]
    assert five_h["state"] == "inactive"
    assert five_h["resets_at_utc"] is None
    assert five_h["used_percent"] == 0.0
    assert five_h["remaining_percent"] == 100.0
    assert five_h["freshness"] == "fresh"
    assert five_h["reason"] == "window_inactive_epoch_sentinel"

    seven_d = by_name["seven_day"]
    assert seven_d["state"] == "active"
    assert seven_d["resets_at_utc"] == "2026-12-13T00:06:41Z"
    assert seven_d["used_percent"] == 10.0
    assert seven_d["remaining_percent"] == 90.0


def test_3p_group_isolated_from_gemini_exhaustion() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_gemini_exhausted_3p_full.json"),
        received_at=RECEIVED_AT,
    )
    assert result["reason"] is None
    assert result["ignored_groups"] == ["Claude and GPT models"]
    by_name = {w["name"]: w for w in result["windows"]}

    # 3p-* at 100% remaining must never appear in Gemini windows or mask exhaustion.
    assert len(result["windows"]) == 2
    assert by_name["five_hour"]["used_percent"] == 100.0
    assert by_name["five_hour"]["remaining_percent"] == 0.0
    assert by_name["seven_day"]["used_percent"] == 85.0
    assert by_name["seven_day"]["remaining_percent"] == 15.0


def test_reject_nonzero_turns_or_tokens_guard() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_nonzero_turns.json"),
        received_at=RECEIVED_AT,
    )
    assert result["windows"] == []
    assert result["execution_allowed"] is False
    assert result["reason"] == "unexpected_model_turn"

    # Also reject num_turns == 0 when total_tokens > 0 or sub-counter > 0.
    payload = json.loads(_fixture_bytes("usage_live_20261207.json"))
    payload["usage"]["thinking_tokens"] = 5
    res_sub = normalize_usage(payload, received_at=RECEIVED_AT)
    assert res_sub["windows"] == []
    assert res_sub["reason"] == "unexpected_model_turn"


def test_reject_duplicate_json_keys_and_oversized_payload() -> None:
    dup_bytes = b'{"status":"SUCCESS","status":"SUCCESS","num_turns":0,"usage":{"total_tokens":0}}'
    dup_res = parse_agy_usage_bytes(dup_bytes, received_at=RECEIVED_AT)
    assert dup_res["windows"] == []
    assert dup_res["reason"] == "duplicate_json_key"

    oversized = b" " * (MAX_PAYLOAD_BYTES + 1)
    size_res = parse_agy_usage_bytes(oversized, received_at=RECEIVED_AT)
    assert size_res["windows"] == []
    assert size_res["reason"] == "payload_too_large"

    malformed = parse_agy_usage_bytes(
        _fixture_bytes("usage_malformed.txt"),
        received_at=RECEIVED_AT,
    )
    assert malformed["windows"] == []
    assert malformed["reason"] == "malformed_json_output"


def test_invalid_fraction_or_nan_or_bool_fails_closed() -> None:
    # NaN constant in raw JSON is rejected before normalization.
    nan_bytes = b'{"status":"SUCCESS","num_turns":0,"usage":{"total_tokens":0},"x":NaN}'
    nan_res = parse_agy_usage_bytes(nan_bytes, received_at=RECEIVED_AT)
    assert nan_res["windows"] == []
    assert nan_res["reason"] == "invalid_json_constant"

    # Boolean, out-of-range, and float('nan') fractions fail closed on the bucket.
    for bad_fraction in (True, False, -0.01, 1.01, float("nan"), float("inf"), "0.5"):
        payload = json.loads(_fixture_bytes("usage_live_20261207.json"))
        payload["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = bad_fraction
        res = normalize_usage(payload, received_at=RECEIVED_AT)
        by_name = {w["name"]: w for w in res["windows"]}
        assert by_name["seven_day"]["state"] == "unknown"
        assert by_name["seven_day"]["freshness"] == "unknown"
        assert by_name["seven_day"]["used_percent"] is None
        assert by_name["seven_day"]["remaining_percent"] is None
        assert by_name["seven_day"]["reason"] == "invalid_remaining_fraction"
        assert res["reason"] == "window_validation_incomplete"


def test_provider_observed_at_never_fabricated() -> None:
    for fixture_name in ("usage_live_20261207.json", "usage_epoch_inactive.json"):
        res = parse_agy_usage_bytes(_fixture_bytes(fixture_name), received_at=RECEIVED_AT)
        assert res["windows"]
        for win in res["windows"]:
            assert win["provider_observed_at"] is None
            assert win["received_at"] == RECEIVED_ISO

    # Naive datetime for received_at must be rejected explicitly, never coerced to local time.
    payload = json.loads(_fixture_bytes("usage_live_20261207.json"))
    with pytest.raises(ValueError, match="UTC offset"):
        normalize_usage(payload, received_at=datetime(2026, 12, 7, 8, 40, 5))


def test_collect_gemini_usage_timeout_and_nonzero_exit_fail_closed() -> None:
    calls: list[list[str]] = []

    def ok_runner(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["shell"] is False
        assert kwargs["stdin"] is subprocess.DEVNULL
        return SimpleNamespace(returncode=0, stdout=_fixture_bytes("usage_live_20261207.json"), stderr=b"")

    ok = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=10.0,
        clock=lambda: RECEIVED_AT,
        runner=ok_runner,
    )
    assert calls == [["agy.exe", "usage", "--json"]]
    assert ok["reason"] is None
    assert len(ok["windows"]) == 2

    def timeout_runner(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    timed_out = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=5.0,
        clock=lambda: RECEIVED_AT,
        runner=timeout_runner,
    )
    assert timed_out["windows"] == []
    assert timed_out["reason"] == "agy_timeout"

    def fail_runner(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"secret-like-error-text")

    failed = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=5.0,
        clock=lambda: RECEIVED_AT,
        runner=fail_runner,
    )
    assert failed["windows"] == []
    assert failed["reason"] == "agy_nonzero_exit"
    assert "secret" not in json.dumps(failed)

    def missing_runner(cmd, **kwargs):
        raise FileNotFoundError("not found")

    missing = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=5.0,
        clock=lambda: RECEIVED_AT,
        runner=missing_runner,
    )
    assert missing["windows"] == []
    assert missing["reason"] == "agy_not_found"


def test_parse_agy_stream_init_reads_model_and_leaves_effort_null() -> None:
    profile = parse_agy_stream_init(
        _fixture_bytes("stream_init_hydrogen_low.ndjson"),
        received_at=RECEIVED_AT,
    )
    assert set(profile.keys()) == PROFILE_SCHEMA_KEYS
    assert profile["model"] == "gemini-4-hydrogen-low"
    assert profile["effort"] is None
    assert profile["source"] == "agy:stream_json_init"
    assert profile["observed_at"] == RECEIVED_ISO
    assert profile["freshness"] == "fresh"
    assert profile["reason"] == "effort_not_separately_reported"


def test_parse_agy_stream_init_missing_init_event_returns_unknown() -> None:
    profile = parse_agy_stream_init(
        _fixture_bytes("stream_init_missing.ndjson"),
        received_at=RECEIVED_AT,
    )
    assert set(profile.keys()) == PROFILE_SCHEMA_KEYS
    assert profile["model"] is None
    assert profile["effort"] is None
    assert profile["source"] == "agy:stream_json_init"
    assert profile["observed_at"] == RECEIVED_ISO
    assert profile["freshness"] == "unknown"
    assert profile["reason"] == "init_event_missing"
