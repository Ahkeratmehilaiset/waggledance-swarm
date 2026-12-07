# SPDX-License-Identifier: BUSL-1.1
"""Capacity pacing with quantized readers and explicit unavailable windows."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import tools.wd_capacity_pacing as pacing
from tools.lane_profile_catalog import load_catalog
from tools.wd_capacity_pacing import pace_windows, recommend

ROOT = Path(__file__).resolve().parents[2]
CATALOG, _ = load_catalog(ROOT / "tests" / "fixtures" / "lane_profile_catalog_frozen_20260927.json")
NOW = datetime(2026, 9, 27, 12, 0, tzinfo=timezone.utc)
CURRENT = {"fable-5": "claude-opus-5-5-medium", "claude-rco-1": "claude-sonnet-5-xhigh",
           "claude-rco-2": "claude-sonnet-5-xhigh", "codex-lead-1": "codex-gpt-5.6-sol-medium",
           "codex-tools-1": "codex-gpt-5.6-terra-medium"}


def approved_catalog() -> dict:
    catalog = json.loads(json.dumps(CATALOG))
    for number, profile in enumerate(catalog["capacity_policy"]["profiles"].values()):
        profile.update(approved=True, qualification_ref=f"qual-{number:03d}")
    return catalog


def sample(provider, window, used, *, hours_ago, reset_in_hours, duration=None, limit=None):
    return {"provider": provider, "limit_id": limit or provider, "window": window, "used_percent": float(used),
            "resets_at": (NOW + timedelta(hours=reset_in_hours)).timestamp(),
            "duration_minutes": duration or pacing.KNOWN_WINDOW_MINUTES.get(window, 10080),
            "observed_at": NOW - timedelta(hours=hours_ago)}


def series(provider, window, start, end, *, span_hours=10, reset_in_hours=100.0, duration=None):
    """Two samples: ``start`` percent ``span_hours`` ago, ``end`` percent now."""
    return [sample(provider, window, start, hours_ago=span_hours, reset_in_hours=reset_in_hours, duration=duration),
            sample(provider, window, end, hours_ago=0, reset_in_hours=reset_in_hours, duration=duration)]


def world(*, claude_week=(20, 22), claude_5h=(2, 3), codex=(5, 10), week_reset=100.0, codex_reset=100.0):
    """Defaults: Claude week 22 + 0.2 * 100 = 42 % and Codex 10 + 0.5 * 100 = 60 % at reset (both underused)."""
    return (series("claude", "seven_day", *claude_week, reset_in_hours=week_reset)
            + series("claude", "five_hour", *claude_5h, span_hours=1, reset_in_hours=2)
            + series("codex", "primary", *codex, reset_in_hours=codex_reset))


def lanes(samples, catalog=None, current=None, work_mode="production"):
    catalog = catalog or approved_catalog()
    return recommend(catalog, pace_windows(samples, now=NOW), current or CURRENT, work_mode=work_mode)



CLAUDE_WEEK = "claude/claude/seven_day"
CLAUDE_FIVE_HOUR = "claude/claude/five_hour"
CLAUDE_LANES = ("fable-5", "claude-rco-1", "claude-rco-2")


def test_flat_integer_series_is_rate_unknown():
    rows = [
        sample("claude", "seven_day", 68, hours_ago=age, reset_in_hours=50)
        for age in (2, 1, 0)
    ]

    window = pace_windows(rows, now=NOW)[CLAUDE_WEEK]

    assert (window["verdict"], window["reason"]) == ("unknown", "rate_unknown")
    assert window["rate_percent_per_hour"] is None
    assert window["forecast_percent_at_reset"] is None


def test_flat_series_never_recommends_a_raise():
    result = lanes(world(claude_week=(68, 68)))

    assert all(result[lane]["verdict"] != "raise" for lane in CLAUDE_LANES)
    assert "capacity_unknown" in result["claude-rco-1"]["reasons"]
    assert CLAUDE_WEEK in result["claude-rco-1"]["blocked_by"]
    assert result["codex-lead-1"]["verdict"] == "raise"
    assert result["codex-lead-1"]["target_profile"] == "codex-gpt-6-sol-high"


def test_a_moving_integer_series_still_paces():
    rows = series("claude", "seven_day", 68, 70, span_hours=4, reset_in_hours=10)

    window = pace_windows(rows, now=NOW)[CLAUDE_WEEK]

    assert window["rate_percent_per_hour"] == 0.5
    assert window["forecast_percent_at_reset"] == 75.0
    assert window["verdict"] == "on_pace"


def test_a_long_flat_stretch_then_one_step_still_paces():
    rows = [
        sample("claude", "seven_day", used, hours_ago=age, reset_in_hours=10)
        for age, used in ((3, 68), (2, 68), (1, 68), (0, 69))
    ]

    window = pace_windows(rows, now=NOW)[CLAUDE_WEEK]

    assert window["samples"] == 4
    assert window["rate_percent_per_hour"] == 0.3333
    assert window["verdict"] != "unknown"


def test_two_subjects_with_different_resets_never_mix():
    rows = [
        dict(sample("claude", "seven_day", 20, hours_ago=4.1, reset_in_hours=50),
             subject="A", account_pool=None),
        dict(sample("claude", "seven_day", 24, hours_ago=0.1, reset_in_hours=50),
             subject="A", account_pool=None),
        dict(sample("claude", "seven_day", 60, hours_ago=0, reset_in_hours=30),
             subject="B", account_pool=None),
    ]

    window = pace_windows(rows, now=NOW)[CLAUDE_WEEK]

    assert (window["subject"], window["samples"], window["reason"]) == ("B", 1, "rate_unknown")
    assert len(window["identities"]) == 2
    by_subject = {entry["subject"]: entry for entry in window["identities"]}
    assert by_subject["A"]["samples"] == 2
    assert by_subject["A"]["rate_percent_per_hour"] == 1.0
    assert by_subject["B"]["samples"] == 1


def test_an_absent_five_hour_window_parks_the_claude_pool():
    rows = [row for row in world() if row["window"] != "five_hour"]

    result = lanes(rows)

    for lane in CLAUDE_LANES:
        assert result[lane]["verdict"] == "park"
        assert "capacity_unknown" in result[lane]["reasons"]
        assert CLAUDE_FIVE_HOUR in result[lane]["blocked_by"]


def test_a_window_already_reset_is_not_paced():
    rows = series("claude", "seven_day", 50, 55, span_hours=1, reset_in_hours=-0.5)

    window = pace_windows(rows, now=NOW)[CLAUDE_WEEK]

    assert window["reason"] == "window_already_reset"
