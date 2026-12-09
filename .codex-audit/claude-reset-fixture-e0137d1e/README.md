# Claude fixed-reset fixture (fable-5, evidence for grok-build-1's buffer package)

Synthetic only (session `fixture-session-0001`, made-up values, temp store). Code: origin/main
a69ae768; `tools/wd_capacity_pacing.py` (ca9c5d47) and `tools/bridge_capacity_collector.py`
(a2e5aba1) blobs are identical at c2abac7a (#2285); the pacer blob differs at e8d33dac (#2282).
The fixture never says which release is installed; check the bundle before mapping this to production.

```
python -I -B .codex-audit/claude-reset-fixture-e0137d1e/claude_reset_fixture.py --repo . --out .codex-audit/claude-reset-fixture-e0137d1e/out --tmp C:/Python/wd-test-tmp/wp3
```

Output: `out/chain.json` (inputs, stored row, every stage per read), `out/run.txt` (lines below).

## Chain exercised (real functions)

statusline JSON -> `collect_claude` (collector l.528) -> `save_observation` -> `status()` (l.783;
Claude rows get freshness `provider_timestamp_unknown`, l.~829) -> the summary fields
`Get-WdCapacityStatus.ps1` copies (l.221-223: quota_observed_at = observed_at, quota_freshness,
quota_windows) -> `wd_capacity_lane_view.native_windows` (l.119, display boundary) and separately
store -> `wd_capacity_pacing.read_samples` / `pace_windows` (countdown).

## Source semantics at the boundary

* Reset: `rate_limits.<window>.resets_at` integer epoch seconds (documented), kept as-is by
  `quota_payload` (l.~175), shown as absolute ISO `resets_at_utc` by `native_windows`
  (`type(reset) is int` only, l.~134) and by the pacer. It is a fixed provider instant; it does
  not move between reads.
* Observation time: `observed_at` is the callback **receipt** time (`utcnow()` in
  `collect_claude`), shown as `received_at`; `provider_observed_at` is always None: the statusline
  carries no provider sample time, so a re-received frozen sample and a newer provider sample are
  indistinguishable by timestamp; only a changed value (79 -> 80) shows a newer sample.
* Missing `resets_at` stays None/unknown at every stage (no inference).
* A second distinct window (hypothetical key `seven_day_fable`, NOT documented) stays separate end
  to end with its own reset.

## Results (lane view, then pacer countdown)

| read (now) | seven_day reset shown | freshness | pacer countdown |
|---|---|---|---|
| 07:00:30, 30 s after receipt | 2026-12-09T18:00Z | unknown | 10h 59m |
| 07:02:30, after 2nd receipt (same values) | same instant | unknown | 10h 57m |
| 07:22:00, receipt 20 min old | same instant | stale | **unknown** |
| 07:30:30, newer sample (80 %) | same instant | unknown | 10h 29m |
| 18:10, after the all-model reset | same instant | stale | **unknown** (not reset_due) |
| missing resets_at | None | unknown | n/a |

Finding for Grok: the reset instant is never lost before display, but the pacer blanks the
countdown to `unknown` whenever the newest sample is older than `MAX_SAMPLE_AGE_SECONDS` = 900 s
(`_pace_series` l.~488: the staleness test runs before the reset arithmetic), so with a Claude
lane idle for 15 min a fixed provider reset shows no countdown, and after the reset it shows
`unknown` rather than `reset_due`. Not checked here: `summarize_lane_view_fill_reset` /
`format_fill_reset_table` on a full lane view, and PowerShell JSON round-tripping in
`Get-WdCapacityStatus.ps1`.
