import json
from datetime import datetime
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tools import bridge_capacity_collector as collector
from tools.wd_capacity_lane_view import project, read_worker_profiles, roster_from


ROOT = Path(__file__).resolve().parents[2] / "ops/windows/reboot"
NOW = "2026-12-07T21:59:00Z"
PAST = "2026-12-07T21:49:00Z"
FUTURE = "2026-12-08T01:00:00Z"


def load(name):
    return json.loads((ROOT / name).read_bytes())


ROSTER = roster_from(load("wd-fleet.json"), load("wd-worker-lanes.json"))
POOLS = load("wd-capacity-pools.json")
VALIDATOR = Draft202012Validator(load("wd-capacity-lane-view.schema.json"), format_checker=Draft202012Validator.FORMAT_CHECKER)


def view(*summaries, observations=(), workers=(), lane=None):
    status = dict(schema="wd.capacity-status.v1", observed_at=NOW, execution_allowed=False,
                  observations=list(observations), worker_observations=list(workers))
    result = project(dict(status=status, summaries=summaries), ROSTER, POOLS, lane)
    VALIDATOR.validate(result)
    return result


def summary(lane="codex-lead-1", used=25, stamp=NOW):
    return dict(agent=lane, provider="codex", native_thread_id=lane + "-session",
                identity_state="observed_process_ancestry", quota_observed_at=stamp, quota_freshness="fresh",
                profile_observed_at=stamp, observed_model="observed-model", observed_effort="high",
                quota_windows=[dict(limit_id="codex", name="primary", used_percent=used,
                                    resets_at=1796691600, window_duration_minutes=300)])


def test_roster_and_all_scoped_views_match_shared_view():
    rows = (summary(used=0), summary("codex-tools-1", used=90, stamp=PAST))
    whole = view(*rows)
    assert len(whole["lanes"]) == 7 and len(whole["pools"]) == 4
    for row in whole["lanes"]:
        scoped = view(*rows, lane=row["lane"])
        assert scoped["lanes"] == [row]
        assert scoped["pools"] == [p for p in whole["pools"] if row["lane"] in p["lanes"]]
    win, = view(*rows, lane="codex-tools-1")["pools"][0]["windows"]
    assert win["used_percent"] == 0 and win["remaining_percent"] == 100
    assert win["freshness"] == "fresh" and win["resets_at_utc"]
    assert whole["lanes"][0]["effective"]["model"] == "observed-model"


def test_missing_or_unbound_and_old_or_future_profiles():
    row = summary()
    for stamp in (PAST, FUTURE, None):
        result = view(dict(row, profile_observed_at=stamp), lane=row["agent"])
        assert result["lanes"][0]["effective"]["model"] is None
    result = view(dict(row, identity_state="unknown"), lane=row["agent"])
    assert result["lanes"][0]["effective"]["effort"] is None
    assert result["pools"][0]["windows"] == []


def test_process_query_denial_explains_only_the_matching_unbound_lane():
    tools_lane = "codex-tools-1"
    denied = dict(summary(tools_lane, used=90), identity_state="unknown",
                  reason="process_query_access_denied")
    lead = summary(used=25)
    result = view(lead, denied)
    lanes = {row["lane"]: row for row in result["lanes"]}
    tools = lanes[tools_lane]
    assert tools["session_ref"] is None
    for profile in (tools["read_back"], tools["effective"]):
        assert profile["reason"] == "process_query_access_denied"
        assert profile["model"] is None and profile["effort"] is None
        assert profile["freshness"] == "unknown"
    assert lanes["codex-lead-1"]["effective"]["model"] == lead["observed_model"]
    window, = view(lead, denied, lane=tools_lane)["pools"][0]["windows"]
    assert window["used_percent"] == 25

    for unrelated in (dict(denied, reason="untrusted value"), dict(denied, provider="claude")):
        row, = view(lead, unrelated, lane=tools_lane)["lanes"]
        assert row["effective"]["reason"] == "no_observation"


def test_old_profile_explains_unknown_effective_despite_fresh_shared_quota():
    # An idle lane retains its own dated profile while its pool can have newer observations.
    tools = summary("codex-tools-1", stamp=NOW)
    row, = view(dict(tools, profile_observed_at=PAST), lane="codex-tools-1")["lanes"]
    assert row["read_back"]["observed_at"] == PAST and row["read_back"]["freshness"] == "stale"
    assert row["read_back"]["model"] == "observed-model" and row["read_back"]["effort"] == "high"
    assert row["effective"]["model"] is None and row["effective"]["effort"] is None
    assert row["effective"]["freshness"] == "unknown"
    assert row["effective"]["reason"] == "stale_read_back"


def test_grok_launch_uuid_without_usage_explains_unknown_profile(tmp_path, monkeypatch):
    lane = "grok-build-1"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    summary_row = dict(agent=lane, provider="grok", identity_state="observed_process_ancestry",
                       native_pid=42, native_process_start_utc=PAST,
                       native_thread_id="11111111-2222-3333-4444-555555555555")
    data = {"status": {"observed_at": NOW}, "summaries": [summary_row]}
    read_worker_profiles(data, ROSTER, lane)

    result = view(summary_row, lane=lane)
    row, = result["lanes"]
    assert row["session_ref"] is None
    for profile in (row["read_back"], row["effective"]):
        assert profile["reason"] == "session_usage_absent"
        assert profile["model"] is None and profile["effort"] is None
        assert profile["source"] is None and profile["observed_at"] is None
        assert profile["freshness"] == "unknown"
    pool, = result["pools"]
    assert pool["windows"] == [] and pool["reason"] == "no_observation"


