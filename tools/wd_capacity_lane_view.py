# SPDX-License-Identifier: BUSL-1.1
"""Project installed, read-only capacity observations into the shared lane view."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .wd_capacity_pool_map import load_pool_map
else:
    from wd_capacity_pool_map import load_pool_map


def instant(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def freshness(value, now):
    stamp = instant(value)
    if not stamp or stamp > now:
        return "unknown"
    return "fresh" if (now - stamp).total_seconds() <= 300 else "stale"


def profile(model=None, effort=None, source=None, observed_at=None, age="unknown", reason=None):
    return dict(model=model, effort=effort, source=source, observed_at=observed_at,
                freshness=age, reason=reason)


def lifecycle_states(row, now):
    """Report what was observed in this session at the latest fresh lifecycle event."""
    if row.get("freshness") != "fresh" or freshness(row.get("observed_at"), now) != "fresh":
        return "unknown", "unknown"
    activity = row.get("activity_state")
    auth = row.get("auth_state")
    if row["provider"] == "codex":
        activity = {"turn_started": "active", "turn_completed": "idle",
                    "turn_aborted": "idle"}.get(activity, activity)
    elif row["provider"] == "claude":
        # The hook carries auth and availability forward through subsequent prompts
        # and failures. Only the event which observed authentication can attest it.
        if (activity == "idle_observed" and auth == "authenticated_at_successful_turn"
                and row.get("availability_state") == "successful_turn_observed"
                and instant(row.get("last_successful_turn_at")) == instant(row["observed_at"])):
            auth = "authenticated"
        elif activity == "blocked" and auth == "auth_required" and row.get("availability_state") == "auth_required":
            auth = "unauthenticated"
        if activity == "idle_observed":
            activity = "idle"
    return (activity if activity in ("active", "idle") else "unknown",
            auth if auth in ("authenticated", "unauthenticated") else "unknown")


def native_windows(row, source, now):
    stamp = row.get("quota_observed_at")
    age = freshness(stamp, now)
    if row.get("quota_freshness") != "fresh" and age != "stale":
        age = "unknown"
    result = []
    for window in row.get("quota_windows") or []:
        limit, name = window.get("limit_id"), window.get("name")
        if not all(isinstance(s, str) and s for s in (limit, name)):
            continue
        used = window.get("used_percent")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            used = None
        duration = window.get("window_duration_minutes")
        reset = window.get("resets_at")
        end = None
        if type(reset) is int and 0 <= reset <= 253402300799:
            end = datetime.fromtimestamp(reset, timezone.utc)
        quality = "stale" if end and end <= now else age
        if quality == "fresh" and (end is None or used is None):
            quality = "unknown"
        result.append(dict(limit_id=limit, name=name, used_percent=used,
                           remaining_percent=None if used is None else 100 - used,
                           duration_minutes=duration if type(duration) is int and duration > 0 else None,
                           resets_at_utc=end.isoformat() if end else None, source=source,
                           received_at=stamp if instant(stamp) else None,
                           provider_observed_at=None, freshness=quality, state="active" if quality == "fresh" else "unknown",
                           reason=None if quality == "fresh" else "quota_age_unverified_or_stale"))
    return result


def roster_from(fleet, workers):
    roster = {}
    native = {"codex.cmd": "codex", "claude.cmd": "claude", "grok.exe": "grok", "agy": "gemini"}
    entries = [*fleet["lanes"], dict(fleet["tools_supervisor"], cli="codex.cmd")]
    if workers["enabled"]:
        entries.extend(workers["lanes"])
    for entry in entries:
        lane = entry["agent"]
        if lane in roster:
            raise ValueError("duplicate roster lane")
        roster[lane] = (native[entry["cli"]], entry)
    return roster


def window_values(windows):
    """Compare equivalent pool readings independently of order and reporting source."""
    fields = ("limit_id", "name", "used_percent", "resets_at_utc", "duration_minutes", "freshness")
    return sorted(json.dumps([win.get(field) for field in fields]) for win in windows)


def project(data, roster, declarations, agent=None):
    status = data["status"]
    now = instant(status["observed_at"])
    if now is None or status["schema"] != "wd.capacity-status.v1" or status["execution_allowed"] is not False:
        raise ValueError("invalid observer snapshot")
    if agent and agent not in roster:
        raise ValueError("unknown roster lane")
    pools = {p["pool_ref"]: dict(p, mapping_source="operator_declared", windows=[], reason="no_observation")
             for p in declarations["pools"]}
    membership = {lane: pool["pool_ref"] for pool in pools.values() for lane in pool["lanes"]}
    summaries = {row["agent"]: row for row in data["summaries"] if row.get("identity_state") == "observed_process_ancestry"}
    candidates = {ref: [] for ref in pools}
    bound_accounts = {}
    verified = []
    for item in status.get("observations") or []:
        expiry = instant((item.get("pool_binding") or {}).get("expires_at_utc"))
        observed = instant(item.get("observed_at"))
        if (item.get("pool_identity_state") != "verified_binding" or not expiry or expiry <= now
                or not observed or observed > now or not item.get("account_pool")):
            continue
        verified.append(item)
        if item.get("native_thread_id"):
            key = (item["provider"], item["native_thread_id"])
            bound_accounts.setdefault(key, set()).add(item["account_pool"])
    conflicts = set()
    unknown = profile(reason="no_observation")
    lanes = []
    for lane, (provider, config) in roster.items():
        ref = membership.get(lane)
        row = summaries.get(lane, {})
        if row.get("provider") != provider:
            row = {}
        model, effort = (row.get(key) if isinstance(row.get(key), str) and row[key].strip() else None
                         for key in ("observed_model", "observed_effort"))
        stamp = row.get("quota_observed_at")
        profile_stamp = row.get("profile_observed_at")
        session_age = freshness(profile_stamp, now)
        source = "native_session:" + provider
        seen = profile(model, effort, source, profile_stamp, session_age) if session_age != "unknown" and (model or effort) else unknown
        declared = profile(config.get("model"), config.get("effort", config.get("reasoning_effort")),
                           "launcher_configuration", reason="startup_policy")
        activity, auth = lifecycle_states(row, now)
        accounts = bound_accounts.get((provider, row.get("native_thread_id")))
        conflict = bool(ref and accounts and accounts != {ref})
        if conflict:
            conflicts.add(ref)
        lanes.append(dict(lane=lane, provider=provider, session_ref=row.get("native_thread_id"),
                          pool_ref=ref, mapping_source="conflict" if conflict else "operator_declared" if ref else "unknown",
                          declared_profile=declared, requested=unknown, read_back=seen,
                          effective=profile(reason="stale_read_back") if seen["freshness"] == "stale" else seen,
                          controllable_boundary="unknown",
                          auth_state=auth, activity_state=activity))
        windows = native_windows(row, source, now)
        if ref and windows and instant(stamp) and instant(stamp) <= now:
            candidates[ref].append((instant(stamp), windows))

    # A provider observation alone does not identify a pool, even when only one
    # pool is declared for that provider. An unexpired collector binding can.
    for row in verified:
        ref = row.get("account_pool")
        if ref not in pools or pools[ref]["provider"] != row.get("provider"):
            continue
        evidence = dict(row, quota_observed_at=row["observed_at"], quota_freshness=row.get("freshness"))
        windows = native_windows(evidence, row["source_ref"], now)
        if windows:
            candidates[ref].append((instant(row["observed_at"]), windows))

    for row in status.get("worker_observations") or []:
        lane = row.get("lane")
        ref = membership.get(lane)
        if (not ref or row.get("provider") not in ("grok", "gemini")
                or lane != row["provider"] + "-build-1" or pools[ref]["provider"] != row["provider"]):
            continue
        stamp = instant(row.get("observed_at"))
        if stamp and stamp <= now and row.get("windows"):
            candidates[ref].append((stamp, row["windows"]))
        if row.get("reason"):
            pools[ref]["reason"] = row["reason"]

    codex_collection = (status.get("collection") or {}).get("codex") or {}
    for ref, choices in candidates.items():
        if ref in conflicts:
            pools[ref].update(mapping_source="conflict", reason="conflicting_pool_binding")
        elif choices:
            newest = max(time for time, _ in choices)
            latest = [windows for time, windows in choices if time == newest]
            if any(window_values(windows) != window_values(latest[0]) for windows in latest[1:]):
                pools[ref].update(reason="conflicting_observations")
            else:
                pools[ref]["windows"] = latest[0]
                if pools[ref]["reason"] == "no_observation":
                    pools[ref]["reason"] = None
        elif pools[ref]["provider"] == "codex" and codex_collection.get("failure_reason") == "executable_pin_unavailable":
            pools[ref]["reason"] = "executable_pin_unavailable"
    if agent:
        lanes = [row for row in lanes if row["lane"] == agent]
        pools = {ref: pool for ref, pool in pools.items() if agent in pool["lanes"]}
    return dict(schema="wd.capacity-lane-view.v1", observed_at=now.isoformat(),
                execution_allowed=False, lanes=lanes, pools=list(pools.values()))


def main():
    folder = Path(__file__).resolve().parents[1] / "ops/windows/reboot"
    fleet, workers = (json.loads((folder / name).read_bytes()) for name in ("wd-fleet.json", "wd-worker-lanes.json"))
    roster = roster_from(fleet, workers)
    mapping = load_pool_map(folder / "wd-capacity-pools.json", expected_sha256=sys.argv[1],
                            roster={lane: entry[0] for lane, entry in roster.items()})
    data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
    print(json.dumps(project(data, roster, mapping, sys.argv[2] if len(sys.argv) > 2 else None),
                     allow_nan=False, ensure_ascii=True))


if __name__ == "__main__":
    main()
