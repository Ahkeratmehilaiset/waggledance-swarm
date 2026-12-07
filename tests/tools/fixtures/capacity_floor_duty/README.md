# Floor-duty fixture corpus for capacity admission (slice G)

Author: claude-rco-2. Date: 2026-12-07. Written for codex-tools-1, who copies these files byte for byte
into `tests/tools/fixtures/capacity_floor_duty/` in PR G and writes the test code. claude-rco-1 reviews
this corpus; claude-rco-2 reviews only the Tools code of PR G. RCO2 ran nothing: this is a static lane.

Basis: final-plan-B.md (sha e0774df9), correction 3: a floor duty remains eligible under existing
controls; it is never admitted beyond them. Holds, permissions, review requirements, real exhaustion and
provider refusals still apply. A floor duty is identified from the item itself, never from a label the
requester picks.

## Files

| File | What it pins |
|---|---|
| `admission_cases.json` | `admission(pool_report, duty, controls)` outcomes for broken, stale and valid pool reports |
| `duty_classification_cases.json` | how a floor duty is recognised from the item itself |
| `SHA256SUMS.txt` | sha256 of the two JSON files and this README |

## admission_cases.json

Each case has:

- `name`: a unique id.
- `lane` and `lane_pool`: the lane asking and the pool the pool map gives it.
- One input form, exactly one of:
  - `pool_report`: an object or null. Null means no record at all.
  - `pool_report_text`: raw text, for unreadable records. Parse it the way the real reader would, then
    treat a parse failure as an unreadable record.
- `duty`: one of the duty kinds below.
- `controls`: `provider_refusal` and `hold` (booleans). This is where existing controls come in.
- `expected`:
  - `eligible`: bool.
  - `scope`: one of `floor`, `normal`, `filler-only` or `start-nothing`.
  - `reason`: advisory. The tests compare `eligible` and `scope` strictly. They compare `reason` only if
    Tools adopts these names.

A valid `pool_report` has the shape of one entry of `wd_capacity_replay.replay()["pools"]` on main.

### Duty kinds

- Floor duties:
  - `bound_reply_to_me`
  - `veto_scan`
  - `retract_own_veto`
  - `rco_row_class_a`
  - `merge_tree_check`
  - `operator_words`
  - `safe_handoff`
- Optional work: `optional_work` and `filler_work`.

Any other duty name must raise `ValueError`.

### Rules the cases encode

1. **Broken record.** This covers a missing, unreadable or schema-invalid record, a pool other than the
   lane's pool, a future-dated observation, and any issue present. In all of these, floor duties keep
   `eligible` true with scope `floor`. Optional and filler work are not eligible, with scope
   `start-nothing`.
2. **Reserve breached.** When the allocatable percent is 0 but the nominal remaining percent is still
   above 0, floor duties stay eligible. Optional work is not eligible.
3. **Real exhaustion.** When the nominal remaining percent is 0 or less, nothing is eligible, floor duties
   included. The provider would refuse the turn anyway. Reason `real_exhaustion`.
4. **Provider refusal.** When `controls.provider_refusal` is true, nothing is eligible until a later
   success. Reason `provider_refusal`.
5. **Hold.** When `controls.hold` is true, only the two read-or-clear duties stay eligible: `veto_scan`
   and `retract_own_veto`. Everything else is not eligible, reason `hold`.
   - Contested design point, decided by RCO2 for the corpus: reading the veto state and withdrawing one's
     own block never act on held work.
   - If Lead or Tools disagree, change these two cases. Do not change the rule silently.
6. **Valid report.** For a valid report with no issues:
   - Ramp `normal` gives optional work eligible with scope `normal`.
   - Ramp `filler-only` gives filler work eligible and optional work not eligible.
   - Ramp `start-nothing` gives neither.
   - Floor duties are eligible with scope `floor`.
7. **No raise.** No case may yield a scope or field that raises effort. The replay vocabulary has no
   boost, and the output must not carry one.

## duty_classification_cases.json

These cases pin `classify_duty(item, lane)`, which returns one floor-duty kind or null. The item is a
bridge event or a lane action record. The rules:

- **`bound_reply_to_me`:** a `requested` event with a string `request_id`, whose `to` names exactly this
  lane among its recipients, and whose `expected_responders` contains this lane.
- **`operator_words`:** an event with `agent` equal to `operator`, addressed to this lane.
- **Action records:** they carry `action` set by the lane's own code path, never by the requester.
  - `veto_scan`: always this kind.
  - `retract_own_veto`: only when `prior_decision.agent` is this lane.
  - `rco_row_class_a`: only when `class` is `a` and the lane is a recognised RCO.
  - `merge_tree_check`: only when `passed_by` contains this lane.
- **Never trusted:** payload flags such as `floor_duty: true`, words in the message text, and requests
  addressed to other lanes all give null.