def test_scheduled_codex_pin_failure_only_explains_pools_without_evidence(tmp_path):
    store = tmp_path / "observer.sqlite"
    collector.save_observation(store, dict(provider="codex", reason="collection_failed",
                                           failure_reason="executable_pin_unavailable", observed_at=NOW))
    status = collector.status(store, now=datetime.fromisoformat(NOW))
    assert status["collection"]["codex"]["failure_reason"] == "executable_pin_unavailable"

    def pools_for(*rows):
        doc = project(dict(status=status, summaries=rows), ROSTER, POOLS)
        VALIDATOR.validate(doc)
        return {pool["provider"]: pool for pool in doc["pools"]}

    missing = pools_for()
    assert missing["codex"]["reason"] == "executable_pin_unavailable" and not missing["codex"]["windows"]
    assert missing["claude"]["reason"] == "no_observation"
    independent = pools_for(summary())["codex"]
    assert independent["reason"] is None and independent["windows"][0]["remaining_percent"] == 75
    conflict = pools_for(summary(), summary("codex-tools-1", used=90))["codex"]
    assert conflict["reason"] == "conflicting_observations" and not conflict["windows"]


def test_newer_future_observation_cannot_hide_actual_observation():
    result = view(summary(), summary("codex-tools-1", 99, FUTURE), lane="codex-lead-1")
    assert result["pools"][0]["windows"][0]["remaining_percent"] == 75


def test_disagreeing_lanes_at_same_time_do_not_add_or_choose_quota():
    result = view(summary(), summary("codex-tools-1", 98), lane="codex-tools-1")
    assert result["pools"][0]["windows"] == []
    assert result["pools"][0]["reason"] == "conflicting_observations"


@pytest.mark.parametrize("valid", [False, True])
def test_only_current_verified_conflicting_binding_overrides_declared_map(valid):
    row = summary()
    other = dict(provider="codex", native_thread_id=row["native_thread_id"], pool_identity_state="verified_binding",
                 account_pool="other-account", observed_at=NOW, pool_binding={"expires_at_utc": FUTURE if valid else PAST})
    result = view(row, observations=[other], lane=row["agent"])
    assert (result["lanes"][0]["mapping_source"] == "conflict") is valid
    assert bool(result["pools"][0]["windows"]) is not valid


def test_worker_failure_is_visible_only_for_its_matching_lane():
    row = dict(lane="grok-build-1", provider="grok", reason="plan_read_failed", windows=[])
    result = view(workers=[row, dict(row, lane="gemini-build-1")])
    pools = {p["provider"]: p for p in result["pools"]}
    assert pools["grok"]["reason"] == "plan_read_failed"
    assert pools["gemini"]["reason"] == "no_observation"
    assert all(lane["effective"]["model"] is None for lane in result["lanes"])


def lifecycle_view(native, lane, freshness="fresh"):
    # Fields passed through by Get-CapacityLaneSummary after it binds a native process.
    fields = ("provider", "native_thread_id", "activity_state", "auth_state", "availability_state",
              "observed_at", "last_successful_turn_at")
    row = {key: native.get(key) for key in fields}
    row.update(agent=lane, identity_state="observed_process_ancestry", freshness=freshness)
    result = view(row, lane=lane)
    assert result["execution_allowed"] is False
    return result["lanes"][0]


@pytest.mark.parametrize(("event", "expected"), [
    ("task_started", "active"), ("task_complete", "idle"), ("turn_aborted", "idle")])
def test_codex_rollout_activity_does_not_establish_authentication(tmp_path, event, expected):
    thread = "11111111-2222-3333-4444-555555555555"
    folder = tmp_path / "sessions/2026/12/07"
    folder.mkdir(parents=True)
    records = [dict(type="session_meta", payload=dict(id=thread, model_provider="openai")),
               dict(type="event_msg", timestamp=NOW, payload=dict(type=event))]
    (folder / f"rollout-{thread}.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    native = collector.read_native_codex(tmp_path, thread, now=datetime.fromisoformat(NOW))
    row = lifecycle_view(native, "codex-lead-1")
    assert (row["activity_state"], row["auth_state"]) == (expected, "unknown")
    assert lifecycle_view(native, "codex-lead-1", "stale_or_future")["activity_state"] == "unknown"


def test_claude_native_hook_evidence_is_scoped_to_the_observed_turn(tmp_path, monkeypatch):
    stamp = PAST
    monkeypatch.setattr(collector, "utcnow", lambda: stamp)
    def hook(event, **fields):
        native = collector.record_claude_hook(tmp_path / "observer.sqlite", dict(
            session_id="claude-session", hook_event_name=event, **fields))
        row = lifecycle_view(native, "fable-5")
        return row["activity_state"], row["auth_state"]

    assert hook("Stop") == ("unknown", "unknown")
    stamp = NOW
    assert hook("UserPromptSubmit") == ("unknown", "unknown")
    assert hook("Stop") == ("idle", "authenticated")
    assert hook("StopFailure", error="rate_limit") == ("unknown", "unknown")
    assert hook("StopFailure", error="authentication_failed") == ("unknown", "unauthenticated")
    assert hook("UserPromptSubmit") == ("unknown", "unknown")
