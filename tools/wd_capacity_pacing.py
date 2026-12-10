#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Read-only capacity pacer (lane profile switching PR-5): pace each quota window to its reset.

A subscription quota that resets before it is used is capacity lost; one that
runs out before it resets stalls the lanes that share it. For every quota
window the pacer answers one question - at the measured burn rate, where will
usage stand when the window resets? - and turns the answers into a per-lane
shadow recommendation within the signed catalog:

* ``raise``: every long window of the lane's pool is forecast well under its
  limit and no short window blocks - a stronger allowed profile would use
  capacity that otherwise expires;
* ``lower``: some window of the pool is forecast to run out before it resets;
* ``same``: on pace;
* ``park`` with a reason: the pacer cannot or may not recommend a change (unknown
  or stale measurement, reviewer floor, lane at its floor, target not approved).

All-provider fill-limit and days-to-reset tracking:
* Reads quota windows for ``codex``, ``claude``, ``gemini``, and ``grok`` from
  both ``observations`` and ``worker_usage`` tables in the read-only observer
  store, and can also project any ``wd.capacity-lane-view.v1`` snapshot via
  ``summarize_lane_view_fill_reset`` (CLI ``--lane-view``).
* Every window reports ``used_percent``, ``remaining_percent``, ``fill_status``,
  ``hours_to_reset``, ``days_to_reset``, ``reset_countdown`` (e.g. ``4d 6h``),
  and linear elapsed-vs-used fill pace without guessing a burn rate from a
  single sample.
* Unobserved pools (e.g. missing Codex pin or failed Grok plan read), inactive
  epoch-0 buckets (Gemini), stale observations, and pool binding conflicts stay
  explicitly labeled and fail closed.

Rules that keep it honest:

* Measured, never assumed: the burn rate comes from the observer's stored
  samples inside the same window instance (same reset time). Too few samples or
  too short a span gives ``rate_unknown`` - never an estimate.
* Short windows (five hours) only block or lower; they never justify a raise.
* One step per pool per evaluation: only the highest-priority eligible lane of a
  pool is recommended to raise, so the next measurement shows its effect.
* Work modes change only the priority order: ``production`` (reviewer > lead >
  producer), ``planning`` (the same order, all lanes eligible to raise) and
  ``conserve`` (producers lower first; nothing raises).
* A pool the observer does not measure (Grok when unobserved) is reported as
  ``capacity_unobserved``; nothing is inferred for it.
