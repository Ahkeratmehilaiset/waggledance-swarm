# SPDX-License-Identifier: Apache-2.0
"""Synthetic Claude all-model and Fable window fixtures through the installed-equivalent reader chain.

Evidence only (buffer package owned by grok-build-1). No real account data: synthetic session id,
synthetic values, a temp observer store. The chain is the one the installed release runs:

  statusline JSON --collect_claude--> observation row --save_observation--> observer store
  --status()--> status observation (what Get-WdCapacityStatus.ps1 copies into the lane summary:
  quota_observed_at = observed_at, quota_freshness = freshness, quota_windows)
  --wd_capacity_lane_view.native_windows()--> lane view window (display boundary)
  and, separately, store --wd_capacity_pacing.read_samples/pace_windows--> pacer countdown.

The Fable window key is HYPOTHETICAL: Claude Code documents only rate_limits.five_hour and
rate_limits.seven_day; this fixture adds "seven_day_fable" only to show what the chain does if a
second, distinct weekly window is ever supplied.

Run from the repo root: python -I -B <this file> --repo . --out <dir> [--tmp <dir>]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile

ALL_RESET = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)      # fixed provider instant, all models
FABLE_RESET = datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)    # fixed provider instant, Fable (hypothetical)
T1 = datetime(2026, 12, 9, 7, 0, tzinfo=timezone.utc)
T2 = T1 + timedelta(minutes=2)          # second callback, same provider values (frozen sample re-received)
T3 = T1 + timedelta(minutes=30)         # newer provider sample: value moved
READS = {
    "read1_fresh_receipt": T1 + timedelta(seconds=30),
    "read2_after_second_receipt": T2 + timedelta(seconds=30),
    "read3_receipt_older_than_5min": T2 + timedelta(minutes=20),
    "read4_after_newer_sample": T3 + timedelta(seconds=30),
    "read5_after_all_model_reset": ALL_RESET + timedelta(minutes=10),
}


def statusline(used_all: float, used_fable: float, *, reset_all=ALL_RESET, fable=True) -> dict:
    limits = {"seven_day": {"used_percentage": used_all, "resets_at": int(reset_all.timestamp())}}
    if fable:
        limits["seven_day_fable"] = {"used_percentage": used_fable, "resets_at": int(FABLE_RESET.timestamp())}
    return {"session_id": "fixture-session-0001", "model": {"id": "claude-opus-5-5"}, "effort": {"level": "high"},
            "context_window": {"total_input_tokens": 1, "total_output_tokens": 1}, "rate_limits": limits}


def run(repo: Path, tmp: Path) -> dict:
    sys.path.insert(0, str(repo))
    import tools.bridge_capacity_collector as collector
    import tools.wd_capacity_lane_view as lane_view
    import tools.wd_capacity_pacing as pacing

    def ingest(store: Path, payload: dict, at: datetime) -> dict:
        original = collector.utcnow
        collector.utcnow = lambda: at.isoformat()
        try:
            observation = collector.collect_claude(payload)
        finally:
            collector.utcnow = original
        collector.save_observation(store, observation)
        return observation

    store = tmp / "observations.sqlite"
    inputs = [("T1", T1, statusline(79, 100)), ("T2", T2, statusline(79, 100)), ("T3", T3, statusline(80, 100))]
    stored = []
    result: dict = {"inputs": [], "reads": {}}
    for label, at, payload in inputs:
        result["inputs"].append({"label": label, "callback_at": at.isoformat(), "statusline": payload})
    for name, now in READS.items():
        for label, at, payload in inputs:
            if at <= now - timedelta(seconds=1) and label not in stored:
                obs = ingest(store, payload, at)
                stored.append(label)
                if label == "T1":
                    result["stored_row_T1"] = {k: obs.get(k) for k in (
                        "source_ref", "observed_at", "quota_freshness_basis", "payload")}
        status = collector.status(store, now=now)
        row = next(o for o in status["observations"] if o["provider"] == "claude")
        summary = {"quota_observed_at": row["observed_at"], "quota_freshness": row["freshness"],
                   "quota_windows": row["quota_windows"]}
        displayed = lane_view.native_windows(summary, "claude:statusline", now)
        paced = pacing.pace_windows(pacing.read_samples(store), now=now)
        result["reads"][name] = {
            "now": now.isoformat(),
            "status_row": {"observed_at": row["observed_at"], "freshness": row["freshness"],
                           "quota_state": row["quota_state"], "quota_windows": row["quota_windows"]},
            "lane_view_windows": displayed,
            "pacer": [dict({k: w.get(k) for k in ("used_percent", "resets_at_utc", "reset_countdown",
                                                   "hours_to_reset", "observed_at")}, window=key)
                      for key, w in paced.items() if key.startswith("claude/")],
        }
    # Missing reset: the provider omits resets_at for the all-model window.
    missing = tmp / "missing.sqlite"
    payload = statusline(79, 100)
    del payload["rate_limits"]["seven_day"]["resets_at"]
    ingest(missing, payload, T1)
    status = collector.status(missing, now=READS["read1_fresh_receipt"])
    row = next(o for o in status["observations"] if o["provider"] == "claude")
    result["reads"]["missing_reset"] = {
        "status_row": {"quota_state": row["quota_state"], "quota_windows": row["quota_windows"]},
        "lane_view_windows": lane_view.native_windows(
            {"quota_observed_at": row["observed_at"], "quota_freshness": row["freshness"],
             "quota_windows": row["quota_windows"]}, "claude:statusline", READS["read1_fresh_receipt"]),
    }
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--tmp", type=Path)
    args = parser.parse_args(argv)
    tmp = Path(tempfile.mkdtemp(prefix="claude-reset-", dir=args.tmp))
    try:
        result = run(args.repo.resolve(), tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "chain.json").write_text(json.dumps(result, indent=1, default=str) + "\n", encoding="utf-8")
    for name, read in result["reads"].items():
        for w in read["lane_view_windows"]:
            print(f"{name:<32} {w['name']:<15} used={w['used_percent']!s:<5} resets_at_utc={w['resets_at_utc']} "
                  f"received_at={w['received_at']} provider_observed_at={w['provider_observed_at']} "
                  f"freshness={w['freshness']}")
        for p in read.get("pacer", []):
            print(f"{'':<32} pacer {p['window']:<15} resets_at_utc={p['resets_at_utc']} countdown={p['reset_countdown']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
