# SPDX-License-Identifier: BUSL-1.1
"""Read-only capacity pacer (PR-5): measured pace to reset, shadow recommendations only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

import tools.wd_capacity_pacing as pacing
from tools.lane_profile_catalog import load_catalog
from tools.wd_capacity_lane_view import native_windows
from tools.wd_capacity_pacing import main, pace, pace_windows, read_samples, recommend

ROOT = Path(__file__).resolve().parents[2]
CATALOG, DIGEST = load_catalog(ROOT / "tests" / "fixtures" / "lane_profile_catalog_frozen_20260927.json")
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


# ---------------------------------------------------------------- pacing math

def test_forecast_is_used_plus_measured_rate_until_reset():
    paced = pace_windows(series("codex", "primary", 10, 20, span_hours=10, reset_in_hours=50), now=NOW)
    window = paced["codex/codex/primary"]
    assert window["rate_percent_per_hour"] == 1.0
    assert window["forecast_percent_at_reset"] == 70.0 and window["verdict"] == "underused"


@pytest.mark.parametrize("end,reset,verdict", [
    (20, 50, "underused"),      # 20 + 1 * 50 = 70, exactly the underused bound
    (21, 50, "on_pace"),        # 21 + 1.1 * 50 = 76
    (40, 50, "overrun"),        # 40 + 3 * 50 = 190
    (20, 74.9, "on_pace"),      # just under 95
    (20, 75, "overrun"),        # 20 + 75 = 95, exactly the overrun bound
])
def test_verdict_bounds(end, reset, verdict):
    paced = pace_windows(series("codex", "primary", 10, end, span_hours=10, reset_in_hours=reset), now=NOW)
    assert paced["codex/codex/primary"]["verdict"] == verdict


def test_a_used_up_window_is_exhausted():
    paced = pace_windows(series("codex", "primary", 90, 100, reset_in_hours=5), now=NOW)
    assert paced["codex/codex/primary"]["verdict"] == "exhausted"


@pytest.mark.parametrize("rows,reason", [
    ([sample("codex", "primary", 5, hours_ago=0.2, reset_in_hours=10),
      sample("codex", "primary", 6, hours_ago=0, reset_in_hours=10)], "rate_unknown"),        # 12 min span
    ([sample("codex", "primary", 5, hours_ago=0.1, reset_in_hours=10)], "rate_unknown"),     # one fresh sample
    ([sample("codex", "primary", 5, hours_ago=2, reset_in_hours=10),
      sample("codex", "primary", 5, hours_ago=0.3, reset_in_hours=10)], "measurement_stale"),  # 18 min old
    (series("codex", "primary", 5, 6, reset_in_hours=-1), "window_already_reset"),
    ([dict(s, duration_minutes=None) for s in series("claude", "weird", 5, 6)], "window_duration_unknown"),
])
def test_unknown_measurements_never_become_a_verdict(rows, reason):
    window = next(iter(pace_windows(rows, now=NOW).values()))
    assert (window["verdict"], window["reason"]) == ("unknown", reason)


def test_exactly_the_minimum_span_and_freshest_age_still_pace():
    rows = [sample("codex", "primary", 5, hours_ago=0.75, reset_in_hours=10),
            sample("codex", "primary", 6, hours_ago=0.25, reset_in_hours=10)]
    assert pace_windows(rows, now=NOW)["codex/codex/primary"]["verdict"] != "unknown"


def test_only_the_current_window_instance_counts():
    # The previous week ended at 90 %; the new instance started at 0 %. Mixing them would invent a rate.
    old = sample("codex", "primary", 90, hours_ago=12, reset_in_hours=-1)
    new = series("codex", "primary", 0, 4, span_hours=4, reset_in_hours=160)
    window = pace_windows([old] + new, now=NOW)["codex/codex/primary"]
    assert window["samples"] == 2 and window["rate_percent_per_hour"] == 1.0


def test_a_falling_counter_inside_one_instance_is_unknown():
    rows = series("codex", "primary", 30, 20, reset_in_hours=10)
    assert pace_windows(rows, now=NOW)["codex/codex/primary"]["reason"] == "rate_unknown"


# ---------------------------------------------------------------- recommendations

def lanes(samples, catalog=None, current=None, work_mode="production"):
    catalog = catalog or approved_catalog()
    return recommend(catalog, pace_windows(samples, now=NOW), current or CURRENT, work_mode=work_mode)


def test_underused_pools_raise_one_lane_per_pool_in_priority_order():
    result = lanes(world())
    assert (result["claude-rco-1"]["verdict"], result["claude-rco-1"]["target_profile"]) == \
        ("raise", "claude-opus-5-5-xhigh")                       # reviewers first
    assert result["claude-rco-2"]["reasons"] == ["raise_queued_one_step_per_pool"]
    assert result["fable-5"]["verdict"] == "same"
    assert (result["codex-lead-1"]["verdict"], result["codex-lead-1"]["target_profile"]) == \
        ("raise", "codex-gpt-6-sol-high")                        # lead before tools
    assert result["codex-tools-1"]["reasons"] == ["raise_queued_one_step_per_pool"]


def test_an_unapproved_target_is_shown_but_never_raised_and_takes_no_slot():
    result = lanes(world(), catalog=CATALOG)                     # shipped catalog: nothing approved
    for lane in CURRENT:
        assert result[lane]["verdict"] == "park"
        assert result[lane]["reasons"] == ["capacity_would_expire_unused", "target_not_approved"]
    assert result["codex-tools-1"]["target_profile"] == "codex-gpt-6-sol-high"


def test_an_overrun_lowers_producers_and_never_reviewers():
    result = lanes(world(claude_week=(60, 80), week_reset=40))  # 80 + 2 * 40 = 160
    assert (result["fable-5"]["verdict"], result["fable-5"]["target_profile"]) == ("lower", "claude-opus-5-5-medium") \
        or result["fable-5"]["reasons"][-1] == "at_floor"
    assert result["claude-rco-1"]["reasons"] == ["pool_overrun_before_reset", "reviewer_never_lowered"]
    assert result["claude-rco-1"]["verdict"] == "park"


def test_a_producer_above_its_floor_is_lowered_on_overrun():
    current = dict(CURRENT, **{"fable-5": "claude-opus-5-5-xhigh"})
    result = lanes(world(claude_week=(60, 80), week_reset=40), current=current)
    assert (result["fable-5"]["verdict"], result["fable-5"]["target_profile"]) == ("lower", "claude-opus-5-5-medium")


def test_a_producer_at_its_floor_parks_on_overrun():
    result = lanes(world(claude_week=(60, 80), week_reset=40))
    assert result["fable-5"]["reasons"] == ["pool_overrun_before_reset", "at_floor"]


def test_a_short_window_blocks_a_raise_but_never_justifies_one():
    busy_5h = world(claude_5h=(10, 90))                          # 5 h window overruns, week underused
    result = lanes(busy_5h)
    assert result["claude-rco-1"]["verdict"] == "park" and "pool_overrun_before_reset" in result["claude-rco-1"]["reasons"]
    quiet_week = world(claude_week=(40, 44), claude_5h=(0, 1))   # week forecast 84%; 5 h forecast 3%
    assert lanes(quiet_week)["claude-rco-1"]["verdict"] == "same"


def test_a_flat_integer_short_window_parks_its_pool():
    rows = world(claude_week=(40, 44), claude_5h=(0, 0))
    short_key = "claude/claude/five_hour"

    window = pace_windows(rows, now=NOW)[short_key]
    assert (window["verdict"], window["reason"]) == ("unknown", "rate_unknown")
    assert window["rate_percent_per_hour"] is None
    assert window["forecast_percent_at_reset"] is None

    result = lanes(rows)
    for lane in ("fable-5", "claude-rco-1", "claude-rco-2"):
        assert result[lane]["verdict"] == "park"
        assert result[lane]["reasons"] == ["capacity_unknown"]
        assert result[lane]["blocked_by"] == [short_key]


def test_unknown_capacity_parks_every_lane_of_that_pool():
    rows = series("codex", "primary", 5, 10)                     # no Claude samples at all
    result = lanes(rows)
    assert result["fable-5"]["reasons"] == ["capacity_unknown"]
    assert "claude/claude/seven_day" in result["fable-5"]["blocked_by"]
    assert result["codex-lead-1"]["verdict"] == "raise"


def test_an_unverified_current_profile_parks():
    result = lanes(world(), current={"fable-5": "claude-sonnet-5-xhigh"})  # not in fable-5's allowed list
    assert result["fable-5"]["reasons"] == ["current_profile_unverified"]
    assert result["codex-lead-1"]["reasons"] == ["current_profile_unverified"]


def test_a_lane_already_at_its_strongest_stays():
    current = dict(CURRENT, **{"claude-rco-1": "claude-opus-5-5-xhigh"})
    result = lanes(world(), current=current)
    assert (result["claude-rco-1"]["verdict"], result["claude-rco-1"]["reasons"]) == ("same", ["at_strongest"])
    assert result["claude-rco-2"]["verdict"] == "raise"         # the pool slot goes to the next lane


def test_conserve_lowers_producers_first_and_raises_nobody():
    current = dict(CURRENT, **{"fable-5": "claude-opus-5-5-xhigh", "codex-tools-1": "codex-gpt-6-sol-high"})
    result = lanes(world(), current=current, work_mode="conserve")
    assert (result["fable-5"]["verdict"], result["fable-5"]["reasons"]) == ("lower", ["work_mode_conserve"])
    assert result["codex-tools-1"]["verdict"] == "lower"
    assert all(result[lane]["verdict"] != "raise" for lane in result)


def test_planning_keeps_the_same_safety_rules():
    result = lanes(world(claude_week=(60, 80), week_reset=40), work_mode="planning")
    assert result["claude-rco-1"]["verdict"] == "park"          # an overrun still wins over planning


def test_unknown_work_mode_is_refused():
    with pytest.raises(ValueError):
        lanes(world(), work_mode="turbo")


def test_report_is_advisory_and_names_unobserved_providers():
    report = pace(approved_catalog(), DIGEST, world(), CURRENT, now=NOW)
    assert report["execution_allowed"] is False and report["catalog_sha256"] == DIGEST
    assert report["unpaced_providers"] == [{"provider": "grok", "reason": "capacity_unobserved"}]
    assert "per_lane_cost_not_attributed" in report["limitations"]


# ---------------------------------------------------------------- the observer store

def make_store(path: Path, rows: list[dict], *, wal: bool = False) -> Path:
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE observations (sequence INTEGER PRIMARY KEY, provider TEXT NOT NULL, data TEXT NOT NULL)")
    for row in rows:
        db.execute("INSERT INTO observations(provider,data) VALUES (?,?)", (row["provider"], json.dumps(row)))
    db.commit()
    db.close()
    return path


def codex_row(used, at, reset):
    return {"provider": "codex", "observed_at": at.isoformat(),
            "payload": {"rateLimitsByLimitId": {"codex": {"limitId": "codex", "rateLimitReachedType": None,
                                                           "primary": {"usedPercent": used, "resetsAt": reset,
                                                                       "windowDurationMins": 10080}}}}}


def claude_row(week, hour5, at, week_reset, hour_reset):
    return {"provider": "claude", "observed_at": at.isoformat(),
            "payload": {"rate_limits": {"seven_day": {"used_percentage": week, "resets_at": week_reset},
                                        "five_hour": {"used_percentage": hour5, "resets_at": hour_reset}}}}


def test_samples_are_read_from_the_collector_row_format(tmp_path):
    now = datetime.now(timezone.utc)
    reset = int((now + timedelta(days=5)).timestamp())
    store = make_store(tmp_path / "obs.sqlite", [
        codex_row(5, now - timedelta(hours=10), reset), codex_row(15, now - timedelta(minutes=1), reset),
        claude_row(20, 3, now - timedelta(minutes=2), reset, int((now + timedelta(hours=2)).timestamp())),
        dict(codex_row(99, now, reset), reason="collection_failed"),  # a failed poll never counts, payload or not
        {"provider": "grok", "observed_at": now.isoformat()}])
    samples = read_samples(store)
    keys = sorted((s["provider"], s["window"], s["used_percent"]) for s in samples)
    assert keys == [("claude", "five_hour", 3.0), ("claude", "seven_day", 20.0),
                    ("codex", "primary", 5.0), ("codex", "primary", 15.0)]
    assert {s["duration_minutes"] for s in samples if s["window"] == "five_hour"} == {300}


def test_reading_never_changes_the_store(tmp_path):
    now = datetime.now(timezone.utc)
    store = make_store(tmp_path / "obs.sqlite", [codex_row(5, now, int((now + timedelta(days=1)).timestamp()))])
    before = hashlib.sha256(store.read_bytes()).hexdigest()
    read_samples(store)
    assert hashlib.sha256(store.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["obs.sqlite"]


def test_a_wal_store_is_refused(tmp_path):
    store = make_store(tmp_path / "obs.sqlite", [], wal=True)
    with pytest.raises(ValueError, match="WAL"):
        read_samples(store)


@pytest.mark.parametrize("content", [b"", b"not sqlite at all", b"SQLite format 3\x00" + b"\x00" * 84])
def test_non_stores_are_refused(tmp_path, content):
    path = tmp_path / "obs.sqlite"
    path.write_bytes(content)
    with pytest.raises(ValueError):
        read_samples(path)


@pytest.mark.parametrize("payload", [None, [], "x", {"rateLimitsByLimitId": "x"},
                                     {"rateLimitsByLimitId": {"codex": {"limitId": "codex",
                                                                        "primary": {"usedPercent": "5"}}}}])
def test_hostile_rows_are_skipped(tmp_path, payload):
    now = datetime.now(timezone.utc)
    store = make_store(tmp_path / "obs.sqlite", [{"provider": "codex", "observed_at": now.isoformat(),
                                                  "payload": payload}])
    assert read_samples(store) == []


def test_cli_prints_one_report_and_exits_zero(tmp_path, capsys):
    now = datetime.now(timezone.utc)
    reset = int((now + timedelta(days=5)).timestamp())
    store = make_store(tmp_path / "obs.sqlite", [codex_row(5, now - timedelta(hours=10), reset),
                                                 codex_row(6, now - timedelta(minutes=1), reset)])
    code = main(["--store", str(store), "--current-profiles", json.dumps({"codex-lead-1": "codex-gpt-5.6-sol-medium"}),
                 "--catalog", str(ROOT / "tests" / "fixtures" / "lane_profile_catalog_frozen_20260927.json")])
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["execution_allowed"] is False
    assert report["lanes"]["codex-lead-1"]["target_profile"] == "codex-gpt-6-sol-high"


@pytest.mark.parametrize("current", ['[]', '{"nobody": "x"}', 'not json'])
def test_cli_refuses_bad_current_profiles(tmp_path, capsys, current):
    store = make_store(tmp_path / "obs.sqlite", [])
    assert main(["--store", str(store), "--current-profiles", current]) == 2
    assert json.loads(capsys.readouterr().out)["execution_allowed"] is False


def test_cli_refuses_a_missing_store(tmp_path, capsys):
    assert main(["--store", str(tmp_path / "missing.sqlite")]) == 2
    assert "error" in json.loads(capsys.readouterr().out)



def test_a_short_window_on_pace_does_not_block_a_raise():
    # Week underused (22 + 0.2 * 100 = 42 %), five-hour window on pace (60 + 10 * 2 = 80 %):
    # only an overrun of a short window blocks a raise.
    result = lanes(world(claude_5h=(50, 60)))
    assert (result["claude-rco-1"]["verdict"], result["claude-rco-1"]["target_profile"]) ==         ("raise", "claude-opus-5-5-xhigh")



@pytest.mark.parametrize("schema", [
    "CREATE TABLE observations (sequence INTEGER PRIMARY KEY, provider TEXT)",          # no data column
    "CREATE TABLE observations (x INTEGER)",                                             # no sequence column
])
def test_a_real_store_with_the_wrong_shape_is_a_clean_refusal(tmp_path, capsys, schema):
    # claude-rco-1 B1: a malformed-but-real SQLite store must be a ValueError, never an sqlite3 crash.
    path = tmp_path / "obs.sqlite"
    db = sqlite3.connect(path)
    db.execute(schema)
    db.commit()
    db.close()
    with pytest.raises(ValueError, match="unreadable"):
        read_samples(path)
    assert main(["--store", str(path)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["execution_allowed"] is False and "unreadable" in report["error"]


def test_a_corrupted_page_is_a_clean_refusal(tmp_path, capsys):
    now = datetime.now(timezone.utc)
    store = make_store(tmp_path / "obs.sqlite",
                       [codex_row(i, now, int((now + timedelta(days=1)).timestamp())) for i in range(200)])
    data = bytearray(store.read_bytes())
    data[4096:8192] = bytes([255]) * 4096            # destroy the second page
    store.write_bytes(bytes(data))
    assert main(["--store", str(store)]) == 2
    assert json.loads(capsys.readouterr().out)["execution_allowed"] is False



@pytest.mark.parametrize("values", [(20, 80, 21), (20, 30, 25, 40), (10, 9, 50)])
def test_a_counter_that_falls_anywhere_has_no_rate(values):
    # Lead review of #1741: first and last alone must not decide; any dip means rate_unknown.
    hours = len(values) - 1
    rows = [sample("codex", "primary", v, hours_ago=hours - i, reset_in_hours=100) for i, v in enumerate(values)]
    window = pace_windows(rows, now=NOW)["codex/codex/primary"]
    assert (window["verdict"], window["reason"], window["rate_percent_per_hour"]) == ("unknown", "rate_unknown", None)


def test_a_flat_then_rising_counter_still_has_a_rate():
    rows = [sample("codex", "primary", v, hours_ago=3 - i, reset_in_hours=100) for i, v in enumerate((20, 20, 21, 23))]
    assert pace_windows(rows, now=NOW)["codex/codex/primary"]["rate_percent_per_hour"] == 1.0


# ---------------------------------------------------------------- one series per subject and pool (F19C-1)

def bound(row, subject, pool):
    return dict(row, subject=subject, account_pool=pool)


def test_another_subjects_samples_under_the_same_key_and_reset_are_never_this_series():
    # Subject A: 30 -> 31 over 40 minutes. Subject B (another account, same key, same reset) reports 80 between them.
    own = [bound(sample("codex", "primary", used, hours_ago=age, reset_in_hours=100), "a" * 64, "codex-pro-a")
           for used, age in ((30, 41 / 60), (31, 1 / 60))]
    other = bound(sample("codex", "primary", 80, hours_ago=20 / 60, reset_in_hours=100), "b" * 64, "codex-pro-b")
    window = pace_windows(own + [other], now=NOW)["codex/codex/primary"]
    assert (window["subject"], window["account_pool"], window["samples"]) == ("a" * 64, "codex-pro-a", 2)
    assert (window["reason"], window["rate_percent_per_hour"]) == (None, 1.5)   # 30 -> 31 in 40 min, no dip to 80


def test_the_same_subject_in_another_pool_is_another_series():
    own = [bound(sample("codex", "primary", used, hours_ago=age, reset_in_hours=100), "a" * 64, "codex-pro-a")
           for used, age in ((30, 41 / 60), (31, 1 / 60))]
    other = bound(sample("codex", "primary", 80, hours_ago=20 / 60, reset_in_hours=100), "a" * 64, None)
    window = pace_windows(own + [other], now=NOW)["codex/codex/primary"]
    assert (window["account_pool"], window["samples"], window["rate_percent_per_hour"]) == ("codex-pro-a", 2, 1.5)


def test_the_newest_subject_names_the_entry_and_its_own_samples_only():
    older = [bound(sample("codex", "primary", used, hours_ago=age, reset_in_hours=100), "a" * 64, "codex-pro-a")
             for used, age in ((30, 2), (31, 1))]
    newest = bound(sample("codex", "primary", 50, hours_ago=0, reset_in_hours=100), "b" * 64, "codex-pro-b")
    window = pace_windows(older + [newest], now=NOW)["codex/codex/primary"]
    assert (window["subject"], window["account_pool"], window["samples"]) == ("b" * 64, "codex-pro-b", 1)
    assert (window["verdict"], window["reason"]) == ("unknown", "rate_unknown")   # one sample: never a guessed rate


def test_unbound_samples_pace_as_before_and_say_so():
    # An older producer or the switch policy gives no subject or pool: the pair is (None, None), the math is unchanged.
    window = pace_windows(series("codex", "primary", 10, 20, span_hours=10, reset_in_hours=50), now=NOW)[
        "codex/codex/primary"]
    assert (window["subject"], window["account_pool"], window["rate_percent_per_hour"]) == (None, None, 1.0)


def test_samples_carry_the_rows_own_subject_and_only_a_verified_pool(tmp_path):
    now = datetime.now(timezone.utc)
    reset = int((now + timedelta(days=5)).timestamp())
    hour = int((now + timedelta(hours=2)).timestamp())
    store = make_store(tmp_path / "obs.sqlite", [
        dict(codex_row(5, now - timedelta(minutes=3), reset), auth_context_id="a" * 64, account_pool="codex-pro-a",
             pool_identity_state="verified_binding"),
        dict(codex_row(6, now - timedelta(minutes=2), reset), auth_context_id="b" * 64, account_pool="codex-pro-b",
             pool_identity_state="binding_expired"),
        dict(claude_row(20, 3, now - timedelta(minutes=1), reset, hour), native_thread_id="sess-1",
             account_pool="claude-max-a", pool_identity_state="verified_binding"),
        codex_row(7, now, reset)])
    got = sorted((s["used_percent"], s["subject"], s["account_pool"]) for s in read_samples(store)
                 if s["window"] in ("primary", "seven_day"))
    assert got == [(5.0, "a" * 64, "codex-pro-a"), (6.0, "b" * 64, None), (7.0, None, None),
                   (20.0, "sess-1", "claude-max-a")]


# ---------------------------------------------------------------- every identity keeps its own series (RCO1 P55-1)

def two_accounts(a_age=(0.75, 0.2), b_age=(1.5, 0)):
    a = [bound(sample("codex", "primary", used, hours_ago=age, reset_in_hours=100), "a" * 64, "codex-pro-a")
         for used, age in zip((30, 31), a_age)]
    b = [bound(sample("codex", "primary", used, hours_ago=age, reset_in_hours=100), "b" * 64, "codex-pro-b")
         for used, age in zip((60, 70), b_age)]
    return a, b


def series_of(window, subject, pool):
    found = [s for s in window["identities"] if (s["subject"], s["account_pool"]) == (subject, pool)]
    assert len(found) == 1, window["identities"]
    return found[0]


def test_an_older_account_keeps_its_own_series_beside_the_newest_one():
    a, b = two_accounts()
    window = pace_windows(a + b, now=NOW)["codex/codex/primary"]
    assert (window["subject"], window["samples"]) == ("b" * 64, 2)          # the top entry is the newest, as before
    own = series_of(window, "a" * 64, "codex-pro-a")
    assert (own["samples"], own["rate_percent_per_hour"], own["used_percent"]) == (2, round(1 / 0.55, 4), 31.0)
    other = series_of(window, "b" * 64, "codex-pro-b")
    assert (other["samples"], other["rate_percent_per_hour"]) == (2, round(10 / 1.5, 4))
    assert "identities" not in own and "identities" not in other


def test_the_identity_series_do_not_depend_on_input_order():
    a, b = two_accounts()
    # b + a sees account b first, a + b sees account a first: the index order must not follow either.
    forward, backward = pace_windows(a + b, now=NOW), pace_windows(b + a, now=NOW)
    assert forward == backward
    assert [s["subject"] for s in forward["codex/codex/primary"]["identities"]] == ["a" * 64, "b" * 64]


def test_the_top_entry_is_exactly_the_newest_identitys_series():
    a, b = two_accounts()
    window = pace_windows(a + b, now=NOW)["codex/codex/primary"]
    assert {k: v for k, v in window.items() if k != "identities"} == series_of(window, "b" * 64, "codex-pro-b")


def test_unbound_samples_are_their_own_series_and_never_join_a_bound_one():
    a, _ = two_accounts()
    unbound = [sample("codex", "primary", 90, hours_ago=0.5, reset_in_hours=100)]
    window = pace_windows(a + unbound, now=NOW)["codex/codex/primary"]
    assert (window["subject"], window["account_pool"]) == ("a" * 64, "codex-pro-a")
    assert series_of(window, None, None)["samples"] == 1
    assert series_of(window, "a" * 64, "codex-pro-a")["samples"] == 2


# ---------------------------------------------------------------- all-provider fill-limit & days-to-reset

def _worker_store(path: Path, obs_rows: list[dict], worker_rows: list[tuple]) -> Path:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE observations (sequence INTEGER PRIMARY KEY, provider TEXT NOT NULL, data TEXT NOT NULL)")
    db.execute("CREATE TABLE worker_usage (provider TEXT PRIMARY KEY, started REAL NOT NULL, data TEXT, reason TEXT)")
    for row in obs_rows:
        db.execute("INSERT INTO observations(provider,data) VALUES (?,?)", (row["provider"], json.dumps(row)))
    for provider, started, data, reason in worker_rows:
        raw = None if data is None else json.dumps(data)
        db.execute("INSERT INTO worker_usage(provider,started,data,reason) VALUES (?,?,?,?)",
                   (provider, started, raw, reason))
    db.commit()
    db.close()
    return path


def _profile(model=None, effort=None, freshness="unknown", reason=None):
    return {"model": model, "effort": effort, "source": None, "observed_at": None,
            "freshness": freshness, "reason": reason}


def _seven_lane_view(now: datetime) -> dict:
    return {
        "schema": "wd.capacity-lane-view.v1",
        "observed_at": now.isoformat().replace("+00:00", "Z"),
        "execution_allowed": False,
        "lanes": [
            {"lane": "codex-lead-1", "provider": "codex", "session_ref": "SECRET_CODEX_SESS_1",
             "pool_ref": "pool-codex", "mapping_source": "operator_declared",
             "declared_profile": _profile("gpt-6.2-sol", "high"), "requested": _profile(),
             "read_back": _profile("gpt-6.2-sol", "high", "fresh"), "effective": _profile("gpt-6.2-sol", "high", "fresh"),
             "controllable_boundary": "unknown", "auth_state": "authenticated", "activity_state": "active"},
            {"lane": "codex-tools-1", "provider": "codex", "session_ref": "SECRET_CODEX_SESS_2",
             "pool_ref": "pool-codex", "mapping_source": "operator_declared",
             "declared_profile": _profile("gpt-6.2-sol", "high"), "requested": _profile(),
             "read_back": _profile("gpt-6.2-sol", "high", "fresh"), "effective": _profile("gpt-6.2-sol", "high", "fresh"),
             "controllable_boundary": "unknown", "auth_state": "authenticated", "activity_state": "active"},
            {"lane": "fable-5", "provider": "claude", "session_ref": "SECRET_CLAUDE_SESS_1",
             "pool_ref": "pool-claude", "mapping_source": "operator_declared",
             "declared_profile": _profile("claude-opus-5-5", "high"), "requested": _profile(),
             "read_back": _profile("claude-opus-5-5", "high", "fresh"), "effective": _profile("claude-opus-5-5", "high", "fresh"),
             "controllable_boundary": "unknown", "auth_state": "authenticated", "activity_state": "active"},
            {"lane": "claude-rco-1", "provider": "claude", "session_ref": "SECRET_CLAUDE_SESS_2",
             "pool_ref": "pool-claude", "mapping_source": "operator_declared",
             "declared_profile": _profile("claude-opus-5-5", "high"), "requested": _profile(),
             "read_back": _profile("claude-opus-5-5", "high", "fresh"), "effective": _profile("claude-opus-5-5", "high", "fresh"),
             "controllable_boundary": "unknown", "auth_state": "authenticated", "activity_state": "active"},
            {"lane": "claude-rco-2", "provider": "claude", "session_ref": "SECRET_CLAUDE_SESS_3",
             "pool_ref": "pool-claude", "mapping_source": "operator_declared",
             "declared_profile": _profile("claude-opus-5-5", "high"), "requested": _profile(),
             "read_back": _profile("claude-opus-5-5", "high", "stale"), "effective": _profile(reason="stale_read_back"),
             "controllable_boundary": "unknown", "auth_state": "unknown", "activity_state": "idle"},
            {"lane": "gemini-build-1", "provider": "gemini", "session_ref": "SECRET_GEMINI_SESS_1",
             "pool_ref": "pool-gemini", "mapping_source": "operator_declared",
             "declared_profile": _profile(), "requested": _profile("gemini-4-neon", None, "fresh"),
             "read_back": _profile(), "effective": _profile(),
             "controllable_boundary": "unknown", "auth_state": "authenticated", "activity_state": "active"},
            {"lane": "grok-build-1", "provider": "grok", "session_ref": "SECRET_GROK_SESS_1",
             "pool_ref": "pool-grok", "mapping_source": "operator_declared",
             "declared_profile": _profile(), "requested": _profile(),
             "read_back": _profile(), "effective": _profile(),
             "controllable_boundary": "unknown", "auth_state": "unknown", "activity_state": "active"},
        ],
        "pools": [
            {"pool_ref": "pool-codex", "provider": "codex", "lanes": ["codex-lead-1", "codex-tools-1"],
             "external_use": True, "mapping_source": "operator_declared", "windows": [],
             "reason": "executable_pin_unavailable"},
            {"pool_ref": "pool-claude", "provider": "claude", "lanes": ["fable-5", "claude-rco-1", "claude-rco-2"],
             "external_use": True, "mapping_source": "operator_declared", "reason": None,
             "windows": [
                 {"limit_id": "claude", "name": "five_hour", "duration_minutes": 300,
                  "used_percent": 15.0, "remaining_percent": 85.0,
                  "resets_at_utc": (now + timedelta(hours=3, minutes=30)).isoformat().replace("+00:00", "Z"),
                  "freshness": "fresh", "state": "ok", "reason": None},
                 {"limit_id": "claude", "name": "seven_day", "duration_minutes": 10080,
                  "used_percent": 76.0, "remaining_percent": 24.0,
                  "resets_at_utc": (now + timedelta(days=2, hours=12)).isoformat().replace("+00:00", "Z"),
                  "freshness": "fresh", "state": "ok", "reason": None},
             ]},
            {"pool_ref": "pool-gemini", "provider": "gemini", "lanes": ["gemini-build-1"],
             "external_use": True, "mapping_source": "operator_declared", "reason": None,
             "windows": [
                 {"limit_id": "gemini", "name": "five_hour", "duration_minutes": 300,
                  "used_percent": 2.61, "remaining_percent": 97.39,
                  "resets_at_utc": (now + timedelta(hours=4)).isoformat().replace("+00:00", "Z"),
                  "freshness": "fresh", "state": "ok", "reason": None},
                 {"limit_id": "gemini", "name": "seven_day", "duration_minutes": 10080,
                  "used_percent": 31.88, "remaining_percent": 68.12,
                  "resets_at_utc": (now + timedelta(days=4, hours=6)).isoformat().replace("+00:00", "Z"),
                  "freshness": "fresh", "state": "ok", "reason": None},
             ]},
            {"pool_ref": "pool-grok", "provider": "grok", "lanes": ["grok-build-1"],
             "external_use": True, "mapping_source": "operator_declared", "windows": [],
             "reason": "plan_read_failed"},
        ],
    }


def test_pace_windows_reports_days_to_reset_and_fill_pace_for_all_providers():
    rows = (
        world(claude_week=(20, 75), claude_5h=(2, 3), codex=(5, 90), week_reset=102.0, codex_reset=48.0)
        + [
            sample("gemini", "seven_day", 31.88, hours_ago=0, reset_in_hours=102.0, duration=10080),
            sample("gemini", "five_hour", 2.61, hours_ago=0, reset_in_hours=4.0, duration=300),
            sample("grok", "window_0", 40.0, hours_ago=0, reset_in_hours=120.0, duration=10080),
        ]
    )
    report = pace(approved_catalog(), DIGEST, rows, CURRENT, now=NOW)
    windows = report["windows"]

    # Single-sample Gemini window keeps verdict=unknown (no guessed burn rate)
    # while accurately reporting days_to_reset, remaining_percent, and linear fill pace.
    gem_week = windows["gemini/gemini/seven_day"]
    assert (gem_week["verdict"], gem_week["reason"]) == ("unknown", "rate_unknown")
    assert gem_week["remaining_percent"] == 68.12
    assert gem_week["days_to_reset"] == 4.25
    assert gem_week["reset_countdown"] == "4d 6h"
    assert gem_week["fill_status"] == "ok"
    assert gem_week["window_elapsed_percent"] == 39.29
    assert gem_week["fill_pace_status"] == "on_pace"

    # Codex critical (>=85%) and Claude warning (>=70%)
    assert windows["codex/codex/primary"]["fill_status"] == "critical"
    assert windows["codex/codex/primary"]["days_to_reset"] == 2.0
    assert windows["codex/codex/primary"]["reset_countdown"] == "2d 0h"
    assert windows["claude/claude/seven_day"]["fill_status"] == "warning"

    # Provider fill summary covers all four providers, and observed Grok leaves unpaced_providers
    summary = report["provider_fill_summary"]
    assert set(summary) == {"codex", "claude", "gemini", "grok"}
    assert summary["gemini"]["longest_window_reset_days"] == 4.25
    assert summary["gemini"]["soonest_reset_countdown"] == "4h 0m"
    assert summary["grok"]["fill_status"] == "ok"
    assert summary["grok"]["longest_window_reset_days"] == 5.0
    assert report["unpaced_providers"] == []


def test_gemini_epoch_zero_inactive_bucket_is_not_expired():
    inactive = {
        "provider": "gemini", "limit_id": "gemini", "window": "five_hour",
        "used_percent": 0.0, "resets_at": 0.0, "duration_minutes": 300,
        "observed_at": NOW, "state": "inactive",
    }
    entry = pace_windows([inactive], now=NOW)["gemini/gemini/five_hour"]
    assert entry["verdict"] == "unknown"
    assert entry["reason"] == "window_inactive"
    assert entry["fill_status"] == "inactive"
    assert entry["days_to_reset"] is None
    assert entry["hours_to_reset"] is None
    assert entry["reset_countdown"] == "inactive"
    assert entry["resets_at_utc"] is None


def test_read_samples_retains_worker_data_as_stale_after_failed_poll(tmp_path):
    now = datetime.now(timezone.utc)
    week_reset = (now + timedelta(days=4, hours=6)).isoformat().replace("+00:00", "Z")
    store = _worker_store(
        tmp_path / "obs.sqlite",
        [codex_row(12, now - timedelta(minutes=2), int((now + timedelta(days=3)).timestamp()))],
        [
            ("gemini", now.timestamp(), {
                "observed_at": now.isoformat(),
                "windows": [
                    {"limit_id": "gemini", "name": "seven_day", "duration_minutes": 10080,
                     "used_percent": 31.88, "remaining_percent": 68.12,
                     "resets_at_utc": week_reset, "freshness": "fresh", "state": "ok"},
                    {"limit_id": "gemini", "name": "five_hour", "duration_minutes": 300,
                     "used_percent": 0.0, "remaining_percent": 100.0,
                     "resets_at_utc": None, "freshness": "fresh", "state": "inactive"},
                    {"limit_id": "gemini", "name": "bad_pair", "duration_minutes": 300,
                     "used_percent": 20.0, "remaining_percent": 20.0,
                     "resets_at_utc": week_reset, "freshness": "fresh", "state": "ok"},
                ],
            }, None),
            ("grok", now.timestamp(), {
                "observed_at": now.isoformat(),
                "windows": [
                    {"limit_id": "grok", "name": "window_0", "duration_minutes": 10080,
                     "used_percent": 50.0, "remaining_percent": 50.0,
                     "resets_at_utc": week_reset, "freshness": "fresh", "state": "ok"},
                ],
            }, "plan_read_failed"),
        ],
    )
    before = hashlib.sha256(store.read_bytes()).hexdigest()
    samples = read_samples(store)
    assert hashlib.sha256(store.read_bytes()).hexdigest() == before

    by_key = {(s["provider"], s["window"]): s for s in samples}
    assert ("codex", "primary") in by_key
    assert ("gemini", "seven_day") in by_key and by_key[("gemini", "seven_day")]["used_percent"] == 31.88
    assert ("gemini", "five_hour") in by_key and by_key[("gemini", "five_hour")]["state"] == "inactive"
    assert ("gemini", "bad_pair") not in by_key
    assert by_key[("grok", "window_0")]["freshness"] == "stale"
    grok = pacing._summarize_provider_fill(pace_windows(samples, now=now))["grok"]
    assert grok["fill_status"] == "stale"
    assert grok["remaining_percent"] is None


def test_summarize_lane_view_fill_reset_covers_all_seven_lanes_and_no_session_leak():
    view = _seven_lane_view(NOW)
    summary = pacing.summarize_lane_view_fill_reset(view)
    assert summary["schema"] == pacing.FILL_RESET_SCHEMA
    assert summary["execution_allowed"] is False
    assert summary["authority"] == "none"

    serialized = json.dumps(summary)
    assert "SECRET_" not in serialized

    by_lane = {row["lane"]: row for row in summary["lanes"]}
    assert len(by_lane) == 7

    # Codex: missing executable pin -> honest unobserved with preserved reason
    assert by_lane["codex-lead-1"]["fill_status"] == "unobserved"
    assert by_lane["codex-lead-1"]["reason"] == "executable_pin_unavailable"
    assert by_lane["codex-lead-1"]["longest_window_reset_days"] is None

    # Claude: warning on 76% seven_day, distinct soonest (5h) vs longest (7d = 2.50d)
    assert by_lane["fable-5"]["fill_status"] == "warning"
    assert by_lane["fable-5"]["limiting_window"] == "seven_day"
    assert by_lane["fable-5"]["used_percent"] == 76.0
    assert by_lane["fable-5"]["remaining_percent"] == 24.0
    assert by_lane["fable-5"]["longest_window_reset_days"] == 2.5
    assert by_lane["fable-5"]["longest_window_reset_countdown"] == "2d 12h"
    assert by_lane["fable-5"]["soonest_reset_window"] == "five_hour"
    assert by_lane["fable-5"]["soonest_reset_countdown"] == "3h 30m"

    # Gemini: ok, 31.88% used / 68.12% left, 4.25d to weekly reset, effective model remains None
    gem = by_lane["gemini-build-1"]
    assert gem["fill_status"] == "ok"
    assert gem["used_percent"] == 31.88
    assert gem["remaining_percent"] == 68.12
    assert gem["longest_window_reset_days"] == 4.25
    assert gem["longest_window_reset_countdown"] == "4d 6h"
    assert gem["soonest_reset_window"] == "five_hour"
    assert gem["effective_model"] is None
    assert gem["requested_model"] == "gemini-4-neon"
    assert "4.25d (4d 6h)" in gem["summary_line"]

    # Grok: plan read failed -> honest unobserved
    assert by_lane["grok-build-1"]["fill_status"] == "unobserved"
    assert by_lane["grok-build-1"]["reason"] == "plan_read_failed"

    table = pacing.format_fill_reset_table(summary)
    assert "gemini-build-1 | gemini | ok | 31.9% | 68.1%" in table
    assert "4.25d (4d 6h)" in table
    assert "executable_pin_unavailable" in table
    assert "plan_read_failed" in table


def test_summarize_lane_view_fail_closed_on_conflicts_stale_unmapped_and_invalid():
    view = {
        "schema": "wd.capacity-lane-view.v1",
        "observed_at": NOW.isoformat().replace("+00:00", "Z"),
        "execution_allowed": False,
        "lanes": [
            {"lane": "lane-conflict", "provider": "codex", "session_ref": None,
             "pool_ref": "pool-bad", "mapping_source": "conflict",
             "declared_profile": _profile(), "requested": _profile(),
             "read_back": _profile(), "effective": _profile(),
             "controllable_boundary": "unknown", "auth_state": "unknown", "activity_state": "unknown"},
            {"lane": "lane-unmapped", "provider": "claude", "session_ref": None,
             "pool_ref": None, "mapping_source": "unknown",
             "declared_profile": _profile(), "requested": _profile(),
             "read_back": _profile(), "effective": _profile(),
             "controllable_boundary": "unknown", "auth_state": "unknown", "activity_state": "unknown"},
            {"lane": "lane-stale", "provider": "gemini", "session_ref": None,
             "pool_ref": "pool-stale", "mapping_source": "operator_declared",
             "declared_profile": _profile(), "requested": _profile(),
             "read_back": _profile(), "effective": _profile(),
             "controllable_boundary": "unknown", "auth_state": "authenticated", "activity_state": "idle"},
        ],
        "pools": [
            {"pool_ref": "pool-bad", "provider": "codex", "lanes": ["lane-conflict"],
             "external_use": True, "mapping_source": "conflict", "reason": "conflicting_pool_binding",
             "windows": [
                 {"limit_id": "codex", "name": "primary", "duration_minutes": 10080,
                  "used_percent": 10.0, "remaining_percent": 90.0,
                  "resets_at_utc": (NOW + timedelta(days=2)).isoformat().replace("+00:00", "Z"),
                  "freshness": "fresh", "state": "ok", "reason": None},
             ]},
            {"pool_ref": "pool-stale", "provider": "gemini", "lanes": ["lane-stale"],
             "external_use": True, "mapping_source": "operator_declared", "reason": None,
             "windows": [
                 {"limit_id": "gemini", "name": "seven_day", "duration_minutes": 10080,
                  "used_percent": 40.0, "remaining_percent": 60.0,
                  "resets_at_utc": (NOW - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                  "freshness": "fresh", "state": "ok", "reason": None},
             ]},
        ],
    }
    summary = pacing.summarize_lane_view_fill_reset(view)
    by_lane = {r["lane"]: r for r in summary["lanes"]}
    assert by_lane["lane-conflict"]["fill_status"] == "conflict"
    assert by_lane["lane-conflict"]["windows"] == []
    assert by_lane["lane-unmapped"]["fill_status"] == "unmapped"
    assert by_lane["lane-stale"]["fill_status"] == "stale"
    assert by_lane["lane-stale"]["longest_window_reset_countdown"] == "unknown"
    assert by_lane["lane-stale"]["windows"][0]["reset_countdown"] == "reset_due"

    with pytest.raises(ValueError, match="now cannot precede"):
        pacing.summarize_lane_view_fill_reset(view, now=NOW - timedelta(seconds=1))
    with pytest.raises(ValueError, match="execution_allowed"):
        pacing.summarize_lane_view_fill_reset(dict(view, execution_allowed=True))
    with pytest.raises(ValueError, match="duplicate JSON key"):
        pacing.parse_lane_view_bytes(b'{"a":1,"a":2}')
    with pytest.raises(ValueError, match="invalid JSON constant"):
        pacing.parse_lane_view_bytes(b'{"a":NaN}')


def test_saved_view_expires_each_window_from_its_observation():
    view = _seven_lane_view(NOW)
    pool = next(pool for pool in view["pools"] if pool["provider"] == "claude")
    five = pool["windows"][0]
    five["received_at"] = NOW.isoformat()
    five["provider_observed_at"] = (NOW - timedelta(seconds=1)).isoformat()
    # The older format has no window timestamp. Its snapshot bounds freshness.
    summary = pacing.summarize_lane_view_fill_reset(view, now=NOW + timedelta(minutes=5))
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")
    assert {w["name"]: w["freshness"] for w in lane["windows"]} == {
        "five_hour": "stale", "seven_day": "fresh",
    }
    summary = pacing.summarize_lane_view_fill_reset(view, now=NOW + timedelta(seconds=301))
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")
    assert lane["fill_status"] == "stale"
    assert lane["remaining_percent"] is None


def test_table_shows_current_profile_and_absolute_next_reset():
    view = _seven_lane_view(NOW)
    lane = next(row for row in view["lanes"] if row["lane"] == "fable-5")
    lane["effective"]["observed_at"] = (NOW - timedelta(seconds=300)).isoformat()

    def cells(at):
        table = pacing.format_fill_reset_table(pacing.summarize_lane_view_fill_reset(view, now=at))
        lines = table.splitlines()
        row = next(line for line in lines if line.startswith("fable-5 |"))
        return dict(zip(lines[1].split(" | "), row.split(" | "), strict=True))

    current = cells(NOW)
    assert (current["MODEL"], current["EFFORT"]) == ("claude-opus-5-5", "high")
    assert current["NEXT_RESET_UTC"] == "2026-09-27T15:30:00Z"
    expired = cells(NOW + timedelta(seconds=1))
    assert (expired["MODEL"], expired["EFFORT"]) == ("?", "?")
    assert expired["NEXT_RESET_UTC"] == current["NEXT_RESET_UTC"]
    stale = cells(NOW + timedelta(seconds=301))
    assert stale["STATUS"] == "stale" and stale["USED"] == "?"
    assert stale["NEXT_RESET_UTC"] == "2026-09-27T15:30:00Z"


def test_cli_lane_view_mode_json_table_and_refusal(tmp_path, capsys):
    good = tmp_path / "lane_view.json"
    prior = datetime.now(timezone.utc) - timedelta(hours=11)
    good.write_text(json.dumps(_seven_lane_view(prior)), encoding="utf-8")

    assert main(["--lane-view", str(good), "--format", "json"]) == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["schema"] == pacing.FILL_RESET_SCHEMA
    assert out_json["execution_allowed"] is False
    assert out_json["snapshot_age_seconds"] >= 11 * 3600 - 1
    assert next(row for row in out_json["lanes"] if row["lane"] == "fable-5")["remaining_percent"] is None

    assert main(["--lane-view", str(good), "--format", "table"]) == 0
    out_table = capsys.readouterr().out
    assert "CAPACITY FILL & RESET SUMMARY" in out_table
    assert "gemini-build-1" in out_table

    bad = tmp_path / "bad.json"
    bad.write_text('{"schema":"wrong"}', encoding="utf-8")
    assert main(["--lane-view", str(bad)]) == 2
    err = json.loads(capsys.readouterr().out)
    assert err["execution_allowed"] is False and "error" in err

@pytest.mark.parametrize("old_state", ["stale", "unknown"])
@pytest.mark.parametrize("fresh_used", [15.0, 75.0])
def test_fill_headline_uses_only_current_windows(old_state, fresh_used):
    view = _seven_lane_view(NOW)
    pool = next(p for p in view["pools"] if p["provider"] == "claude")
    five, week = pool["windows"]
    five.update(used_percent=fresh_used, remaining_percent=100.0 - fresh_used)
    week.update(freshness=old_state, used_percent=95.0, remaining_percent=5.0)
    summary = pacing.summarize_lane_view_fill_reset(view)
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")
    assert lane["used_percent"] == fresh_used
    assert lane["fill_status"] == ("warning" if fresh_used >= 70.0 else "ok")
    assert lane["limiting_window"] == lane["longest_window_name"] == "five_hour"
    assert lane["windows"][1]["fill_status"] == old_state
    note = f"seven_day {old_state}"
    assert lane["unmeasured_windows"] == [note]
    assert note in lane["summary_line"]
    assert note in next(line for line in pacing.format_fill_reset_table(summary).splitlines()
                        if line.startswith("fable-5 |"))
    assert next(row for row in summary["pools"] if row["provider"] == "claude")["unmeasured_windows"] == [note]



def test_provider_fill_excludes_stale_headline():
    rows = [sample("claude", "seven_day", 95, hours_ago=1, reset_in_hours=24),
            sample("claude", "five_hour", 15, hours_ago=0, reset_in_hours=2)]
    provider = pacing._summarize_provider_fill(pace_windows(rows, now=NOW))["claude"]
    assert provider["fill_status"] == "ok"
    assert provider["remaining_percent"] == 85
    assert provider["unmeasured_windows"] == ["seven_day stale"]


def test_fill_distinguishes_conflicting_observations_from_missing():
    view = _seven_lane_view(NOW)
    pool = next(p for p in view["pools"] if p["provider"] == "codex")
    pool["reason"] = "conflicting_observations"
    summary = pacing.summarize_lane_view_fill_reset(view)
    lane = next(row for row in summary["lanes"] if row["lane"] == "codex-lead-1")
    assert lane["fill_status"] == "conflict"
    assert lane["remaining_percent"] is None


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _claude_windows(view: dict) -> dict:
    pool = next(pool for pool in view["pools"] if pool["provider"] == "claude")
    return {window["name"]: window for window in pool["windows"]}


def test_stale_window_note_shows_last_observation_and_keeps_current_quota_unknown(tmp_path, capsys):
    view = _seven_lane_view(NOW)
    claude = _claude_windows(view)
    claude["five_hour"]["received_at"] = _iso(NOW - timedelta(minutes=2))
    claude["five_hour"]["provider_observed_at"] = _iso(NOW - timedelta(minutes=3))
    claude["seven_day"]["received_at"] = _iso(NOW - timedelta(minutes=1))
    at = NOW + timedelta(minutes=10)
    summary = pacing.summarize_lane_view_fill_reset(view, now=at)
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")

    # Current quota stays unknown: no current percentage, status stale.
    assert lane["fill_status"] == "stale"
    assert lane["used_percent"] is None and lane["remaining_percent"] is None
    assert lane["stale_evidence"] == [
        {"window": "seven_day", "freshness": "stale", "last_used_percent": 76.0, "last_remaining_percent": 24.0,
         "observed_at": "2026-09-27T11:59:00Z", "observed_at_basis": "window",
         "received_at": "2026-09-27T11:59:00Z", "provider_observed_at": None, "age_seconds": 660.0,
         "reset_passed": False, "current_quota": "unknown"},
        {"window": "five_hour", "freshness": "stale", "last_used_percent": 15.0, "last_remaining_percent": 85.0,
         "observed_at": "2026-09-27T11:57:00Z", "observed_at_basis": "window",
         "received_at": "2026-09-27T11:58:00Z", "provider_observed_at": "2026-09-27T11:57:00Z",
         "age_seconds": 780.0, "reset_passed": False, "current_quota": "unknown"},
    ]
    # Only a receipt time: the note says received, and that the provider sample time is unknown.
    note = ("seven_day last received 76.0% used at 2026-09-27T11:59:00Z (11m ago), "
            "provider sample time unknown, current unknown")
    assert note in lane["summary_line"]
    assert "five_hour last seen 15.0% used at 2026-09-27T11:57:00Z (13m ago), current unknown" in lane["summary_line"]

    # Lane filtering: each lane's notes come only from its own pool.
    pool_windows = {
        pool["pool_ref"]: {w["name"]: w["used_percent"] for w in pool["windows"]} for pool in view["pools"]
    }
    for row in summary["lanes"]:
        own = pool_windows.get(row["pool_ref"], {})
        for item in row["stale_evidence"]:
            assert own[item["window"]] == item["last_used_percent"], row["lane"]

    table = pacing.format_fill_reset_table(summary)
    lines = table.splitlines()
    row = next(line for line in lines if line.startswith("fable-5 |"))
    cells = dict(zip(lines[1].split(" | "), row.split(" | "), strict=True))
    assert (cells["STATUS"], cells["USED"], cells["LEFT"]) == ("stale", "?", "?")
    assert note in cells["NOTE"]

    # JSON carries the same evidence and still no session reference.
    encoded = json.dumps(summary)
    assert "SECRET_" not in encoded
    assert json.loads(encoded)["lanes"] == summary["lanes"]

    saved = tmp_path / "lane_view.json"
    saved.write_text(json.dumps(view), encoding="utf-8")
    assert main(["--lane-view", str(saved), "--now", _iso(at), "--format", "table"]) == 0
    assert note in capsys.readouterr().out


def test_stale_note_marks_snapshot_bound_time_and_a_passed_reset():
    view = _seven_lane_view(NOW)
    # No window stamps: the snapshot only bounds the observation time.
    summary = pacing.summarize_lane_view_fill_reset(view, now=NOW + timedelta(minutes=6))
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")
    assert {item["observed_at_basis"] for item in lane["stale_evidence"]} == {"snapshot"}
    assert ("seven_day last seen 76.0% used by 2026-09-27T12:00:00Z (6m ago), provider sample time unknown, "
            "current unknown") in lane["summary_line"]

    # A window whose reset has passed is stale history; a fresh window stays current.
    _claude_windows(view)["five_hour"]["resets_at_utc"] = _iso(NOW - timedelta(minutes=1))
    summary = pacing.summarize_lane_view_fill_reset(view, now=NOW)
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")
    assert lane["used_percent"] == 76.0 and lane["limiting_window"] == "seven_day"
    assert [item["window"] for item in lane["stale_evidence"]] == ["five_hour"]
    assert lane["stale_evidence"][0]["reset_passed"] is True
    assert lane["stale_evidence"][0]["age_seconds"] == 0.0
    assert ("five_hour last seen 15.0% used by 2026-09-27T12:00:00Z (<1m ago), provider sample time unknown, "
            "window reset since, current unknown") in lane["summary_line"]


def test_stale_note_needs_a_stale_percentage_and_a_mapped_lane():
    view = _seven_lane_view(NOW)
    claude = _claude_windows(view)
    # A future stamp makes the time unknown, not stale: no note, no percentage.
    claude["five_hour"]["received_at"] = _iso(NOW + timedelta(minutes=1))
    claude["seven_day"]["used_percent"] = None
    claude["seven_day"]["remaining_percent"] = None
    summary = pacing.summarize_lane_view_fill_reset(view, now=NOW + timedelta(minutes=10))
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")
    assert {w["name"]: w["freshness"] for w in lane["windows"]} == {"five_hour": "unknown", "seven_day": "stale"}
    assert lane["stale_evidence"] == []
    assert "last seen" not in lane["summary_line"]
    assert lane["used_percent"] is None

    # Conflicting or unmapped lanes never show another pool's history.
    stale_view = {
        "schema": "wd.capacity-lane-view.v1",
        "observed_at": _iso(NOW),
        "execution_allowed": False,
        "lanes": [
            {"lane": "lane-conflict", "provider": "codex", "session_ref": None,
             "pool_ref": "pool-bad", "mapping_source": "conflict",
             "declared_profile": _profile(), "requested": _profile(),
             "read_back": _profile(), "effective": _profile(),
             "controllable_boundary": "unknown", "auth_state": "unknown", "activity_state": "unknown"},
            {"lane": "lane-unmapped", "provider": "codex", "session_ref": None,
             "pool_ref": None, "mapping_source": "unknown",
             "declared_profile": _profile(), "requested": _profile(),
             "read_back": _profile(), "effective": _profile(),
             "controllable_boundary": "unknown", "auth_state": "unknown", "activity_state": "unknown"},
        ],
        "pools": [
            {"pool_ref": "pool-bad", "provider": "codex", "lanes": ["lane-conflict"],
             "external_use": True, "mapping_source": "conflict", "reason": "conflicting_pool_binding",
             "windows": [
                 {"limit_id": "codex", "name": "primary", "duration_minutes": 10080,
                  "used_percent": 10.0, "remaining_percent": 90.0,
                  "resets_at_utc": _iso(NOW + timedelta(days=2)),
                  "freshness": "fresh", "state": "ok", "reason": None},
             ]},
        ],
    }
    summary = pacing.summarize_lane_view_fill_reset(stale_view, now=NOW + timedelta(minutes=10))
    for row in summary["lanes"]:
        assert row["stale_evidence"] == [] and "last seen" not in row["summary_line"]
    assert "last seen" not in pacing.format_fill_reset_table(summary)


def _received_only_claude_view(received, *, week_reset):
    # Installed lane-view shape for a Claude reading of unverified age: receipt time only,
    # no provider sample time, freshness unknown (wd_capacity_lane_view.native_windows).
    view = _seven_lane_view(NOW)
    for name, window in _claude_windows(view).items():
        window.update(freshness="unknown", state="unknown", reason="quota_age_unverified_or_stale",
                      received_at=_iso(received), provider_observed_at=None, source="claude:statusline")
    week = _claude_windows(view)["seven_day"]
    week.update(used_percent=78.0, remaining_percent=22.0, resets_at_utc=_iso(week_reset))
    return view


def test_unknown_freshness_window_shows_last_received_value_and_keeps_quota_unknown():
    received = NOW - timedelta(hours=2, minutes=5)
    view = _received_only_claude_view(received, week_reset=NOW + timedelta(days=3))
    summary = pacing.summarize_lane_view_fill_reset(view, now=NOW)
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")

    # Current quota, pacing and allocation inputs stay unknown.
    assert lane["fill_status"] == "unknown"
    assert lane["used_percent"] is None and lane["remaining_percent"] is None
    assert lane["limiting_window"] is None and lane["fill_pace_status"] == "unknown"
    week = next(item for item in lane["stale_evidence"] if item["window"] == "seven_day")
    assert week == {
        "window": "seven_day", "freshness": "unknown", "last_used_percent": 78.0, "last_remaining_percent": 22.0,
        "observed_at": _iso(received), "observed_at_basis": "window",
        "received_at": _iso(received), "provider_observed_at": None, "age_seconds": 7500.0,
        "reset_passed": False, "current_quota": "unknown",
    }
    line = ("seven_day last received 78.0% used at 2026-09-27T09:55:00Z (2h 5m ago), "
            "provider sample time unknown, current unknown")
    assert line in lane["summary_line"]
    # The unmeasured label stays, now next to the evidence.
    assert "seven_day unknown" in lane["summary_line"]

    table = pacing.format_fill_reset_table(summary)
    lines = table.splitlines()
    row = next(text for text in lines if text.startswith("fable-5 |"))
    cells = dict(zip(lines[1].split(" | "), row.split(" | "), strict=True))
    assert (cells["STATUS"], cells["USED"], cells["LEFT"], cells["PACE"]) == ("unknown", "?", "?", "unknown")
    assert line in cells["NOTE"]
    # Every lane of the shared Claude pool shows the same evidence; other pools show none of it.
    for other in summary["lanes"]:
        has = any(item["last_used_percent"] == 78.0 for item in other["stale_evidence"])
        assert has is (other["pool_ref"] == "pool-claude"), other["lane"]


def test_unknown_freshness_old_and_expired_readings_are_labeled():
    received = NOW - timedelta(days=4, hours=1)
    view = _received_only_claude_view(received, week_reset=NOW - timedelta(hours=5))
    summary = pacing.summarize_lane_view_fill_reset(view, now=NOW)
    lane = next(row for row in summary["lanes"] if row["lane"] == "fable-5")
    assert lane["fill_status"] == "unknown" and lane["used_percent"] is None
    week = next(item for item in lane["stale_evidence"] if item["window"] == "seven_day")
    assert week["reset_passed"] is True and week["freshness"] == "unknown"
    assert ("seven_day last received 78.0% used at 2026-09-23T11:00:00Z (4d 1h ago), provider sample time unknown, "
            "window reset since, current unknown") in lane["summary_line"]

    # With a provider sample time the note says when the provider sampled it.
    for window in _claude_windows(view).values():
        window["provider_observed_at"] = _iso(received - timedelta(minutes=1))
    lane = next(row for row in pacing.summarize_lane_view_fill_reset(view, now=NOW)["lanes"]
                if row["lane"] == "fable-5")
    assert ("seven_day last seen 78.0% used at 2026-09-23T10:59:00Z (4d 1h ago), window reset since, "
            "current unknown") in lane["summary_line"]
    assert "provider sample time unknown" not in lane["summary_line"]


def test_claude_fixed_resets_stay_distinct_across_successive_reads():
    """A supplied weekly instant survives a later read, including a float epoch.

    All-model and Fable windows stay separate. A window with no provider
    timestamp stays unknown; the reader does not invent one from the clock.
    """
    observed = datetime(2026, 12, 9, 7, 30, tzinfo=timezone.utc)
    five_hour_reset = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    weekly_reset = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    weekly_epoch = int(weekly_reset.timestamp())
    stamp = _iso(observed)
    row = {
        "quota_observed_at": stamp,
        "quota_freshness": "fresh",
        "quota_windows": [
            {"limit_id": "claude", "name": "five_hour", "used_percent": 12,
             "window_duration_minutes": 300, "resets_at": int(five_hour_reset.timestamp())},
            {"limit_id": "all-models", "name": "seven_day", "used_percent": 41,
             "window_duration_minutes": 10080, "resets_at": weekly_epoch},
            {"limit_id": "fable", "name": "seven_day", "used_percent": 9,
             "window_duration_minutes": 10080, "resets_at": float(weekly_epoch)},
            {"limit_id": "claude", "name": "seven_day_missing", "used_percent": 3,
             "window_duration_minutes": 10080},
        ],
    }
    projected = {(w["limit_id"], w["name"]): w for w in native_windows(row, "claude:statusline", observed)}
    weekly_text = weekly_reset.isoformat()
    assert projected[("all-models", "seven_day")]["resets_at_utc"] == weekly_text
    assert projected[("fable", "seven_day")]["resets_at_utc"] == weekly_text
    assert projected[("claude", "seven_day_missing")]["resets_at_utc"] is None
    assert projected[("claude", "seven_day_missing")]["freshness"] == "unknown"

    dropped = native_windows({
        "quota_observed_at": stamp,
        "quota_freshness": "fresh",
        "quota_windows": [
            {"limit_id": "claude", "name": "bad_bool", "used_percent": 1,
             "window_duration_minutes": 10080, "resets_at": True},
            {"limit_id": "claude", "name": "bad_nan", "used_percent": 1,
             "window_duration_minutes": 10080, "resets_at": float("nan")},
        ],
    }, "claude:statusline", observed)
    assert [w["resets_at_utc"] for w in dropped] == [None, None]

    view = {
        "schema": "wd.capacity-lane-view.v1",
        "observed_at": stamp,
        "execution_allowed": False,
        "lanes": [{
            "lane": "fable-5", "provider": "claude", "session_ref": None,
            "pool_ref": "pool-claude", "mapping_source": "operator_declared",
        }],
        "pools": [{
            "pool_ref": "pool-claude", "provider": "claude", "lanes": ["fable-5"],
            "external_use": False, "mapping_source": "operator_declared",
            "windows": list(native_windows(row, "claude:statusline", observed)),
        }],
    }
    expected = [
        {"limit_id": "claude", "name": "five_hour", "resets_at_utc": "2026-12-09T12:00:00Z"},
        {"limit_id": "all-models", "name": "seven_day", "resets_at_utc": "2026-12-15T00:00:00Z"},
        {"limit_id": "fable", "name": "seven_day", "resets_at_utc": "2026-12-15T00:00:00Z"},
        {"limit_id": "claude", "name": "seven_day_missing", "resets_at_utc": None},
    ]
    facts = [
        "claude/five_hour resets 2026-12-09T12:00:00Z",
        "all-models/seven_day resets 2026-12-15T00:00:00Z",
        "fable/seven_day resets 2026-12-15T00:00:00Z",
        "claude/seven_day_missing reset unknown",
    ]

    def reader(at):
        summary = pacing.summarize_lane_view_fill_reset(view, now=at)
        lane = summary["lanes"][0]
        table = pacing.format_fill_reset_table(summary)
        lines = table.splitlines()
        row_text = next(line for line in lines if line.startswith("fable-5 |"))
        cells = dict(zip(lines[1].split(" | "), row_text.split(" | "), strict=True))
        return lane, cells

    first_lane, first_cells = reader(observed)
    second_lane, second_cells = reader(observed + timedelta(minutes=10))
    assert first_lane["provider_resets"] == expected
    assert second_lane["provider_resets"] == expected
    assert first_cells["NEXT_RESET_UTC"] == "2026-12-09T12:00:00Z"
    assert second_cells["NEXT_RESET_UTC"] == "2026-12-09T12:00:00Z"
    assert second_cells["STATUS"] == "stale" and second_cells["USED"] == "?"
    for fact in facts:
        assert fact in first_lane["summary_line"]
        assert fact in second_lane["summary_line"]
        assert fact in first_cells["NOTE"]
        assert fact in second_cells["NOTE"]
    assert "2026-12-09T07:40:00Z" not in second_cells["NOTE"]
    assert second_lane["provider_resets"][3]["resets_at_utc"] is None


def _fable_reset_window(name, used, remaining, reset, freshness, received):
    """One sanitized window from the Fable Claude reset fixture chain."""
    return {
        "limit_id": "claude", "name": name, "duration_minutes": None,
        "used_percent": used, "remaining_percent": remaining,
        "resets_at_utc": reset, "freshness": freshness, "state": "unknown",
        "reason": "quota_age_unverified_or_stale", "received_at": received,
        "provider_observed_at": None, "source": "claude:statusline",
    }


def _fable_reset_view(windows, observed_at):
    return {
        "schema": "wd.capacity-lane-view.v1",
        "observed_at": observed_at,
        "execution_allowed": False,
        "lanes": [{
            "lane": "fable-5", "provider": "claude", "session_ref": None,
            "pool_ref": "p", "mapping_source": "operator_declared",
        }],
        "pools": [{
            "pool_ref": "p", "provider": "claude", "lanes": ["fable-5"],
            "external_use": False, "mapping_source": "operator_declared",
            "windows": windows,
        }],
    }


def test_fable_headline_uses_future_provider_instant_without_restoring_fill():
    """Headline follows the Fable chain: future instant, then the other window after expiry."""
    receipt = "2026-12-09T07:00:00+00:00"
    later = "2026-12-09T07:02:00+00:00"
    newest = "2026-12-09T07:30:00+00:00"
    weekly = "2026-12-09T18:00:00+00:00"
    fable = "2026-12-11T06:00:00+00:00"

    def pair(used, freshness, received, weekly_reset=weekly):
        return [
            _fable_reset_window("seven_day", used, 100 - used, weekly_reset, freshness, received),
            _fable_reset_window("seven_day_fable", 100, 0, fable, freshness, received),
        ]

    cases = [
        ("read1_fresh_receipt", "2026-12-09T07:00:30+00:00", pair(79, "unknown", receipt),
         "2026-12-09T18:00:00Z", "seven_day", "10h 59m", "unknown"),
        ("read2_after_second_receipt", "2026-12-09T07:02:30+00:00", pair(79, "unknown", later),
         "2026-12-09T18:00:00Z", "seven_day", "10h 57m", "unknown"),
        ("read3_receipt_older_than_5min", "2026-12-09T07:22:00+00:00", pair(79, "stale", later),
         "2026-12-09T18:00:00Z", "seven_day", "10h 38m", "stale"),
        ("read4_after_newer_sample", "2026-12-09T07:30:30+00:00", pair(80, "unknown", newest),
         "2026-12-09T18:00:00Z", "seven_day", "10h 29m", "unknown"),
    ]
    for name, now, windows, instant, window_name, countdown, status in cases:
        summary = pacing.summarize_lane_view_fill_reset(_fable_reset_view(windows, now), now=now)
        lane = summary["lanes"][0]
        assert lane["soonest_reset_at_utc"] == instant, name
        assert lane["soonest_reset_window"] == window_name, name
        assert lane["soonest_reset_countdown"] == countdown, name
        assert lane["fill_status"] == status, name
        assert lane["used_percent"] is None and lane["remaining_percent"] is None, name
        table = pacing.format_fill_reset_table(summary)
        row = next(line for line in table.splitlines() if line.startswith("fable-5 |"))
        cells = dict(zip(table.splitlines()[1].split(" | "), row.split(" | "), strict=True))
        assert cells["NEXT_RESET_UTC"] == instant, name
        assert cells["USED"] == "?", name
        assert [w["name"] for w in lane["windows"]] == ["seven_day", "seven_day_fable"], name

    expired = pacing.summarize_lane_view_fill_reset(
        _fable_reset_view(pair(80, "stale", newest), "2026-12-09T18:10:00+00:00"),
        now="2026-12-09T18:10:00+00:00",
    )["lanes"][0]
    weekly_window = next(w for w in expired["windows"] if w["name"] == "seven_day")
    assert weekly_window["reset_countdown"] == "reset_due"
    assert weekly_window["used_percent"] == 80.0
    assert expired["used_percent"] is None
    assert expired["fill_status"] == "stale"
    assert expired["soonest_reset_window"] == "seven_day_fable"
    assert expired["soonest_reset_at_utc"] == "2026-12-11T06:00:00Z"
    assert expired["soonest_reset_countdown"] != "reset_due"
    expired_table = pacing.format_fill_reset_table(
        pacing.summarize_lane_view_fill_reset(
            _fable_reset_view(pair(80, "stale", newest), "2026-12-09T18:10:00+00:00"),
            now="2026-12-09T18:10:00+00:00",
        )
    )
    assert "2026-12-11T06:00:00Z" in expired_table
    assert "window reset since" in expired_table

    missing_windows = [
        _fable_reset_window("seven_day", 79, 21, None, "unknown", receipt),
        _fable_reset_window("seven_day_fable", 100, 0, fable, "unknown", receipt),
    ]
    missing = pacing.summarize_lane_view_fill_reset(
        _fable_reset_view(missing_windows, "2026-12-09T07:00:30+00:00"),
        now="2026-12-09T07:00:30+00:00",
    )["lanes"][0]
    assert missing["soonest_reset_at_utc"] == "2026-12-11T06:00:00Z"
    assert missing["soonest_reset_window"] == "seven_day_fable"
    assert next(w for w in missing["windows"] if w["name"] == "seven_day")["resets_at_utc"] is None
    assert "claude/seven_day reset unknown" in missing["summary_line"]
    assert missing["used_percent"] is None

    huge = native_windows({
        "quota_observed_at": "2026-12-09T07:00:00Z",
        "quota_freshness": "fresh",
        "quota_windows": [
            {"limit_id": "all", "name": "seven_day", "used_percent": 79,
             "resets_at": 10**400},
            {"limit_id": "all", "name": "seven_day_negative", "used_percent": 79,
             "resets_at": -(10**400)},
        ],
    }, "claude:statusline", datetime(2026, 12, 9, 7, 0, tzinfo=timezone.utc))
    assert [w["resets_at_utc"] for w in huge] == [None, None]


def test_windows_epoch_boundary_is_portable_and_keeps_a_normal_window(tmp_path, capsys):
    """The year-9999 epoch stays a reset on Windows, and a second window still returns.

    datetime.fromtimestamp raises OSError errno 22 at 253402300799 for both
    the int and the float. Out-of-range values stay unknown and do not hide
    a normal reset. Epoch zero stays inactive in the pacer.
    """
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    boundary = 253402300799
    normal_at = now + timedelta(hours=8)
    normal_epoch = int(normal_at.timestamp())
    normal_text = normal_at.isoformat().replace("+00:00", "Z")
    row = {
        "quota_observed_at": "2026-12-10T10:00:00+00:00",
        "quota_freshness": "provider_timestamp_unknown",
        "quota_windows": [
            {"limit_id": "claude", "name": "weekly", "used_percent": 10,
             "resets_at": float(boundary)},
            {"limit_id": "claude", "name": "weekly_int", "used_percent": 11,
             "resets_at": boundary},
            {"limit_id": "claude", "name": "five_hour", "used_percent": 12,
             "resets_at": normal_epoch},
            {"limit_id": "claude", "name": "huge", "used_percent": 13,
             "resets_at": 10**400},
            {"limit_id": "claude", "name": "negative_huge", "used_percent": 14,
             "resets_at": -(10**400)},
            {"limit_id": "claude", "name": "past_max", "used_percent": 15,
             "resets_at": boundary + 1},
        ],
    }
    by_name = {item["name"]: item for item in native_windows(row, "claude:statusline", now)}
    assert set(by_name) == {
        "weekly", "weekly_int", "five_hour", "huge", "negative_huge", "past_max",
    }
    assert by_name["weekly"]["resets_at_utc"] == "9999-12-31T23:59:59+00:00"
    assert by_name["weekly_int"]["resets_at_utc"] == "9999-12-31T23:59:59+00:00"
    assert by_name["five_hour"]["resets_at_utc"] == normal_at.isoformat()
    for name in ("huge", "negative_huge", "past_max"):
        assert by_name[name]["resets_at_utc"] is None, name
    assert pacing._epoch_to_utc_iso(boundary) == "9999-12-31T23:59:59Z"
    assert pacing._epoch_to_utc_iso(float(boundary)) == "9999-12-31T23:59:59Z"
    assert pacing._epoch_to_utc_iso(normal_epoch) == normal_text
    assert pacing._epoch_to_utc_iso(10**400) is None
    assert pacing._epoch_to_utc_iso(-(10**400)) is None
    assert pacing._epoch_to_utc_iso(0) is None
    assert pacing._epoch_to_utc_iso(boundary + 1) is None

    view = {
        "schema": "wd.capacity-lane-view.v1",
        "observed_at": "2026-12-10T10:00:00+00:00",
        "execution_allowed": False,
        "lanes": [{
            "lane": "fable-5", "provider": "claude", "session_ref": None,
            "pool_ref": "pool-claude", "mapping_source": "operator_declared",
        }],
        "pools": [{
            "pool_ref": "pool-claude", "provider": "claude", "lanes": ["fable-5"],
            "external_use": False, "mapping_source": "operator_declared",
            "windows": list(native_windows(row, "claude:statusline", now)),
        }],
    }
    path = tmp_path / "lane_view.json"
    path.write_text(json.dumps(view), encoding="utf-8")
    assert main(["--lane-view", str(path), "--now", "2026-12-10T10:00:00+00:00", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    lane = next(item for item in payload["lanes"] if item["lane"] == "fable-5")
    assert lane["soonest_reset_at_utc"] == normal_text
    resets = {item["name"]: item["resets_at_utc"] for item in lane["windows"]}
    assert resets["five_hour"] == normal_text
    assert resets["weekly"] == "9999-12-31T23:59:59Z"
    assert resets["weekly_int"] == "9999-12-31T23:59:59Z"
    assert resets["huge"] is None
    assert main(["--lane-view", str(path), "--now", "2026-12-10T10:00:00+00:00", "--format", "table"]) == 0
    table = capsys.readouterr().out
    row_text = next(line for line in table.splitlines() if line.startswith("fable-5 |"))
    assert normal_text in row_text
    assert "9999-12-31T23:59:59Z" in row_text
    assert "claude/huge reset unknown" in row_text
    assert "claude/past_max reset unknown" in row_text

    pool = ROOT / "ops" / "windows" / "reboot" / "wd-capacity-pools.json"
    digest = hashlib.sha256(pool.read_bytes()).hexdigest()
    observed = "2026-12-10T10:00:00Z"
    status = {
        "status": {
            "schema": "wd.capacity-status.v1",
            "observed_at": observed,
            "execution_allowed": False,
            "observations": [],
        },
        "summaries": [{
            "agent": "codex-lead-1",
            "provider": "codex",
            "native_thread_id": "codex-lead-1-session",
            "identity_state": "observed_process_ancestry",
            "quota_observed_at": observed,
            "quota_freshness": "fresh",
            "profile_observed_at": observed,
            "observed_model": "observed-model",
            "observed_effort": "high",
            "quota_windows": row["quota_windows"],
        }],
    }
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("AGENT_BRIDGE_") and not key.startswith("WD_")
    }
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "wd_capacity_lane_view.py"), digest],
        input=json.dumps(status).encode("utf-8"),
        capture_output=True,
        env=env,
        cwd=ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    projected = json.loads(proc.stdout)
    windows = next(item["windows"] for item in projected["pools"] if item["provider"] == "codex")
    cli_resets = {item["name"]: item["resets_at_utc"] for item in windows}
    assert cli_resets["weekly"] == "9999-12-31T23:59:59+00:00"
    assert cli_resets["weekly_int"] == "9999-12-31T23:59:59+00:00"
    assert cli_resets["five_hour"] == normal_at.isoformat()
    assert cli_resets["huge"] is None
    assert cli_resets["negative_huge"] is None
    assert cli_resets["past_max"] is None


def test_headline_uses_exact_reset_instants_and_keeps_display_rounding():
    """A sub-tenth future reset stays the headline, and an earlier millisecond wins a rounded tie."""
    observed = "2026-12-10T10:00:00Z"
    now = "2026-12-10T10:00:00Z"
    near = pacing.summarize_lane_view_fill_reset(
        _fable_reset_view([
            _fable_reset_window("weekly", 80, 20, "2026-12-10T10:00:00.010Z", "unknown", observed),
        ], observed),
        now=now,
    )["lanes"][0]
    assert near["fill_status"] == "unknown" and near["used_percent"] is None
    assert near["soonest_reset_window"] == "weekly"
    assert near["soonest_reset_at_utc"] == "2026-12-10T10:00:00.010000Z"
    assert near["soonest_reset_countdown"] == "<1m"
    near_window = near["windows"][0]
    assert near_window["seconds_to_reset"] == 0.0
    assert near_window["reset_countdown"] == "<1m"
    assert near_window["used_percent"] == 80.0

    elapsed = pacing.summarize_lane_view_fill_reset(
        _fable_reset_view([
            _fable_reset_window("weekly", 80, 20, "2026-12-10T09:59:59.990Z", "unknown", observed),
        ], observed),
        now=now,
    )["lanes"][0]
    assert elapsed["soonest_reset_at_utc"] is None
    assert elapsed["windows"][0]["reset_countdown"] == "reset_due"
    assert elapsed["windows"][0]["used_percent"] == 80.0

    pair = pacing.summarize_lane_view_fill_reset(
        _fable_reset_view([
            _fable_reset_window("z_first", 80, 20, "2026-12-10T18:00:00.010Z", "unknown", observed),
            _fable_reset_window("a_second", 10, 90, "2026-12-10T18:00:00.020Z", "unknown", observed),
        ], observed),
        now=now,
    )["lanes"][0]
    assert pair["fill_status"] == "unknown" and pair["used_percent"] is None
    assert pair["soonest_reset_window"] == "z_first"
    assert pair["soonest_reset_at_utc"] == "2026-12-10T18:00:00.010000Z"
    rounded = {item["name"]: item["seconds_to_reset"] for item in pair["windows"]}
    assert rounded["z_first"] == rounded["a_second"] == 28800.0

    same = "2026-12-10T18:00:00.010Z"
    tied = pacing.summarize_lane_view_fill_reset(
        _fable_reset_view([
            _fable_reset_window("z_name", 80, 20, same, "unknown", observed),
            _fable_reset_window("a_name", 10, 90, same, "unknown", observed),
        ], observed),
        now=now,
    )["lanes"][0]
    assert tied["soonest_reset_window"] == "a_name"
    assert tied["soonest_reset_at_utc"] == "2026-12-10T18:00:00.010000Z"
