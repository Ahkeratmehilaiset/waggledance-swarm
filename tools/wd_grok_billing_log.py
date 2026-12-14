# SPDX-License-Identifier: BUSL-1.1
"""Read the quota snapshot Grok's shell logs after fetching its billing configuration.

The caller supplies a uniquely bound live worker PID and its native creation time.
Grok's shell, pager and desktop share unified.jsonl. Only the exact shell billing
event from that process lifetime can supply historical or current pool evidence.
"""
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import stat
from uuid import UUID

SOURCE = "grok:billing_log"
MESSAGE = "billing: fetched credits config"
MARKER = MESSAGE.encode("ascii")
TAIL_BYTES = 8 * 1024 * 1024
ROW_BYTES = 64 * 1024
PERIODS = {"USAGE_PERIOD_TYPE_WEEKLY": "seven_day", "USAGE_PERIOD_TYPE_MONTHLY": "monthly"}


def _instant(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous record")
        result[key] = value
    return result


def _plain_file(path):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("absolute log path required")
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("linked log path")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("ordinary log file required")
    return info


def _tail(path):
    original = _plain_file(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(original, opened):
            raise ValueError("log replaced")
        start = max(0, opened.st_size - TAIL_BYTES)
        # Inspect the preceding byte to tell a whole first row from a partial row.
        stream.seek(max(0, start - 1))
        partial = start > 0 and stream.read(1) != b"\n"
        data = stream.read(opened.st_size - start)
        if (len(data) != opened.st_size - start or os.fstat(stream.fileno()).st_size < opened.st_size
                or not os.path.samestat(opened, _plain_file(path))):
            raise ValueError("log changed during read")
    return data.partition(b"\n")[2] if partial else data


def _period(event, stamp):
    ctx = event.get("ctx")
    config = ctx.get("config") if isinstance(ctx, dict) else None
    if not isinstance(config, dict):
        return None
    period = config.get("currentPeriod")
    used = config.get("creditUsagePercent")
    if not isinstance(period, dict) or type(used) not in (int, float) or not 0 <= used <= 100:
        return None
    name = PERIODS.get(period.get("type")) if isinstance(period.get("type"), str) else None
    start, end = _instant(period.get("start")), _instant(period.get("end"))
    if not name or not start or not end or not start <= stamp < end:
        return None
    return name, start, end, used


def _session_at_start(data, pid, born, now, worktree):
    """Correlate two independent shell setup records for the worker's initial session."""
    if not worktree or not Path(worktree).is_absolute():
        return None
    ids, setup, startup = set(), set(), set()
    for raw in io.BytesIO(data):
        if b"startup timing" not in raw and b"session.setup.phase" not in raw:
            continue
        if len(raw) > ROW_BYTES or not raw.endswith(b"\n"):
            return None
        row = json.loads(raw, object_pairs_hook=_unique_keys)
        if (not isinstance(row, dict) or type(row.get("pid")) is not int or row["pid"] != pid
                or row.get("src") != "shell" or row.get("lvl") != "info"):
            continue
        ctx = row.get("ctx")
        if not isinstance(ctx, dict):
            continue
        timing = row.get("msg") == "startup timing" and ctx.get("name") == "session.new_session"
        phase = row.get("msg") == "session.setup.phase" and ctx.get("method") in (
            "session/new", "session/load", "session/resume", "session/fork")
        if not timing and not phase:
            continue
        stamp = _instant(row.get("ts"))
        if stamp is None or stamp > now:
            return None
        if stamp < born:
            continue
        identity = ctx.get("session_id" if timing else "sessionId")
        if (not isinstance(identity, str) or str(UUID(identity)) != identity or UUID(identity).int == 0
                or (phase and row.get("sid") != identity)):
            return None
        ids.add(identity)
        # Later starts can contradict an earlier binding, never establish it.
        if (stamp - born).total_seconds() > 60:
            continue
        if timing:
            if not isinstance(ctx.get("cwd"), str) or Path(ctx["cwd"]) != Path(worktree):
                return None
            startup.add(identity)
        elif ctx["method"] == "session/new" and ctx.get("phase") == "response_ready":
            setup.add(identity)
    if len(ids) == 1 and ids == setup == startup:
        return ids.pop()
    return None


def read_worker_evidence(path: Path, pid: int, started_at: str, now: datetime, *, worktree=None):
    """Return sanitized billing and an optional uniquely evidenced native session UUID."""
    observation = dict(provider="grok", lane="grok-build-1", source=SOURCE, execution_allowed=False,
                       observed_at=None, received_at=None, windows=[], reason="billing_observation_missing")
    born = _instant(started_at)
    if (type(pid) is not int or pid <= 0 or born is None or not isinstance(now, datetime)
            or now.utcoffset() is None or born > now):
        return dict(observation, reason="billing_process_binding_unknown"), None
    try:
        data = _tail(path)
    except (OSError, ValueError):
        return dict(observation, reason="billing_log_unavailable"), None
    try:
        session_id = _session_at_start(data, pid, born, now, worktree)
    except (OSError, ValueError, RecursionError):
        session_id = None
    return _billing_from_tail(data, pid, born, now, observation), session_id


def read_billing_observation(path: Path, pid: int, started_at: str, now: datetime) -> dict:
    observation, _ = read_worker_evidence(path, pid, started_at, now)
    return observation


def _billing_from_tail(data, pid, born, now, observation):
    latest = candidate = None
    try:
        for raw in io.BytesIO(data):
            if MARKER not in raw:
                continue
            if len(raw) > ROW_BYTES or not raw.endswith(b"\n"):
                raise ValueError("incomplete billing record")
            event = json.loads(raw, object_pairs_hook=_unique_keys)
            if (not isinstance(event, dict) or event.get("msg") != MESSAGE or event.get("src") != "shell"
                    or event.get("lvl") != "info" or type(event.get("pid")) is not int or event["pid"] != pid):
                continue
            stamp = _instant(event.get("ts"))
            if stamp is None or stamp > now:
                raise ValueError("invalid event time")
            if stamp < born or (latest is not None and stamp < latest):
                continue
            value = _period(event, stamp)
            if stamp == latest and value != candidate:
                candidate = None
            else:
                latest, candidate = stamp, value
    except (OSError, ValueError, RecursionError):
        return dict(observation, reason="billing_log_unavailable")
    if latest is None:
        return observation
    observation.update(observed_at=latest.isoformat(), received_at=latest.isoformat())
    if not candidate:
        return dict(observation, reason="billing_period_unknown_or_conflicting")
    name, start, end, used = candidate
    if end <= now:
        return dict(observation, reason="billing_period_expired")
    fresh = (now - latest).total_seconds() <= 300
    reason = None if fresh else "billing_observation_stale"
    minutes, remainder = divmod((end - start).total_seconds(), 60)
    observation.update(reason=reason, windows=[dict(
        limit_id="grok", name=name, duration_minutes=int(minutes) if minutes and not remainder else None,
        used_percent=used, remaining_percent=100 - used, resets_at_utc=end.isoformat(),
        provider_observed_at=None, received_at=latest.isoformat(), source=SOURCE,
        freshness="fresh" if fresh else "stale", state="active" if fresh else "unknown", reason=reason)])
    return observation
