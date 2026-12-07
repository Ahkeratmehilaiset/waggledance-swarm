# SPDX-License-Identifier: BUSL-1.1
"""Grok usage probe: a failed plan read is stored, and token totals are not a window."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest

from tools.wd_grok_capacity import GrokUsageError, normalize_usage, read_grok_usage

ROOT = Path(__file__).resolve().parent
PLAN_ERR = (ROOT / "fixtures" / "grok_usage_plan_exit_1.txt").read_text(encoding="utf-8")
SESSION = (ROOT / "fixtures" / "grok_usage_session_grok-4.7-build.json").read_text(encoding="utf-8")
NOW = datetime(2026, 12, 7, 11, 5, tzinfo=timezone.utc)
SESSION_ID = "01a24f34-1a37-7ba2-849a-f93ec6d712b2"


def runner(plan_code=1, plan_out="", plan_err=PLAN_ERR, session_out=SESSION, session_code=0):
    calls = []

    def run(argv):
        calls.append(list(argv))
        if argv == ["grok", "usage", "--json"]:
            return plan_code, plan_out, plan_err
        if argv[:2] == ["grok", "usage"]:
            return session_code, session_out, ""
        raise AssertionError(argv)

    run.calls = calls
    return run


def test_plan_read_failure_is_stored():
    probe = read_grok_usage(SESSION_ID, runner=runner(), now=NOW)
    assert probe["plan"]["exit_code"] == 1
    assert probe["plan"]["stderr"] == PLAN_ERR
    assert probe["plan"]["quota_state"] == "unreadable"
    assert probe["plan"]["windows"] is None
    assert probe["reason"] == "plan_read_failed"
    view = normalize_usage(probe, received_at=NOW)
    assert view == {
        "provider": "grok",
        "source": "grok-usage-probe",
        "received_at": NOW.isoformat(),
        "windows": None,
        "reason": "plan_read_failed",
    }


def test_long_stderr_is_capped():
    long_err = "E" * 1000
    probe = read_grok_usage(SESSION_ID, runner=runner(plan_err=long_err), now=NOW)
    assert probe["plan"]["stderr"] == "E" * 200
    assert len(probe["plan"]["stderr"]) == 200
    assert probe["plan"]["stderr_length"] == 1000
    assert long_err not in json.dumps(probe)


def test_short_stderr_is_kept():
    short_err = "plan read failed"
    probe = read_grok_usage(SESSION_ID, runner=runner(plan_err=short_err), now=NOW)
    assert probe["plan"]["stderr"] == short_err
    assert probe["plan"]["stderr_length"] == len(short_err)


def test_session_model_without_effort():
    probe = read_grok_usage(SESSION_ID, runner=runner(), now=NOW)
    assert probe["session"]["primary_model_id"] == "grok-4.7-build"
    assert probe["session"]["updated_at"] == "2026-12-07T10:52:57.113181800+00:00"
    assert probe["effort_observed"] is None
    assert "effort" not in json.loads(SESSION)["session"]


def test_token_totals_are_not_a_window():
    probe = read_grok_usage(SESSION_ID, runner=runner(), now=NOW)
    assert probe["session"]["total_tokens"] == 21883530
    assert probe["plan"]["windows"] is None
    view = normalize_usage(probe, received_at=NOW)
    assert view["windows"] is None
    assert "21883530" not in json.dumps(view)
    plan = json.dumps({"windows": [{"used_percent": 12, "resets_at": "2026-12-14T00:00:00Z", "total_tokens": 1}]})
    clean = read_grok_usage(SESSION_ID, runner=runner(plan_code=0, plan_out=plan, plan_err=""), now=NOW)
    assert clean["plan"]["windows"] is None
    assert clean["plan"]["quota_state"] == "unreadable"
    assert clean["reason"] == "plan_unreadable"
    assert normalize_usage(clean, received_at=NOW)["windows"] is None


def test_two_sessions_are_not_summed():
    other = SESSION.replace("21883530", "100").replace(SESSION_ID, "other-session")
    first = read_grok_usage(SESSION_ID, runner=runner(), now=NOW)
    second = read_grok_usage("other-session", runner=runner(session_out=other), now=NOW)
    assert first["session"]["total_tokens"] == 21883530
    assert second["session"]["total_tokens"] == 100
    assert first["session"]["total_tokens"] + second["session"]["total_tokens"] != first["plan"]["windows"]
    left = normalize_usage(first, received_at=NOW)
    right = normalize_usage(second, received_at=NOW)
    assert left["windows"] is None and right["windows"] is None
    assert left != {"provider": "grok", "windows": 21883630}


def _plan(used: object) -> str:
    if used in ("NaN", "Infinity", "-Infinity"):
        return '{"windows":[{"used_percent":%s,"resets_at":"2026-12-14T00:00:00Z"}]}' % used
    return json.dumps({"windows": [{"used_percent": used, "resets_at": "2026-12-14T00:00:00Z"}]})


def test_percent_bounds_keep_zero_and_one_hundred():
    for used in (0, 100):
        probe = read_grok_usage(SESSION_ID, runner=runner(plan_code=0, plan_out=_plan(used), plan_err=""), now=NOW)
        assert probe["reason"] == "ok"
        assert probe["plan"]["quota_state"] == "parsed"
        assert probe["plan"]["windows"] == [{"used_percent": used, "resets_at": "2026-12-14T00:00:00Z"}]
        view = normalize_usage(probe, received_at=NOW)
        assert view["windows"] == probe["plan"]["windows"]
        assert view["reason"] == "ok"


def test_percent_outside_zero_to_one_hundred_is_unreadable():
    huge = int("9" * 401)
    for used in (-1, 101, huge, "NaN", "Infinity", "-Infinity"):
        probe = read_grok_usage(SESSION_ID, runner=runner(plan_code=0, plan_out=_plan(used), plan_err=""), now=NOW)
        assert probe["plan"]["windows"] is None
        assert probe["plan"]["quota_state"] == "unreadable"
        assert probe["reason"] == "plan_unreadable"
        view = normalize_usage(probe, received_at=NOW)
        assert view["windows"] is None
        assert view["reason"] == "plan_unreadable"
        assert str(used) not in json.dumps(view["windows"])


def test_missing_windows_member_is_unreadable():
    probe = read_grok_usage(
        SESSION_ID,
        runner=runner(plan_code=0, plan_out="{}", plan_err=""),
        now=NOW,
    )
    assert probe["plan"]["windows"] is None
    assert probe["plan"]["quota_state"] == "unreadable"
    assert probe["reason"] == "plan_unreadable"
    assert normalize_usage(probe, received_at=NOW)["windows"] is None


def test_windows_member_not_a_list_is_unreadable():
    probe = read_grok_usage(
        SESSION_ID,
        runner=runner(plan_code=0, plan_out='{"windows":{"used_percent":1}}', plan_err=""),
        now=NOW,
    )
    assert probe["plan"]["windows"] is None
    assert probe["plan"]["quota_state"] == "unreadable"
    assert probe["reason"] == "plan_unreadable"
    assert normalize_usage(probe, received_at=NOW)["windows"] is None


def test_normalize_drops_windows_unless_reason_ok():
    probe = read_grok_usage(SESSION_ID, runner=runner(), now=NOW)
    probe["reason"] = "plan_unreadable"
    probe["plan"]["windows"] = [{"used_percent": 12, "resets_at": "2026-12-14T00:00:00Z"}]
    view = normalize_usage(probe, received_at=NOW)
    assert view["reason"] == "plan_unreadable"
    assert view["windows"] is None


def _overlong_integer() -> str:
    return "9" * (sys.get_int_max_str_digits() + 1)


def test_overlong_integer_plan_is_unparseable():
    digits = _overlong_integer()
    body = '{"windows":[{"used_percent":' + digits + ',"resets_at":"2026-12-14T00:00:00Z"}]}'
    probe = read_grok_usage(
        SESSION_ID,
        runner=runner(plan_code=0, plan_out=body, plan_err=""),
        now=NOW,
    )
    assert probe["plan"]["windows"] is None
    assert probe["reason"] == "plan_unparseable"
    assert digits not in json.dumps(probe)


def test_overlong_integer_session_matches_unparseable_body():
    digits = _overlong_integer()
    session_out = '{"updatedAt":"2026-12-07T10:52:57Z","session":{"turnCount":' + digits + "}}"
    probe = read_grok_usage(SESSION_ID, runner=runner(session_out=session_out), now=NOW)
    other = read_grok_usage(SESSION_ID, runner=runner(session_out="not-json"), now=NOW)
    assert probe["session"] == other["session"]
    assert digits not in json.dumps(probe)


def test_unparseable_plan_is_not_ok():
    probe = read_grok_usage(SESSION_ID, runner=runner(plan_code=0, plan_out="not-json", plan_err=""), now=NOW)
    assert probe["plan"]["windows"] is None
    assert probe["reason"] == "plan_unparseable"
    assert normalize_usage(probe, received_at=NOW)["reason"] == "plan_unparseable"


def test_missing_session_id_fails_closed():
    seen = runner()
    with pytest.raises(GrokUsageError):
        read_grok_usage("", runner=seen, now=NOW)
    with pytest.raises(GrokUsageError):
        read_grok_usage("has space", runner=seen, now=NOW)
    with pytest.raises(GrokUsageError):
        read_grok_usage(SESSION_ID, runner=seen, now=datetime(2026, 12, 7, 11, 5))
    assert seen.calls == []