* One series per quota subject and pool (F19C-1): a window key names only
  provider/limit/window, so two accounts can report the same key and even the
  same reset. Each sample carries the stored row's own quota ``subject`` (the
  collector's ``auth_context_id`` or ``native_thread_id``) and its
  ``account_pool`` (only when the row was stored as a verified binding, else
  None), and a rate is measured only from samples of the newest sample's exact
  (subject, account_pool) pair. The entry names that pair, so a consumer can
  refuse a series that is not its own. A sample without these fields (an older
  producer, or the switch policy's injected samples) is the unbound pair
  (None, None): it paces exactly as before for ``recommend``, but it is never
  another subject's or pool's evidence, and the routing capacity adapter treats
  an unbound entry as unknown (fail closed).
* Every identity keeps its own series (RCO1 P55-1): the entry under a key is the
  newest identity's series, exactly as above, and its ``identities`` list holds
  one series per (subject, account_pool) pair seen under that key (the unbound
  pair included), each paced from that pair's own newest sample, reset and
  samples only. So an account whose lane did not sample last is still paced on
  its own evidence; nothing is borrowed across pairs.

Nothing here launches, stops, writes or signals anything. Every result carries
``execution_allowed: false``. The planner (D5) and the executor (D4) remain the
only path to a relaunch, and only in a signed, non-shadow mode.

See docs/BRIDGE_CAPACITY_PACING.md.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import sys
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.lane_profile_catalog import LANES, load_catalog  # noqa: E402

SCHEMA = "wd.capacity-pacing.v1"
LANE_VIEW_SCHEMA = "wd.capacity-lane-view.v1"
FILL_RESET_SCHEMA = "wd.capacity-fill-reset.v1"
WORK_MODES = ("production", "planning", "conserve")
ALL_PROVIDERS = ("codex", "claude", "gemini", "grok")
KNOWN_PROVIDERS = frozenset(ALL_PROVIDERS)
# Durations the observer does not supply for Claude/Gemini windows, by window name.
KNOWN_WINDOW_MINUTES = {"five_hour": 300, "seven_day": 10080}
SHORT_WINDOW_MINUTES = 24 * 60          # a window shorter than a day only blocks or lowers
MIN_RATE_SPAN_SECONDS = 1800            # a burn rate needs samples at least 30 min apart
MAX_SAMPLE_AGE_SECONDS = 900            # the newest sample must be this fresh to pace at all
UNDERUSED_FORECAST_PERCENT = 70.0       # forecast at reset at or below this: capacity expires unused
OVERRUN_FORECAST_PERCENT = 95.0         # forecast at reset at or above this: the pool runs out
WARNING_USED_PERCENT = 70.0
CRITICAL_USED_PERCENT = 85.0
FILL_PACE_BAND_PERCENT = 10.0
MAX_HISTORY_ROWS = 20000
MAX_LANE_VIEW_BYTES = 512 * 1024
MAX_LANES = 256
MAX_POOLS = 256
MAX_WINDOWS_PER_POOL = 64
MAX_STR_CHARS = 256
ROLE_PRIORITY = {"reviewer": 0, "lead": 1, "producer": 2}

_EPOCH_ZERO_UTC = datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
_MAX_VALID_EPOCH = 253402300799
_INACTIVE_STATES = frozenset({"inactive", "not_activated"})
_CURRENT_FILL = frozenset({"ok", "warning", "critical", "exhausted"})
_FILL_SEVERITY = {
    "exhausted": 70,
    "critical": 60,
    "warning": 50,
    "ok": 40,
    "stale": 30,
    "inactive": 20,
    "unknown": 10,
}


def _aware_utc(moment: Any) -> datetime:
    """Normalize an exact timezone-aware datetime to UTC without astimezone()."""
    if type(moment) is not datetime:
        raise ValueError("timestamp must be an exact timezone-aware datetime")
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
        raise ValueError("timestamp must carry a real UTC offset")
    return current


def _utc(value: Any) -> datetime | None:
    if type(value) is not str or not value or len(value) > 64 or "\x00" in value:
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


def _format_utc(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _number(value: Any) -> bool:
    if type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    return False


def _epoch_to_utc_iso(epoch: Any) -> str | None:
    if not _number(epoch):
        return None
    if not (0 < epoch <= _MAX_VALID_EPOCH):
        return None
    try:
        moment = _EPOCH_ZERO_UTC + timedelta(seconds=epoch)
    except OverflowError:
        return None
    return _format_utc(moment)


def format_reset_countdown(seconds_to_reset: float | None, *, inactive: bool = False) -> str:
    """Format a remaining reset duration into a compact human countdown."""
    if inactive:
        return "inactive"
    if seconds_to_reset is None or not _number(seconds_to_reset):
        return "unknown"
    if seconds_to_reset <= 0:
        return "reset_due"
    total_minutes = int(seconds_to_reset // 60)
    if total_minutes < 1:
        return "<1m"
    days, rem_minutes = divmod(total_minutes, 1440)
    hours, minutes = divmod(rem_minutes, 60)
    if days >= 1:
        return f"{days}d {hours}h"
    if hours >= 1:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _compute_fill_and_pace(
    *,
    used_percent: float | None,
    duration_minutes: int | None,
    hours_left: float | None,
    fresh: bool,
    stale: bool,
    inactive: bool,
    reset_due: bool,
    warning_used: float = WARNING_USED_PERCENT,
    critical_used: float = CRITICAL_USED_PERCENT,
    pace_band: float = FILL_PACE_BAND_PERCENT,
) -> tuple[str, float | None, float | None, str]:
    """Return (fill_status, window_elapsed_percent, fill_pace_delta_percent, fill_pace_status)."""
    if inactive:
        return "inactive", None, None, "unknown"
    if stale:
        return "stale", None, None, "unknown"
    if not fresh or used_percent is None:
        return "unknown", None, None, "unknown"
    if reset_due:
        return "stale", None, None, "unknown"
    if used_percent >= 100.0:
        fill_status = "exhausted"
    elif used_percent >= critical_used:
        fill_status = "critical"
    elif used_percent >= warning_used:
        fill_status = "warning"
    else:
        fill_status = "ok"

    if duration_minutes is None or hours_left is None:
        return fill_status, None, None, "unknown"
    duration_hours = duration_minutes / 60.0
    if not (0.0 < hours_left <= duration_hours):
        return fill_status, None, None, "unknown"
    elapsed_pct = round(((duration_hours - hours_left) / duration_hours) * 100.0, 2)
    delta_pct = round(used_percent - elapsed_pct, 2)
    if used_percent >= 100.0:
        pace_status = "exhausted"
    elif delta_pct > pace_band:
        pace_status = "over_pace"
    elif delta_pct < -pace_band:
        pace_status = "under_pace"
    else:
        pace_status = "on_pace"
    return fill_status, elapsed_pct, delta_pct, pace_status


def _normalize_worker_window_sample(
    provider: str,
    observed: datetime,
    window: Any,
) -> dict[str, Any] | None:
    """Convert one worker_usage window object (gemini/grok) into a pacer sample."""
    if type(window) is not dict:
        return None
    name = window.get("name")
    if type(name) is not str or not name.strip() or len(name) > MAX_STR_CHARS or "\x00" in name:
        return None
    limit_id = window.get("limit_id")
    if type(limit_id) is not str or not limit_id.strip():
        limit_id = provider
    freshness = window.get("freshness")
    state = window.get("state")
    if freshness == "unknown" or state == "unknown":
        return None

    raw_used = window.get("used_percent")
    raw_rem = window.get("remaining_percent")
    used: float | None = None
    if raw_used is not None:
        if not _number(raw_used) or not (0.0 <= raw_used <= 100.0):
            return None
        used = float(raw_used)
    if raw_rem is not None:
        if not _number(raw_rem) or not (0.0 <= raw_rem <= 100.0):
            return None
        rem = float(raw_rem)
        if used is not None and abs((used + rem) - 100.0) > 1.0:
            return None
        if used is None:
            used = round(100.0 - rem, 4)

    raw_duration = window.get("duration_minutes")
    if raw_duration is None:
        duration = KNOWN_WINDOW_MINUTES.get(name)
    elif type(raw_duration) is int and 1 <= raw_duration <= 525_600:
        duration = raw_duration
    else:
        return None

    raw_reset = window.get("resets_at_utc")
    reset_dt = None if raw_reset is None else _utc(raw_reset)
    if raw_reset is not None and reset_dt is None:
        return None

    is_inactive = state in _INACTIVE_STATES or (reset_dt is not None and reset_dt == _EPOCH_ZERO_UTC)
    if is_inactive:
        return {
            "provider": provider,
            "limit_id": limit_id,
            "window": name,
            "used_percent": 0.0 if used is None else used,
            "resets_at": 0.0,
            "duration_minutes": duration,
            "observed_at": observed,
            "subject": None,
            "account_pool": None,
            "state": "inactive",
        }

    if used is None or reset_dt is None:
        return None
    return {
        "provider": provider,
        "limit_id": limit_id,
        "window": name,
        "used_percent": used,
        "resets_at": float(reset_dt.timestamp()),
        "duration_minutes": duration,
        "observed_at": observed,
        "subject": None,
        "account_pool": None,
    }


def read_samples(store: str | Path, *, limit: int = MAX_HISTORY_ROWS) -> list[dict]:
    """Quota-window samples from the observer store, read-only and without touching a WAL.

    Reads ``codex`` and ``claude`` samples from ``observations``, plus ``gemini``
    and ``grok`` worker snapshots from ``worker_usage`` when present. Each sample
    is ``{provider, limit_id, window, used_percent, resets_at, duration_minutes,
    observed_at, subject, account_pool}`` (plus ``state: "inactive"`` for Gemini
    epoch-0 unactivated buckets). Rows that do not parse are skipped; a store
    that cannot be read safely raises ``ValueError``.
    """
    from tools.bridge_capacity_collector import POOL_SUBJECT_FIELDS, quota_details
    path = Path(store)
    with path.open("rb") as source:
        header = source.read(20)
    if header[:16] != b"SQLite format 3\x00":
        raise ValueError("not an SQLite observer store")
    if 2 in header[18:20]:
        raise ValueError("WAL store is unsupported without a read-only snapshot")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.execute("BEGIN")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables.intersection({"observations", "worker_usage"}):
                raise ValueError("not an observer store")
            rows = (
                db.execute("SELECT data FROM observations ORDER BY sequence DESC LIMIT ?", (limit,)).fetchall()
                if "observations" in tables
                else []
            )
            worker_rows = (
                db.execute("SELECT provider, started, data, reason FROM worker_usage ORDER BY provider").fetchall()
                if "worker_usage" in tables
                else []
            )
    except sqlite3.Error as exc:
        # claude-rco-1 B1: a malformed but real store is unreadable, reported like any other refusal.
        raise ValueError(f"observer store unreadable: {exc.__class__.__name__}") from None
    samples = []
    for (raw,) in rows:
        try:
            row = json.loads(raw)
            if not isinstance(row, dict) or row.get("reason") == "collection_failed":
                continue
            observed = _utc(row.get("observed_at"))
            if observed is None or row.get("provider") not in ("codex", "claude"):
                continue
            _, windows = quota_details(dict(row, freshness="fresh"), observed)
            subject = row.get(POOL_SUBJECT_FIELDS[row["provider"]])
            subject = subject if type(subject) is str and subject else None
            pool = row.get("account_pool")
            pool = (pool if row.get("pool_identity_state") == "verified_binding" and type(pool) is str and pool
                    else None)
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        for window in windows:
            used, reset = window.get("used_percent"), window.get("resets_at")
            if not (_number(used) and _number(reset)) or used < 0:
                continue
            duration = window.get("window_duration_minutes") or KNOWN_WINDOW_MINUTES.get(window.get("name"))
            samples.append({"provider": row["provider"], "limit_id": window.get("limit_id"),
                            "window": window.get("name"), "used_percent": float(used),
                            "resets_at": float(reset), "duration_minutes": duration,
                            "observed_at": observed, "subject": subject, "account_pool": pool})
    for provider, _started, raw_data, reason in worker_rows:
        if provider not in ("gemini", "grok"):
            continue
        if not isinstance(raw_data, str) or not raw_data:
            continue
        try:
            parsed = json.loads(raw_data)
        except (ValueError, TypeError):
            continue
        if not isinstance(parsed, dict):
            continue
        observed = _utc(parsed.get("observed_at"))
        windows = parsed.get("windows")
        if observed is None or not isinstance(windows, list):
            continue
        for window in windows[:MAX_WINDOWS_PER_POOL]:
            sample_row = _normalize_worker_window_sample(provider, observed, window)
            if sample_row is not None:
                if reason not in (None, "window_validation_incomplete") or window.get("freshness") == "stale":
                    sample_row["freshness"] = "stale"
                samples.append(sample_row)
    return samples


def _identity(sample: dict) -> tuple:
    return (sample.get("subject"), sample.get("account_pool"))


def _identity_order(identity: tuple) -> tuple:
    """A total order over (subject, account_pool) pairs where either part may be None."""
    return tuple((part is None, "" if part is None else str(part)) for part in identity)


def pace_windows(samples: list[dict], *, now: datetime) -> dict:
    """Pace every (provider, limit_id, window) from its current window instance only.

    The current instance is the newest sample's reset time AND its exact (subject, account_pool)
    pair; another subject's or pool's samples under the same key are never part of the rate. The
    entry is the newest pair's series; ``identities`` lists every pair's own series (RCO1 P55-1)."""
    groups: dict[tuple, list[dict]] = {}
    for sample in samples:
        key = (sample["provider"], sample["limit_id"], sample["window"])
        groups.setdefault(key, []).append(sample)
    paced = {}
    for key, rows in groups.items():
        by_identity: dict[tuple, list[dict]] = {}
        for row in rows:
            by_identity.setdefault(_identity(row), []).append(row)
        series = {identity: _pace_series(key, own, now) for identity, own in by_identity.items()}
        newest = max(rows, key=lambda r: r["observed_at"])
        # The top entry is the newest sample's own pair, exactly as before; the index adds every other pair.
        entry = dict(series[_identity(newest)])
        entry["identities"] = [series[identity] for identity in sorted(series, key=_identity_order)]
        paced["/".join(str(k) for k in key)] = entry
    return paced


def _pace_series(key: tuple, rows: list[dict], now: datetime) -> dict:
    """One pair's series: its newest sample's window instance, paced from that pair's samples only."""
    newest = max(rows, key=lambda r: r["observed_at"])
    identity = _identity(newest)
    # The current instance is the newest sample's reset time; older instances are other windows.
    current = sorted((r for r in rows if r["resets_at"] == newest["resets_at"]), key=lambda r: r["observed_at"])
    is_inactive = newest.get("state") in _INACTIVE_STATES or newest["resets_at"] == 0.0
    used_pct = float(newest["used_percent"])
    remaining_pct = round(max(0.0, 100.0 - used_pct), 2)
    resets_at_iso = None if is_inactive else _epoch_to_utc_iso(newest["resets_at"])
    entry = {
        "provider": key[0],
        "limit_id": key[1],
        "window": key[2],
        "subject": identity[0],
        "account_pool": identity[1],
        "used_percent": used_pct,
        "remaining_percent": remaining_pct,
        "resets_at": newest["resets_at"],
        "resets_at_utc": resets_at_iso,
        "duration_minutes": newest["duration_minutes"],
        "observed_at": newest["observed_at"].isoformat(),
        "samples": len(current),
        "rate_percent_per_hour": None,
        "hours_to_reset": None,
        "days_to_reset": None,
        "reset_countdown": "inactive" if is_inactive else "unknown",
        "forecast_percent_at_reset": None,
        "short": None,
        "fill_status": "inactive" if is_inactive else "unknown",
        "window_elapsed_percent": None,
        "fill_pace_delta_percent": None,
        "fill_pace_status": "unknown",
        "verdict": "unknown",
        "reason": None,
    }
    age = (now - newest["observed_at"]).total_seconds()
    duration = newest["duration_minutes"]
    entry["short"] = None if duration is None else duration < SHORT_WINDOW_MINUTES
    if newest.get("freshness") == "stale" or not 0 <= age <= MAX_SAMPLE_AGE_SECONDS:
        entry["fill_status"] = "stale"
        entry["reset_countdown"] = "unknown"
        entry["reason"] = "measurement_stale"
        return entry
    if is_inactive:
        entry["reason"] = "window_inactive"
        return entry

    hours_left = (newest["resets_at"] - now.timestamp()) / 3600.0
    if hours_left <= 0:
        entry["days_to_reset"] = 0.0
        entry["reset_countdown"] = "reset_due"
        entry["fill_status"] = "stale"
        entry["reason"] = "window_already_reset"
        return entry

    days_left = round(hours_left / 24.0, 2)
    countdown = format_reset_countdown(hours_left * 3600.0)
    fill_status, elapsed_pct, pace_delta, pace_status = _compute_fill_and_pace(
        used_percent=used_pct,
        duration_minutes=duration,
        hours_left=hours_left,
        fresh=True,
        stale=False,
        inactive=False,
        reset_due=False,
    )
    entry.update(
        days_to_reset=days_left,
        reset_countdown=countdown,
        fill_status=fill_status,
        window_elapsed_percent=elapsed_pct,
        fill_pace_delta_percent=pace_delta,
        fill_pace_status=pace_status,
    )
    if duration is None:
        entry["reason"] = "window_duration_unknown"
        return entry
    entry["hours_to_reset"] = round(hours_left, 3)
    if used_pct >= 100:
        entry.update(verdict="exhausted", forecast_percent_at_reset=used_pct)
        return entry
    first, last = current[0], current[-1]
    span = (last["observed_at"] - first["observed_at"]).total_seconds()
    # Lead review of #1741: EVERY consecutive pair must be non-decreasing inside one
    # window instance. A dip anywhere (20 -> 80 -> 21) means the counter is not a
    # usage counter we can trust, so there is no rate - never a first/last average.
    falls = any(later["used_percent"] < earlier["used_percent"]
                for earlier, later in zip(current, current[1:]))
    if span < MIN_RATE_SPAN_SECONDS or falls:
        entry["reason"] = "rate_unknown"
        return entry
    last_used = last["used_percent"]
    used_delta = last_used - first["used_percent"]
    # An unchanged integer display may conceal usage within its rounding interval.
    if used_delta == 0 and float(last_used).is_integer():
        entry["reason"] = "rate_unknown"
        return entry
    rate = used_delta / (span / 3600)
    forecast = used_pct + rate * hours_left
    entry.update(rate_percent_per_hour=round(rate, 4), forecast_percent_at_reset=round(forecast, 2))
    if forecast >= OVERRUN_FORECAST_PERCENT:
        entry["verdict"] = "overrun"
    elif forecast <= UNDERUSED_FORECAST_PERCENT:
        entry["verdict"] = "underused"
    else:
        entry["verdict"] = "on_pace"
    return entry


def _unmeasured_windows(windows: list[dict], name_key: str) -> list[str]:
    return sorted({f"{w[name_key]} {w['fill_status']}" for w in windows
                   if w["fill_status"] in ("stale", "unknown")})


def _summarize_provider_fill(paced: dict) -> dict[str, dict[str, Any]]:
    """Aggregate fill status and days-to-reset per provider across all four providers."""
    by_provider: dict[str, list[dict[str, Any]]] = {p: [] for p in ALL_PROVIDERS}
    for entry in paced.values():
        provider = entry.get("provider")
        if provider in by_provider:
            by_provider[provider].append(entry)

    result: dict[str, dict[str, Any]] = {}
    for provider in ALL_PROVIDERS:
        windows = by_provider[provider]
        if not windows:
            result[provider] = {
                "provider": provider,
                "fill_status": "unobserved",
                "window_count": 0,
                "unmeasured_windows": [],
                "limiting_window": None,
                "used_percent": None,
                "remaining_percent": None,
                "soonest_reset_window": None,
                "soonest_reset_days": None,
                "soonest_reset_countdown": "unknown",
                "longest_window_name": None,
                "longest_window_reset_days": None,
                "longest_window_reset_countdown": "unknown",
                "reason": "capacity_unobserved",
            }
            continue
        status = max((w["fill_status"] for w in windows), key=lambda s: _FILL_SEVERITY.get(s, 0))
        measured = [w for w in windows if w["fill_status"] in _CURRENT_FILL]
        limiting = (
            max(
                measured,
                key=lambda w: (
                    w["used_percent"],
                    -(w["days_to_reset"] if w["days_to_reset"] is not None else float("inf")),
                    w["window"],
                ),
            )
            if measured
            else None
        )
        resettable = [w for w in measured if w["days_to_reset"] is not None]
        soonest = (
            min(resettable, key=lambda w: (w["days_to_reset"], w["window"]))
            if resettable
            else None
        )
        longest = (
            max(
                resettable,
                key=lambda w: (
                    w["duration_minutes"] if w["duration_minutes"] is not None else -1,
                    w["days_to_reset"],
                    w["window"],
                ),
            )
            if resettable
            else None
        )
        result[provider] = {
            "provider": provider,
            "fill_status": status,
            "window_count": len(windows),
            "unmeasured_windows": _unmeasured_windows(windows, "window"),
            "limiting_window": limiting["window"] if limiting is not None else None,
            "used_percent": limiting["used_percent"] if limiting is not None else None,
            "remaining_percent": limiting["remaining_percent"] if limiting is not None else None,
            "soonest_reset_window": soonest["window"] if soonest is not None else None,
            "soonest_reset_days": soonest["days_to_reset"] if soonest is not None else None,
            "soonest_reset_countdown": (
                soonest["reset_countdown"]
                if soonest is not None
                else ("inactive" if status == "inactive" else "unknown")
            ),
            "longest_window_name": longest["window"] if longest is not None else None,
            "longest_window_reset_days": longest["days_to_reset"] if longest is not None else None,
            "longest_window_reset_countdown": (
                longest["reset_countdown"]
                if longest is not None
                else ("inactive" if status == "inactive" else "unknown")
            ),
            "reason": limiting["reason"] if limiting is not None else windows[0].get("reason"),
        }
    return result


def _role(catalog: dict, lane: str) -> str:
    if catalog["lanes"][lane]["reviewer"]:
        return "reviewer"
    return "lead" if lane == "codex-lead-1" else "producer"


def recommend(catalog: dict, paced: dict, current_profiles: dict, *, work_mode: str = "production") -> dict:
    """Per-lane shadow recommendation from the paced windows; see the module docstring."""
    if work_mode not in WORK_MODES:
        raise ValueError(f"work_mode must be one of {WORK_MODES}")
    profiles = catalog["capacity_policy"]["profiles"]
    lanes = sorted(catalog["lanes"], key=lambda lane: (ROLE_PRIORITY[_role(catalog, lane)], lane))
    if work_mode == "conserve":
        lanes.reverse()  # producers yield first
    result: dict[str, dict] = {}
    raised_pools: set[str] = set()
    for lane in lanes:
        spec = catalog["lanes"][lane]
        allowed = spec["allowed_profiles"]
        current = current_profiles.get(lane) if isinstance(current_profiles, dict) else None
        entry = {"lane": lane, "role": _role(catalog, lane), "current_profile": current, "target_profile": None,
                 "verdict": "park", "reasons": [], "blocked_by": [], "windows": []}
        result[lane] = entry
        if current not in allowed:
            entry["reasons"].append("current_profile_unverified")
            continue
        profile = profiles[current]
        pool = f"{profile['provider']}/{profile['account_pool']}"
        keys = [f"{profile['provider']}/{limit['id']}/{window}" for limit in profile["limits"]
                for window in limit["windows"]]
        windows = [paced.get(key) for key in keys]
        entry["windows"] = keys
        missing = [key for key, window in zip(keys, windows) if window is None]
        unknown = [key for key, window in zip(keys, windows)
                   if window is not None and window["verdict"] == "unknown"]
        if missing or unknown:
            entry["reasons"].append("capacity_unknown")
            entry["blocked_by"] = missing + unknown
            continue
        index = allowed.index(current)
        overrun = [w for w in windows if w["verdict"] in ("overrun", "exhausted")]
        if overrun or work_mode == "conserve" and entry["role"] == "producer":
            why = "pool_overrun_before_reset" if overrun else "work_mode_conserve"
            if spec["reviewer"]:
                entry["reasons"] += [why, "reviewer_never_lowered"]
            elif index >= spec["floor"]:
                entry["reasons"] += [why, "at_floor"]
            else:
                entry.update(verdict="lower", target_profile=allowed[index + 1], reasons=[why])
            entry["blocked_by"] = [f"{w['provider']}/{w['limit_id']}/{w['window']}" for w in overrun]
            continue
        long_windows = [w for w in windows if not w["short"]]
        if (work_mode != "conserve" and long_windows and all(w["verdict"] == "underused" for w in long_windows)
                and index > 0):
            if pool in raised_pools:
                entry.update(verdict="same", reasons=["raise_queued_one_step_per_pool"])
                continue
            target = allowed[index - 1]
            if profiles[target].get("approved") is not True:
                # Shown, but it does not take the pool's single raise slot: it cannot happen.
                entry.update(target_profile=target, reasons=["capacity_would_expire_unused", "target_not_approved"])
                continue
            entry.update(verdict="raise", target_profile=target, reasons=["capacity_would_expire_unused"])
            raised_pools.add(pool)
            continue
        entry.update(verdict="same", reasons=["at_strongest" if index == 0 else "on_pace"])
    return result


def pace(catalog: dict, catalog_sha256: str, samples: list[dict], current_profiles: dict, *,
         work_mode: str = "production", now: datetime | None = None,
         unobserved_providers: tuple[str, ...] = ("grok",)) -> dict:
    now = now or datetime.now(timezone.utc)
    paced = pace_windows(samples, now=now)
    observed_providers = {entry["provider"] for entry in paced.values()}
    unpaced = [
        {"provider": p, "reason": "capacity_unobserved"}
        for p in unobserved_providers
        if p not in observed_providers
    ]
    return {
        "schema": SCHEMA,
        "decided_at": now.isoformat(),
        "catalog_sha256": catalog_sha256,
        "work_mode": work_mode,
        "execution_allowed": False,
        "windows": paced,
        "provider_fill_summary": _summarize_provider_fill(paced),
        "lanes": recommend(catalog, paced, current_profiles, work_mode=work_mode),
        "unpaced_providers": unpaced,
        "limitations": ["per_lane_cost_not_attributed", "one_step_per_pool_per_evaluation"],
    }


# ---------------------------------------------------------------- all-lane wd.capacity-lane-view.v1 projection

def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


def _validate_nonempty_str(value: Any, *, field: str) -> str:
    if type(value) is not str or not value.strip() or len(value) > MAX_STR_CHARS or "\x00" in value:
        raise ValueError(f"invalid {field}")
    return value


def _validate_optional_str(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or len(value) > MAX_STR_CHARS or "\x00" in value:
        raise ValueError(f"invalid {field}")
    return value if value.strip() else None


def _validate_percent(value: Any) -> float | None:
    if value is None:
        return None
    if not _number(value) or not (0.0 <= value <= 100.0):
        raise ValueError("percent must be a finite number in [0, 100]")
    return round(float(value), 2)


def parse_lane_view_bytes(raw: bytes) -> dict[str, Any]:
    """Strictly decode a UTF-8 ``wd.capacity-lane-view.v1`` JSON payload."""
    if type(raw) is not bytes or not (0 < len(raw) <= MAX_LANE_VIEW_BYTES):
        raise ValueError("lane view payload size out of bounds")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("lane view payload is not valid UTF-8") from exc
    if "\x00" in text:
        raise ValueError("lane view payload contains NUL byte")
    parsed = json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_json_constant,
    )
    if type(parsed) is not dict:
        raise ValueError("lane view root must be a JSON object")
    return parsed


def _saved_observation_freshness(snapshot_at: datetime, now: datetime, *timestamps: Any) -> str:
    # Older captures can omit timestamps. The snapshot bounds their freshness.
    observed = snapshot_at
    for raw in timestamps:
        if raw is not None:
            stamp = _utc(raw)
            if stamp is None or stamp > snapshot_at:
                return "unknown"
            observed = min(observed, stamp)
    return "stale" if now - observed > timedelta(minutes=5) else "fresh"


def _saved_observation_time(snapshot_at: datetime, *timestamps: Any) -> tuple[datetime | None, str]:
    """Return when a saved window was observed, and the basis of that time.

    The oldest explicit window stamp wins (basis ``window``). Without stamps the
    snapshot is only an upper bound (basis ``snapshot``). An invalid or future
    stamp makes the time unknown, as in ``_saved_observation_freshness``.
    """
    stamps: list[datetime] = []
    for raw in timestamps:
        if raw is None:
            continue
        stamp = _utc(raw)
        if stamp is None or stamp > snapshot_at:
            return None, "unknown"
        stamps.append(stamp)
    if not stamps:
        return snapshot_at, "snapshot"
    return min(stamps), "window"


def _format_observation_age(age_seconds: float | None) -> str | None:
    if age_seconds is None:
        return None
    if age_seconds < 60:
        return "<1m"
    return format_reset_countdown(age_seconds)


def _saved_stamp(snapshot_at: datetime, raw: Any) -> str | None:
    """A window stamp as UTC text, or None when absent, invalid or after the snapshot."""
    stamp = None if raw is None else _utc(raw)
    return None if stamp is None or stamp > snapshot_at else _format_utc(stamp)


def _format_stale_evidence(item: dict[str, Any]) -> str:
    """One note for a window without current fill: last fill, its time, and that current is unknown.

    With a provider sample time the note says ``last seen ... at``. With only the
    time the observer received the reading it says ``last received ... at`` and that
    the provider sample time is unknown; with neither, the snapshot bounds it (``by``).
    """
    basis = item["observed_at_basis"]
    provider_known = item.get("provider_observed_at") is not None
    if item["observed_at"] is None or basis == "unknown":
        verb, when = "last seen", "at an unknown time"
    elif basis == "snapshot":
        verb, when = "last seen", f"by {item['observed_at']}"
    elif provider_known:
        verb, when = "last seen", f"at {item['observed_at']}"
    else:
        verb, when = "last received", f"at {item['observed_at']}"
    age = _format_observation_age(item["age_seconds"])
    text = f"{item['window']} {verb} {item['last_used_percent']:.1f}% used {when}"
    if age is not None:
        text += f" ({age} ago)"
    if not provider_known:
        text += ", provider sample time unknown"
    if item["reset_passed"]:
        text += ", window reset since"
    return text + ", current unknown"


def _summarize_lane_view_window(
    window: Any,
    *,
    now_utc: datetime,
    snapshot_at: datetime,
    warning_used: float,
    critical_used: float,
    pace_band: float,
) -> dict[str, Any]:
    if type(window) is not dict:
        raise ValueError("window must be an object")
    limit_id = _validate_nonempty_str(window.get("limit_id"), field="window.limit_id")
    name = _validate_nonempty_str(window.get("name"), field="window.name")
    freshness = _validate_optional_str(window.get("freshness"), field="window.freshness") or "unknown"
    state = _validate_optional_str(window.get("state"), field="window.state")
    reason = _validate_optional_str(window.get("reason"), field="window.reason")
    source = _validate_optional_str(window.get("source"), field="window.source")
    observed_at_dt, observed_at_basis = _saved_observation_time(
        snapshot_at, window.get("received_at"), window.get("provider_observed_at")
    )
    if freshness == "fresh":
        freshness = _saved_observation_freshness(
            snapshot_at, now_utc, window.get("received_at"), window.get("provider_observed_at")
        )
        if freshness == "unknown":
            reason = "observation_time_unknown"
        elif freshness == "stale":
            reason = "observation_or_reset_expired"

    raw_duration = window.get("duration_minutes")
    if raw_duration is None:
        duration_minutes = KNOWN_WINDOW_MINUTES.get(name)
    elif type(raw_duration) is int and 1 <= raw_duration <= 525_600:
        duration_minutes = raw_duration
    else:
        raise ValueError("invalid window.duration_minutes")

    used = _validate_percent(window.get("used_percent"))
    remaining = _validate_percent(window.get("remaining_percent"))
    inconsistent = False
    if used is not None and remaining is not None:
        if abs((used + remaining) - 100.0) > 1.0:
            inconsistent = True
            used = None
            remaining = None
            reason = reason or "inconsistent_percent_pair"
    elif used is not None and remaining is None:
        remaining = round(100.0 - used, 2)
    elif remaining is not None and used is None:
        used = round(100.0 - remaining, 2)

    raw_reset = window.get("resets_at_utc")
    reset_dt = None if raw_reset is None else _utc(raw_reset)
    if raw_reset is not None and reset_dt is None:
        raise ValueError("invalid window.resets_at_utc")

    is_inactive = state in _INACTIVE_STATES or (reset_dt is not None and reset_dt == _EPOCH_ZERO_UTC)
    seconds_to_reset: float | None = None
    hours_to_reset: float | None = None
    days_to_reset: float | None = None
    reset_countdown = "unknown"
    reset_due = False
    resets_at_iso: str | None = None

    if is_inactive:
        reset_countdown = "inactive"
        reason = reason or "window_inactive"
    elif reset_dt is not None:
        resets_at_iso = _format_utc(reset_dt)
        delta_sec = (reset_dt - now_utc).total_seconds()
        if delta_sec <= 0:
            reset_due = True
            seconds_to_reset = 0.0
            hours_to_reset = 0.0
            days_to_reset = 0.0
            reset_countdown = "reset_due"
        else:
            seconds_to_reset = round(delta_sec, 1)
            hours_to_reset = round(delta_sec / 3600.0, 2)
            days_to_reset = round(delta_sec / 86400.0, 2)
            reset_countdown = format_reset_countdown(delta_sec)

    fill_status, elapsed_pct, pace_delta, pace_status = _compute_fill_and_pace(
        used_percent=None if inconsistent else used,
        duration_minutes=duration_minutes,
        hours_left=None if seconds_to_reset is None else seconds_to_reset / 3600.0,
        fresh=(freshness == "fresh"),
        stale=(freshness == "stale"),
        inactive=is_inactive,
        reset_due=reset_due,
        warning_used=warning_used,
        critical_used=critical_used,
        pace_band=pace_band,
    )
    if reset_due and freshness == "fresh" and not is_inactive:
        reason = reason or "window_reset_due"

    return {
        "limit_id": limit_id,
        "name": name,
        "duration_minutes": duration_minutes,
        "used_percent": used,
        "remaining_percent": remaining,
        "resets_at_utc": resets_at_iso,
        "seconds_to_reset": seconds_to_reset,
        "hours_to_reset": hours_to_reset,
        "days_to_reset": days_to_reset,
        "reset_countdown": reset_countdown,
        "freshness": freshness,
        "fill_status": fill_status,
        "window_elapsed_percent": elapsed_pct,
        "fill_pace_delta_percent": pace_delta,
        "fill_pace_status": pace_status,
        "source": source,
        "reason": reason,
        "observed_at": None if observed_at_dt is None else _format_utc(observed_at_dt),
        "observed_at_basis": observed_at_basis,
        "observation_age_seconds": (
            None if observed_at_dt is None else round((now_utc - observed_at_dt).total_seconds(), 1)
        ),
        "received_at": None if observed_at_dt is None else _saved_stamp(snapshot_at, window.get("received_at")),
        "provider_observed_at": (
            None if observed_at_dt is None else _saved_stamp(snapshot_at, window.get("provider_observed_at"))
        ),
    }


def _extract_profile_brief(profile_obj: Any) -> dict[str, Any]:
    if type(profile_obj) is not dict:
        return {"model": None, "effort": None, "freshness": "unknown"}
    return {
        "model": _validate_optional_str(profile_obj.get("model"), field="profile.model"),
        "effort": _validate_optional_str(profile_obj.get("effort"), field="profile.effort"),
        "freshness": _validate_optional_str(profile_obj.get("freshness"), field="profile.freshness") or "unknown",
    }


def _provider_reset_records(windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Provider reset instants already on the windows. Never invent one."""
    records = []
    for window in windows:
        instant = window.get("resets_at_utc")
        records.append({
            "limit_id": window["limit_id"],
            "name": window["name"],
            "resets_at_utc": instant if type(instant) is str and instant else None,
        })
    return records


def _format_provider_reset(record: dict[str, Any]) -> str:
    label = f"{record['limit_id']}/{record['name']}"
    instant = record.get("resets_at_utc")
    if type(instant) is str and instant:
        return f"{label} resets {instant}"
    return f"{label} reset unknown"


def _format_lane_summary_line(entry: dict[str, Any]) -> str:
    lane = entry["lane"]
    status = entry["fill_status"]
    if status in ("unobserved", "conflict", "unmapped"):
        return f"{lane} [{status}] {entry.get('reason') or status}"
    parts: list[str] = []
    if entry["used_percent"] is not None and entry["remaining_percent"] is not None:
        parts.append(f"used {entry['used_percent']:.1f}% ({entry['remaining_percent']:.1f}% left)")
    if entry["longest_window_reset_days"] is not None:
        wname = entry["longest_window_name"] or "window"
        parts.append(
            f"{wname} reset {entry['longest_window_reset_days']:.2f}d "
            f"({entry['longest_window_reset_countdown']})"
        )
    if (
        entry["soonest_reset_days"] is not None
        and entry["soonest_reset_window"] != entry["longest_window_name"]
    ):
        sname = entry["soonest_reset_window"] or "next"
        parts.append(
            f"{sname} reset {entry['soonest_reset_days']:.2f}d "
            f"({entry['soonest_reset_countdown']})"
        )
    parts.extend(entry["unmeasured_windows"])
    if not parts:
        parts.append(entry.get("reason") or "no_active_window")
    parts.extend(_format_stale_evidence(item) for item in entry.get("stale_evidence", []))
    parts.extend(_format_provider_reset(item) for item in entry.get("provider_resets") or [])
    return f"{lane} [{status}] " + " | ".join(parts)


def summarize_lane_view_fill_reset(
    lane_view: dict[str, Any],
    *,
    now: datetime | str | None = None,
    warning_used_percent: float = WARNING_USED_PERCENT,
    critical_used_percent: float = CRITICAL_USED_PERCENT,
    pace_band_percent: float = FILL_PACE_BAND_PERCENT,
) -> dict[str, Any]:
    """Summarize all-lane fill limits and days-to-reset from ``wd.capacity-lane-view.v1``.

    Omitting ``now`` replays the snapshot at capture time. Live readers pass their read time.
    Pure data, zero I/O, never echoes ``session_ref``, always ``execution_allowed: False``.
    """
    if type(lane_view) is not dict:
        raise ValueError("lane_view must be a dict")
    if lane_view.get("schema") != LANE_VIEW_SCHEMA:
        raise ValueError(f"unsupported schema; expected {LANE_VIEW_SCHEMA}")
    if lane_view.get("execution_allowed") is not False:
        raise ValueError("lane_view must declare execution_allowed=false")

    observed_dt = _utc(lane_view.get("observed_at"))
    if observed_dt is None:
        raise ValueError("invalid lane_view.observed_at")

    if now is None:
        now_dt = observed_dt
    elif type(now) is datetime:
        now_dt = _aware_utc(now)
    elif type(now) is str:
        parsed_now = _utc(now)
        if parsed_now is None:
            raise ValueError("invalid now timestamp")
        now_dt = parsed_now
    else:
        raise ValueError("now must be an aware datetime, ISO-8601 UTC string, or None")

    if now_dt < observed_dt:
        raise ValueError("now cannot precede lane_view.observed_at")

    if not (_number(warning_used_percent) and 0.0 <= warning_used_percent <= 100.0):
        raise ValueError("invalid warning_used_percent")
    if not (_number(critical_used_percent) and 0.0 <= critical_used_percent <= 100.0):
        raise ValueError("invalid critical_used_percent")
    if warning_used_percent > critical_used_percent:
        raise ValueError("warning_used_percent cannot exceed critical_used_percent")
    if not (_number(pace_band_percent) and 0.0 <= pace_band_percent <= 100.0):
        raise ValueError("invalid pace_band_percent")

    raw_lanes = lane_view.get("lanes")
    raw_pools = lane_view.get("pools")
    if type(raw_lanes) is not list or len(raw_lanes) > MAX_LANES:
        raise ValueError("invalid lane_view.lanes")
    if type(raw_pools) is not list or len(raw_pools) > MAX_POOLS:
        raise ValueError("invalid lane_view.pools")

    pools_by_ref: dict[str, dict[str, Any]] = {}
    pool_summaries: list[dict[str, Any]] = []
    for raw_pool in raw_pools:
        if type(raw_pool) is not dict:
            raise ValueError("pool entry must be an object")
        pool_ref = _validate_nonempty_str(raw_pool.get("pool_ref"), field="pool.pool_ref")
        if pool_ref in pools_by_ref:
            raise ValueError(f"duplicate pool_ref: {pool_ref}")
        provider = _validate_nonempty_str(raw_pool.get("provider"), field="pool.provider")
        if provider not in KNOWN_PROVIDERS:
            raise ValueError(f"unknown pool.provider: {provider}")
        mapping_source = _validate_optional_str(raw_pool.get("mapping_source"), field="pool.mapping_source") or "unknown"
        pool_reason = _validate_optional_str(raw_pool.get("reason"), field="pool.reason")
        external_use = raw_pool.get("external_use")
        if external_use is not None and type(external_use) is not bool:
            raise ValueError("invalid pool.external_use")

        raw_members = raw_pool.get("lanes")
        if type(raw_members) is not list or len(raw_members) > MAX_LANES:
            raise ValueError("invalid pool.lanes")
        members = [_validate_nonempty_str(m, field="pool.lanes[]") for m in raw_members]

        raw_windows = raw_pool.get("windows")
        if type(raw_windows) is not list or len(raw_windows) > MAX_WINDOWS_PER_POOL:
            raise ValueError("invalid pool.windows")

        summarized_windows = [
            _summarize_lane_view_window(
                w,
                now_utc=now_dt,
                snapshot_at=observed_dt,
                warning_used=float(warning_used_percent),
                critical_used=float(critical_used_percent),
                pace_band=float(pace_band_percent),
            )
            for w in raw_windows
        ]
        summarized_windows.sort(
            key=lambda w: (w["duration_minutes"] is None, w["duration_minutes"] or 0, w["name"], w["limit_id"])
        )

        if mapping_source == "conflict" or pool_reason == "conflicting_observations":
            pool_status = "conflict"
            pool_reason = pool_reason or "conflicting_pool_binding"
            effective_windows: list[dict[str, Any]] = []
        elif not summarized_windows:
            pool_status = "unobserved"
            pool_reason = pool_reason or "no_observation"
            effective_windows = []
        else:
            effective_windows = summarized_windows
            pool_status = max(
                (w["fill_status"] for w in effective_windows),
                key=lambda s: _FILL_SEVERITY.get(s, 0),
            )

        pool_summary = {
            "pool_ref": pool_ref,
            "provider": provider,
            "lanes": members,
            "external_use": external_use,
            "mapping_source": mapping_source,
            "fill_status": pool_status,
            "reason": pool_reason,
            "windows": effective_windows,
            "unmeasured_windows": _unmeasured_windows(effective_windows, "name"),
        }
        pools_by_ref[pool_ref] = pool_summary
        pool_summaries.append(pool_summary)

    seen_lanes: set[str] = set()
    lane_summaries: list[dict[str, Any]] = []
    for raw_lane in raw_lanes:
        if type(raw_lane) is not dict:
            raise ValueError("lane entry must be an object")
        lane_name = _validate_nonempty_str(raw_lane.get("lane"), field="lane.lane")
        if lane_name in seen_lanes:
            raise ValueError(f"duplicate lane: {lane_name}")
        seen_lanes.add(lane_name)

        provider = _validate_nonempty_str(raw_lane.get("provider"), field="lane.provider")
        if provider not in KNOWN_PROVIDERS:
            raise ValueError(f"unknown lane.provider: {provider}")

        pool_ref = _validate_optional_str(raw_lane.get("pool_ref"), field="lane.pool_ref")
        mapping_source = _validate_optional_str(raw_lane.get("mapping_source"), field="lane.mapping_source") or "unknown"
        auth_state = _validate_optional_str(raw_lane.get("auth_state"), field="lane.auth_state") or "unknown"
        activity_state = _validate_optional_str(raw_lane.get("activity_state"), field="lane.activity_state") or "unknown"

        effective_profile = _extract_profile_brief(raw_lane.get("effective"))
        if effective_profile["freshness"] == "fresh":
            effective_profile["freshness"] = _saved_observation_freshness(
                observed_dt, now_dt, raw_lane["effective"].get("observed_at")
            )
        if effective_profile["freshness"] != "fresh":
            effective_profile["model"] = effective_profile["effort"] = None
        requested_profile = _extract_profile_brief(raw_lane.get("requested"))

        pool = pools_by_ref.get(pool_ref) if pool_ref is not None else None
        if mapping_source == "conflict" or (pool is not None and pool["mapping_source"] == "conflict"):
            lane_status = "conflict"
            lane_reason: str | None = (
                (pool["reason"] if pool is not None else None) or "conflicting_pool_binding"
            )
            windows: list[dict[str, Any]] = []
        elif pool_ref is None or mapping_source == "unknown":
            lane_status = "unmapped"
            lane_reason = "pool_unmapped"
            windows = []
        elif pool is None or pool["provider"] != provider or lane_name not in pool["lanes"]:
            lane_status = "conflict"
            lane_reason = "pool_membership_mismatch"
            windows = []
        else:
            windows = pool["windows"]
            lane_status = pool["fill_status"]
            lane_reason = pool["reason"]

        measured_windows = [w for w in windows if w["fill_status"] in _CURRENT_FILL]
        limiting = (
            max(
                measured_windows,
                key=lambda w: (
                    w["used_percent"],
                    -(w["seconds_to_reset"] if w["seconds_to_reset"] is not None else float("inf")),
                    w["name"],
                ),
            )
            if measured_windows
            else None
        )
        resettable_windows = [w for w in measured_windows if w["seconds_to_reset"] is not None]
        # The next reset is the soonest exact future instant, including when
        # fill is unknown or stale. Rounded seconds are only for display, so a
        # sub-tenth future instant is not elapsed and a rounded tie keeps the
        # earlier instant. Identical instants still break by name, then limit_id.
        # An elapsed instant is not a future reset and does not restore the last fill.
        future_resets = []
        for window in windows:
            reset_at = _utc(window.get("resets_at_utc")) if window.get("resets_at_utc") else None
            if reset_at is not None and reset_at > now_dt:
                future_resets.append((reset_at, window))
        soonest = (
            min(future_resets, key=lambda item: (item[0], item[1]["name"], item[1]["limit_id"]))[1]
            if future_resets
            else None
        )
        longest = (
            max(
                resettable_windows,
                key=lambda w: (
                    w["duration_minutes"] if w["duration_minutes"] is not None else -1,
                    w["seconds_to_reset"],
                    w["name"],
                ),
            )
            if resettable_windows
            else None
        )
        if lane_reason is None and limiting is not None and limiting["reason"] is not None:
            lane_reason = limiting["reason"]

        # Last fill of windows without a current reading (stale, or of unknown
        # freshness with a dated reading), only from this lane's own pool.
        # Historical evidence: it never fills used_percent or the current status.
        stale_evidence = sorted(
            (
                {
                    "window": w["name"],
                    "freshness": w["freshness"],
                    "last_used_percent": w["used_percent"],
                    "last_remaining_percent": w["remaining_percent"],
                    "observed_at": w["observed_at"],
                    "observed_at_basis": w["observed_at_basis"],
                    "received_at": w["received_at"],
                    "provider_observed_at": w["provider_observed_at"],
                    "age_seconds": w["observation_age_seconds"],
                    "reset_passed": w["reset_countdown"] == "reset_due",
                    "current_quota": "unknown",
                }
                for w in windows
                if w["used_percent"] is not None
                and (
                    w["fill_status"] == "stale"
                    or (w["fill_status"] == "unknown" and w["observed_at"] is not None)
                )
            ),
            key=lambda item: (-item["last_used_percent"], item["window"]),
        )

        entry = {
            "lane": lane_name,
            "provider": provider,
            "pool_ref": pool_ref,
            "mapping_source": mapping_source,
            "auth_state": auth_state,
            "activity_state": activity_state,
            "effective_model": effective_profile["model"],
            "effective_effort": effective_profile["effort"],
            "effective_profile_freshness": effective_profile["freshness"],
            "requested_model": requested_profile["model"],
            "fill_status": lane_status,
            "unmeasured_windows": pool["unmeasured_windows"] if windows else [],
            "limiting_window": limiting["name"] if limiting is not None else None,
            "used_percent": limiting["used_percent"] if limiting is not None else None,
            "remaining_percent": limiting["remaining_percent"] if limiting is not None else None,
            "fill_pace_status": limiting["fill_pace_status"] if limiting is not None else "unknown",
            "fill_pace_delta_percent": limiting["fill_pace_delta_percent"] if limiting is not None else None,
            "soonest_reset_window": soonest["name"] if soonest is not None else None,
            "soonest_reset_at_utc": soonest["resets_at_utc"] if soonest is not None else None,
            "soonest_reset_days": soonest["days_to_reset"] if soonest is not None else None,
            "soonest_reset_countdown": (
                soonest["reset_countdown"]
                if soonest is not None
                else ("inactive" if lane_status == "inactive" else "unknown")
            ),
            "longest_window_name": longest["name"] if longest is not None else None,
            "longest_window_reset_days": longest["days_to_reset"] if longest is not None else None,
            "longest_window_reset_countdown": (
                longest["reset_countdown"]
                if longest is not None
                else ("inactive" if lane_status == "inactive" else "unknown")
            ),
            "reason": lane_reason,
            "stale_evidence": stale_evidence,
            "windows": windows,
            "provider_resets": _provider_reset_records(windows),
        }
        entry["summary_line"] = _format_lane_summary_line(entry)
        lane_summaries.append(entry)

    return {
        "schema": FILL_RESET_SCHEMA,
        "observed_at": _format_utc(observed_dt),
        "evaluated_at": _format_utc(now_dt),
        "snapshot_age_seconds": round((now_dt - observed_dt).total_seconds(), 1),
        "execution_allowed": False,
        "authority": "none",
        "lanes": lane_summaries,
        "pools": pool_summaries,
    }


def format_fill_reset_table(summary: dict[str, Any]) -> str:
    """Render a compact ASCII fill-limit and days-to-reset table for all lanes."""
    if type(summary) is not dict or summary.get("schema") != FILL_RESET_SCHEMA:
        raise ValueError(f"expected {FILL_RESET_SCHEMA} summary object")
    rows = [
        f"CAPACITY FILL & RESET SUMMARY | observed {summary['observed_at']} "
        f"| evaluated {summary['evaluated_at']} | read-only, advisory",
        "LANE | PROVIDER | STATUS | USED | LEFT | MODEL | EFFORT | NEXT_RESET_UTC | NEXT_RESET_DAYS | LONG_RESET_DAYS | PACE | NOTE",
    ]
    for lane in summary.get("lanes", []):
        used = "?" if lane["used_percent"] is None else f"{lane['used_percent']:.1f}%"
        left = "?" if lane["remaining_percent"] is None else f"{lane['remaining_percent']:.1f}%"
        soonest = (
            lane["soonest_reset_countdown"]
            if lane["soonest_reset_days"] is None
            else f"{lane['soonest_reset_days']:.2f}d ({lane['soonest_reset_countdown']})"
        )
        longest = (
            lane["longest_window_reset_countdown"]
            if lane["longest_window_reset_days"] is None
            else f"{lane['longest_window_reset_days']:.2f}d ({lane['longest_window_reset_countdown']})"
        )
        notes = [
            lane["reason"] or lane["limiting_window"],
            *lane.get("unmeasured_windows", []),
            *(_format_stale_evidence(item) for item in lane.get("stale_evidence", [])),
            *(_format_provider_reset(item) for item in lane.get("provider_resets") or []),
        ]
        note = ", ".join(filter(None, notes)) or "-"
        current_profile = lane.get("effective_profile_freshness") == "fresh"
        model = lane.get("effective_model") if current_profile else None
        effort = lane.get("effective_effort") if current_profile else None
        rows.append(
            f"{lane['lane']} | {lane['provider']} | {lane['fill_status']} | {used} | {left} | "
            f"{model or '?'} | {effort or '?'} | {lane.get('soonest_reset_at_utc') or '?'} | "
            f"{soonest} | {longest} | {lane['fill_pace_status']} | {note}"
        )
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--store", help="observer observations.sqlite (read-only)")
    source_group.add_argument("--lane-view", help="wd.capacity-lane-view.v1 JSON path, or '-' for stdin")
    parser.add_argument("--catalog", default=str(Path(__file__).resolve().parents[1] / "configs" /
                                                "lane_profile_catalog.json"))
    parser.add_argument("--current-profiles", default="{}",
                        help='JSON object lane -> verified current profile id (D3 binding), e.g. {"fable-5": "..."}')
    parser.add_argument("--work-mode", default="production", choices=WORK_MODES)
    parser.add_argument("--now", default=None, help="optional evaluation UTC ISO-8601 timestamp (for --lane-view)")
    parser.add_argument("--format", choices=("json", "table"), default="json",
                        help="output format for --lane-view (json or table)")
    args = parser.parse_args(argv)
    if args.lane_view is not None:
        try:
            if args.lane_view == "-":
                raw = sys.stdin.buffer.read(MAX_LANE_VIEW_BYTES + 1)
            else:
                with Path(args.lane_view).open("rb") as stream:
                    raw = stream.read(MAX_LANE_VIEW_BYTES + 1)
            evaluation_time = datetime.now(timezone.utc) if args.now is None else args.now
            summary = summarize_lane_view_fill_reset(parse_lane_view_bytes(raw), now=evaluation_time)
        except (OSError, ValueError) as exc:
            print(json.dumps({"schema": FILL_RESET_SCHEMA, "error": f"{exc.__class__.__name__}: unreadable lane view",
                              "execution_allowed": False, "authority": "none"}, sort_keys=True))
            return 2
        if args.format == "table":
            print(format_fill_reset_table(summary))
        else:
            print(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False))
        return 0
    try:
        current = json.loads(args.current_profiles)
        if not isinstance(current, dict) or not all(k in LANES for k in current):
            raise ValueError("current profiles must map known lanes to profile ids")
        catalog, digest = load_catalog(args.catalog)
        report = pace(catalog, digest, read_samples(args.store), current, work_mode=args.work_mode)
    except (OSError, ValueError) as exc:
        print(json.dumps({"schema": SCHEMA, "error": f"{exc.__class__.__name__}: {exc}",
                          "execution_allowed": False}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
