# SPDX-License-Identifier: BUSL-1.1
"""Unit tests for the offline ``agy usage`` parser (``tools/wd_wake_agy_usage.py``)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tools.wd_wake_agy_usage import (
    AUTHORITY,
    DEFAULT_BUCKET,
    EPOCH_RESET_UTC,
    MAX_LINES,
    MAX_OUTPUT_BYTES,
    RESET_STATUS_ACTIVE,
    RESET_STATUS_UNUSED_EPOCH,
    SCHEMA,
    STATUS_OBSERVED,
    STATUS_UNKNOWN,
    WINDOW_FIVE_HOUR,
    WINDOW_WEEKLY,
    parse_agy_usage_output,
    parse_agy_usage_result,
)


SYNTHETIC_ACTIVE_BOTH = (
    "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n"
    "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
)


def test_parses_distinct_weekly_and_five_hour_resets_with_unused_other_bucket() -> None:
    result = parse_agy_usage_output(SYNTHETIC_ACTIVE_BOTH, exit_code=0)

    assert result.schema == SCHEMA
    assert result.authority == AUTHORITY
    assert result.status == STATUS_OBSERVED
    assert result.reason == "ok"
    assert result.bucket == DEFAULT_BUCKET
    assert result.exit_code == 0

    assert result.five_hour is not None
    assert result.five_hour.window == WINDOW_FIVE_HOUR
    assert result.five_hour.remaining_pct == 88
    assert result.five_hour.exhausted is False
    assert result.five_hour.reset_utc == "2026-12-03T15:16:24Z"
    assert result.five_hour.reset_status == RESET_STATUS_ACTIVE

    assert result.weekly is not None
    assert result.weekly.window == WINDOW_WEEKLY
    assert result.weekly.remaining_pct == 42
    assert result.weekly.exhausted is False
    assert result.weekly.reset_utc == "2026-12-08T06:25:04Z"
    assert result.weekly.reset_status == RESET_STATUS_ACTIVE
    assert result.five_hour.reset_utc != result.weekly.reset_utc

    as_dict = result.to_dict()
    assert as_dict["five_hour"]["reset_utc"] == "2026-12-03T15:16:24Z"
    assert as_dict["weekly"]["reset_utc"] == "2026-12-08T06:25:04Z"


def test_parses_five_hour_before_weekly_crlf_bom_and_utc_offset() -> None:
    sample = (
        "\ufeffGemini Models\tFive Hour Limit Remaining\t59%\t2026-12-03T10:16:24.250000+00:00\r\n"
        "Gemini Models\tWeekly Limit Remaining\t61%\t2026-12-08T06:25:04.000Z\r\n"
    )
    result = parse_agy_usage_output(sample, exit_code=0)

    assert result.status == STATUS_OBSERVED
    assert result.five_hour is not None
    assert result.five_hour.remaining_pct == 59
    assert result.five_hour.reset_utc == "2026-12-03T10:16:24.25Z"
    assert result.weekly is not None
    assert result.weekly.remaining_pct == 61
    assert result.weekly.reset_utc == "2026-12-08T06:25:04Z"


def test_parses_zero_percent_five_hour_exhausted_while_weekly_remains() -> None:
    sample = (
        "Gemini Models\tWeekly Limit Remaining\t35%\t2026-12-08T06:25:04Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t0%\t2026-12-03T15:16:24Z\n"
    )
    result = parse_agy_usage_output(sample, exit_code=0)

    assert result.status == STATUS_OBSERVED
    assert result.five_hour is not None
    assert result.five_hour.remaining_pct == 0
    assert result.five_hour.exhausted is True
    assert result.five_hour.reset_utc == "2026-12-03T15:16:24Z"
    assert result.five_hour.reset_status == RESET_STATUS_ACTIVE

    assert result.weekly is not None
    assert result.weekly.remaining_pct == 35
    assert result.weekly.exhausted is False
    assert result.weekly.reset_utc == "2026-12-08T06:25:04Z"


def test_parses_zero_percent_both_windows_with_distinct_reset_times() -> None:
    sample = (
        "Gemini Models\tWeekly Limit Remaining\t0%\t2026-12-08T06:25:04Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t0%\t2026-12-03T15:16:24Z\n"
    )
    result = parse_agy_usage_output(sample, exit_code=0)

    assert result.status == STATUS_OBSERVED
    assert result.five_hour is not None and result.five_hour.exhausted is True
    assert result.weekly is not None and result.weekly.exhausted is True
    assert result.five_hour.reset_utc == "2026-12-03T15:16:24Z"
    assert result.weekly.reset_utc == "2026-12-08T06:25:04Z"


def test_epoch_for_unused_target_bucket_is_marked_unused_with_none_reset() -> None:
    result = parse_agy_usage_output(
        SYNTHETIC_ACTIVE_BOTH,
        exit_code=0,
        bucket="Claude and GPT models",
    )

    assert result.status == STATUS_OBSERVED
    assert result.five_hour is not None
    assert result.five_hour.remaining_pct == 100
    assert result.five_hour.exhausted is False
    assert result.five_hour.reset_utc is None
    assert result.five_hour.reset_status == RESET_STATUS_UNUSED_EPOCH

    assert result.weekly is not None
    assert result.weekly.remaining_pct == 100
    assert result.weekly.exhausted is False
    assert result.weekly.reset_utc is None
    assert result.weekly.reset_status == RESET_STATUS_UNUSED_EPOCH


@pytest.mark.parametrize("pct_text", ["0%", "50%", "99%"])
def test_epoch_reset_with_non_full_target_bucket_returns_unknown(pct_text: str) -> None:
    sample = (
        "Gemini Models\tWeekly Limit Remaining\t40%\t2026-12-08T06:25:04Z\n"
        f"Gemini Models\tFive Hour Limit Remaining\t{pct_text}\t{EPOCH_RESET_UTC}\n"
    )
    result = parse_agy_usage_output(sample, exit_code=0)

    assert result.status == STATUS_UNKNOWN
    assert result.reason == "ambiguous_epoch_reset"
    assert result.five_hour is None
    assert result.weekly is None


@pytest.mark.parametrize(
    ("sample", "expected_reason"),
    [
        ("", "empty_output"),
        ("   \n\t\n", "empty_output"),
        (
            "Gemini Models\tFive Hour Limit Remaining\t59%\t2026-12-03T15:16:24Z\n",
            "missing_required_window",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t61%\t2026-12-08T06:25:04Z\n",
            "missing_required_window",
        ),
        (
            "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
            "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n",
            "target_bucket_missing",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t50%\t2026-12-03T16:00:00Z\n",
            "ambiguous_duplicate_window",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n"
            "Gemini Models\tDaily Limit Remaining\t10%\t2026-12-04T00:00:00Z\n",
            "unknown_window_in_target_bucket",
        ),
    ],
)
def test_partial_absent_or_ambiguous_output_returns_unknown(
    sample: str,
    expected_reason: str,
) -> None:
    result = parse_agy_usage_output(sample, exit_code=0)

    assert result.status == STATUS_UNKNOWN
    assert result.reason == expected_reason
    assert result.five_hour is None
    assert result.weekly is None


@pytest.mark.parametrize(
    ("sample", "expected_reason"),
    [
        # Truncated trailing line in another bucket fails whole snapshot closed.
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n"
            "Claude and GPT models\tWeekly Limit Remaining\t100%\n",
            "malformed_line",
        ),
        # Extra column.
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04Z\textra\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "malformed_line",
        ),
        # Space-delimited instead of tab-delimited.
        (
            "Gemini Models  Weekly Limit Remaining  42%  2026-12-08T06:25:04Z\n"
            "Gemini Models  Five Hour Limit Remaining  88%  2026-12-03T15:16:24Z\n",
            "malformed_line",
        ),
        # Bare CR mid-line.
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04Z\r"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "malformed_line",
        ),
        # NUL byte.
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04Z\x00\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "malformed_line",
        ),
        # Invalid percentages.
        (
            "Gemini Models\tWeekly Limit Remaining\t101%\t2026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_percentage",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t-1%\t2026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_percentage",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t00%\t2026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_percentage",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t50.5%\t2026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_percentage",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t\uff15\uff10%\t2026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_percentage",
        ),
        # Invalid timestamps (impossible date, pre-epoch, non-UTC offset, missing timezone).
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-02-30T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_timestamp",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t1969-12-31T23:59:59Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_timestamp",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t\uff12026-12-08T06:25:04Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_timestamp",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04+02:00\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_timestamp",
        ),
        (
            "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-08T06:25:04\n"
            "Gemini Models\tFive Hour Limit Remaining\t88%\t2026-12-03T15:16:24Z\n",
            "invalid_timestamp",
        ),
    ],
)
def test_malformed_output_returns_unknown(sample: str, expected_reason: str) -> None:
    result = parse_agy_usage_output(sample, exit_code=0)

    assert result.status == STATUS_UNKNOWN
    assert result.reason == expected_reason
    assert result.five_hour is None
    assert result.weekly is None


def test_refused_calls_and_nonzero_exit_never_trust_stdout() -> None:
    refused_explicit = parse_agy_usage_output(
        SYNTHETIC_ACTIVE_BOTH,
        exit_code=0,
        refused=True,
        refusal_reason="caller_disabled",
    )
    assert refused_explicit.status == STATUS_UNKNOWN
    assert refused_explicit.reason == "call_refused"
    assert refused_explicit.five_hour is None
    assert refused_explicit.weekly is None

    refused_via_reason_only = parse_agy_usage_output(
        SYNTHETIC_ACTIVE_BOTH,
        exit_code=0,
        refusal_reason="timeout_after_5s",
    )
    assert refused_via_reason_only.status == STATUS_UNKNOWN
    assert refused_via_reason_only.reason == "call_refused"

    nonzero = parse_agy_usage_output(
        SYNTHETIC_ACTIVE_BOTH,
        exit_code=1,
        stderr="not signed in",
    )
    assert nonzero.status == STATUS_UNKNOWN
    assert nonzero.reason == "nonzero_exit"
    assert nonzero.exit_code == 1
    assert nonzero.five_hour is None
    assert nonzero.weekly is None


def test_structured_invocation_wrapper_and_invalid_inputs() -> None:
    ok = parse_agy_usage_result({"stdout": SYNTHETIC_ACTIVE_BOTH, "exit_code": 0, "stderr": ""})
    assert ok.status == STATUS_OBSERVED
    assert ok.five_hour is not None and ok.five_hour.remaining_pct == 88

    refused = parse_agy_usage_result({"refused": True, "refusal_reason": "binary_missing"})
    assert refused.status == STATUS_UNKNOWN
    assert refused.reason == "call_refused"
    assert refused.exit_code is None

    bool_exit = parse_agy_usage_output(SYNTHETIC_ACTIVE_BOTH, exit_code=False)  # type: ignore[arg-type]
    assert bool_exit.status == STATUS_UNKNOWN
    assert bool_exit.reason == "invalid_input"

    missing_keys = parse_agy_usage_result({"stdout": SYNTHETIC_ACTIVE_BOTH})
    assert missing_keys.status == STATUS_UNKNOWN
    assert missing_keys.reason == "invalid_input"

    not_a_mapping = parse_agy_usage_result(["bad"])  # type: ignore[arg-type]
    assert not_a_mapping.status == STATUS_UNKNOWN
    assert not_a_mapping.reason == "invalid_input"

    oversized = parse_agy_usage_output("a" * (MAX_OUTPUT_BYTES + 1), exit_code=0)
    assert oversized.status == STATUS_UNKNOWN
    assert oversized.reason == "output_too_large"

    too_many_lines = parse_agy_usage_output(
        "Other\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n" * (MAX_LINES + 1),
        exit_code=0,
    )
    assert too_many_lines.status == STATUS_UNKNOWN
    assert too_many_lines.reason == "malformed_line"


def test_parser_module_stays_pure_offline_without_process_or_policy_imports() -> None:
    module_path = Path(__file__).resolve().parents[2] / "tools" / "wd_wake_agy_usage.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    forbidden = {"subprocess", "os", "shutil", "socket", "urllib", "http", "time", "pathlib"}
    assert imported.isdisjoint(forbidden)
