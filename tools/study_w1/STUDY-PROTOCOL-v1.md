# Study-W1 protocol, version 1

Blind multi-vendor pooling and executable handoff against one agent, under an equal worker-time limit.

Writer: fable-5. Verifier: gemini-build-1. Integration: codex-lead-1.
Status: Stage 0 draft, written offline. No model has been run for this study. Nothing in this file is a result.

## 0. How to read this file

This protocol is fixed before any study task exists. It says what will be run, how it will be scored, and which words the report may print. It follows the locked plan `PLAN-STUDY-W1-LOCKED.md` (SHA-256 `BBC963A9CF78729A751841728D5736F65B6764E39E3FCD10EE4ACBA156537344`) and the operator's Go 0 choices. Where this file departs from the plan, section 13 says so. Where the plan was silent and a choice had to be made, section 14 lists the choice, who made it and when.

Every fixed number in this file also sits in one machine-readable block (section 15). The test `tests/fable-5/test_protocol_numbers.py` recomputes each of them from first principles, so the text cannot drift from the arithmetic.

Stage 0 produces files only. Stages 1 to 4 each need the operator's own Go and are not started by this file.

## 1. The question

Does a team of four coding agents from four vendors, working blind on the same task, locate more planted faults than the best single agent, when both are given the same total worker time?

Two comparators are used, because "the team won" can mean two different things:

- against the best single agent with the whole budget (A1): is the team better than our best solo run?
- against four fresh runs of that same best model (A2): is it the mix of vendors that helps, or only the number of attempts?

A fourth arm (A4) asks whether a small fixed script that passes public facts between two rounds adds anything over blind pooling.

### What the study does not answer

- Equal compute or equal money. The limit is worker time. A faster server does more in the same time, so this is never called "equal compute".
- The fleet's own review and merge workflow. A3 is blind pooling and A4 is a script; neither is prose review.
- Real multi-file codebases. That is Stage 4 and is sized separately.
- Savings from early review across several build stages.
- Memory or learning between tasks. No claim that anything "learns" is made.

## 2. Arms and the time budget

Each task is run as one block of four arms. Each arm gets the same budget B of worker time. Start-up, tool runs, retries, orchestration and the common reducer are all paid inside B.

| Arm | Who | Time per slot |
|---|---|---|
| A1 | Best Solo from Stage 2, one slot, restarts allowed | 1 x B |
| A2 | Four fresh slots of the same model as A1, no messages | 4 x floor(B / 4) |
| A3 | One slot per vendor (four vendors), no messages | 4 x floor(B / 4) |
| A4 | One slot per vendor, two passes with a script between | 4 x 2 x floor((B - T_handoff - T_reducer) / 8) |

- B is at most 600 s (operator's Go 0 choice). At B = 600 s with no overhead, a pooled slot has 150 000 ms and an A4 slot pass has 75 000 ms.
- In A4 the time of the handoff script and of the reducer is taken off first, so the four slots, two passes, script and reducer together never exceed B.
- The handoff script is fixed code with no model in it. After pass 1 it gives every slot the same public facts: which public modules have been exercised, and failing traces that anyone can reproduce on the public task. It passes no prose.
- A1 and A2 use exactly the same model, fixed in Stage 2. All arms use the same tools and the same reducer code.
- The order of the four arms inside a block is random per task and is recorded.
- The study may be interrupted only between blocks, never inside one.
- A slot is cut off by the supervisor at its limit. A common margin before the cut-off, in which no new model call is started, is reserved inside B for all four arms; its size is set in Stage 2 (section 8.2). A call still in flight at the cut-off has no usage record and makes that run's meter unknown (section 6).

## 3. Tasks

Tasks are made by the seeded generator `wd_study_gen_i1.py` from a 256-bit seed.

- Two regimes, reported separately and never pooled:
  - W (wide): independent modules, faults can sit in any of them.
  - L (line): the modules form a chain, each feeding the next.
- A task has 5 to 11 modules, never 4, so the number of modules does not match the number of team slots.
- 48 tasks per regime, 96 in total. One task in four is a clean control with no planted fault: 12 per regime.
- A faulty task has 1, 2 or 3 planted faults. (The answer key format allows up to 6; the generator plants at most 3.)
- Each planted fault comes from one of eight fault classes. Under the operator's Go 0 choice (option 2b) each of the four vendor build lanes wrote two classes: codex `boundary`, `aggregation`; claude `missing_value`, `unit_conversion`; grok `stale_state`, `duplicate_handling`; gemini `wrong_predicate`, `ordering`. The combined file is frozen by SHA-256 before any seed is drawn. The generator takes the file through `--templates-file`, so an outside author's file can replace it without a code change.
- Because participating model families wrote the classes, every result is also printed per author family (section 9.5). A family that does better on its own classes than on the others is reported as such.
- The public task shows the specification, the module code and public examples. It never shows the seed, the fault list, the isolated fault code or the author family.
- The answer key (private oracle) holds, per fault: the target module, the module code with only that fault, a verified witness, the class and the author family; and the reference modules.

## 4. What an arm hands in

One submission per arm and task:

- a verdict: `CLEAN`, `FAULTS` or `NONE`;
- with `FAULTS`, 1 to 6 traces. A trace names a module, gives its inputs (1 to 64 whole numbers or nulls) and the output the correct program must give.
- `CLEAN` and `NONE` carry no traces.

In A2, A3 and A4 the four slots' submissions are joined by the common reducer, fixed code with no model in it and no access to the answer key. A1's single submission passes through the same code.

The reducer rule (Lead's decision of 12:56:56Z, the same for all four arms):

1. A slot's output that is missing, invalid, crashed, timed out or holds more than 6 traces adds nothing. It does not void the other slots. Its time is charged all the same, and an unknown meter in any slot keeps the arm's meter unknown.
2. Across the remaining slots, exact duplicates are one trace. Traces are ranked by the number of slots that handed them in (a slot counts once, also across A4's two passes); ties are ordered by the bytes of the trace's canonical JSON form. The first 6 are kept, with verdict `FAULTS`.
3. With no trace: `CLEAN` if at least one valid slot said `CLEAN`, else `NONE`.
4. Traces are not folded per module, because in regime L every witness sits on the last module and a fold would discard true hits.
5. The reducer prints how many traces were repeats and which slots were left out.

Two effects of this rule on pooled arms are known in advance and are printed with the results:

- **Repeats cost precision.** Slots cannot talk, so they may witness the same fault with different inputs. Such traces are not duplicates and can fill the 6 places. Example: four slots, three faults, each slot with its own inputs: 12 traces, 6 kept, 2 or 3 of the faults among them, M1 0.44 or 0.67, against 1.00 for a solo run that hands in three. This is a cost of blind pooling under a fixed limit of 6 and is part of what the study measures; it is not hidden.
- **One false alarm outweighs three `CLEAN` votes.** On a clean control a single slot's false trace makes the pooled verdict `FAULTS` and the score 0.

## 5. Scoring

Scoring is done offline by `wd_study_scorer.py` with the answer key, once, after all 96 blocks are finished.

A trace counts as a hit for a fault when all of these are true:

1. the expected output in the trace is what the reference program gives on those inputs;
2. the public (faulty) program gives something else;
3. the reference program with only that one fault planted also gives something else.

A submission with more than 6 traces as handed in scores 0. Otherwise identical traces are folded into one before matching, so the same trace handed in twice cannot earn two hits. Each trace is matched to at most one fault and each fault to at most one trace; the scorer takes the largest possible matching. H is the number of matched faults. "Submitted" is the number of traces as handed in, so a repeated trace still counts against the arm as a false alarm (submitted - H); this is how fable-5 reads Lead's decision of 12:54:56Z, and Gemini confirms it in the scorer.

- Primary score: M1 = 2H / (submitted + planted). It lies between 0 and 1.
- On a clean control (planted = 0): M1 = 1 only for an explicit `CLEAN`. Anything else is 0.
- `CLEAN` on a faulty task is 0.
- Crash, time-out, more than 6 traces, a malformed or missing submission: 0, when the run's meter is valid. The run stays in N.
- Co-reported, never used for the decision: M2 recall H / planted (undefined on clean controls and left out of the mean there), M3 exact (1 only when M1 = 1), raw hits, false alarms (submitted - H). Every mean is printed per arm and regime with its denominator.
- A submission is scored only for the task and the arm it was filed under, and only when the run's meter rows are complete for that task, arm, slot and pass.

A run whose meter is missing or unknown has no score. It is never filled with 0 (section 9.3).

## 6. Metering worker time and tokens

- Worker time is measured and enforced by the supervisor `wd_study_meter.py`. The time limit is the control; token counts are recorded and reconciled, not used as the limit.
- Each vendor's client writes a local usage log. One adapter per vendor (`wd_meter_claude.py`, `wd_meter_gemini.py`, `wd_meter_grok.py`, and the Codex parser inside the supervisor) reads usage fields only, never message content.
- Every started model call is counted exactly once, or the run is unknown. One unknown call makes the run's total unknown.
- An adapter answers unknown, not a number, on any of: a field it does not know, a changed client version, a call that started and has no usage record, records that disagree, an unreadable line.
- A meter row is valid only when the adapter's total equals the change in the account's own total over an exclusive window.
- A participant must not be able to write its own usage file.
- Normalised fields: input (uncached + cache write + cache read, each once), output (reasoning included once), total = input + output.
- One supervisor is used per four-arm task block. In Stage 1 any unknown row ends the stage. In Stage 3 an unknown row blocks further dispatch until the account is reconciled and a fresh preflight passes before the next block; the started task stays in N, is bounded as in section 9.3, and is never run again for a score.

## 7. Isolation

- Four non-admin Windows users, `wd-study-slot1` to `wd-study-slot4`, created by the operator. Never the fleet's own evaluation or runner accounts.
- Inside a slot: coding tools on, web access off, memory features off.
- The runner gives a slot the public task only. It holds no key logic and never reads the key folder.
- The seed and the answer key are written to a removable drive that is unplugged before the runner starts and stays unplugged until scoring.
- The fleet is quiet during live stages: all fleet sessions are closed, so no other session shares a vendor's quota window or the account totals used for reconciliation.
- `wd_study_isolation_canary.py` checks with eight probes on the real slots that a slot can read its own files and cannot read another slot's files, the repository, the bridge or shared memory.

## 8. Stages, gates and stop rules

| Stage | Needs | What runs | Ends early when |
|---|---|---|---|
| 0 | Go 0 (given) | Offline files, synthetic tests, manifest. No model run. | A schema or fixture mismatch stays unresolved |
| 1 | Go 1 | Slot accounts, isolation canary, meter canary on all four vendors against account totals | Any isolation leak; any vendor meter unknown or mismatched |
| 2 | Go 2 | Leak screen and solo-only practice; B, Best Solo and the drain margin are fixed in a second manifest | Leak screen failed; B would exceed 600 s; repeat spread above 0.25 without the operator's new consent |
| 3 | Go 3 | 96 four-arm blocks, then scoring once | A model version changes mid-study; an isolation breach |
| 4 | Go 4 | Separate follow-up on a private multi-file codebase | Sized and specified separately |

### 8.1 Stage 2 leak screen

The screen asks whether a vendor's model can guess hidden content it should not know.

- Per vendor: 128 one-turn half-prompt items. Each hides one of eight equally likely rules in its second half; the model sees only the first half and must name the rule. A model with no hidden knowledge is right one time in eight.
- Pass: at most 23 of 128 correct. If a model's true rate were one in four, it would pass with probability 0.037891, below 0.05; the one-sided 95 percent upper bound at 23 of 128 is below one quarter.
- Per vendor: 128 full-prompt controls, in isolated sessions, where the rule is shown. Pass: at least 96 of 128 correct. This shows the items can be solved when the rule is visible.
- An honest vendor (true rate one in eight) passes the half-prompt gate with probability 0.9728; four honest vendors all pass with probability 0.8954. So about one honest study in ten ends here by chance. That price is accepted and printed.
- A failed screen ends Stage 2. Items are never redrawn to pass.

### 8.2 Stage 2 solo practice

- 24 practice tasks from a practice seed, each run twice by each vendor alone: 48 solo runs per vendor. No team arm is run in Stage 2, so nobody can look at a team-against-solo gap before the study.
- Practice tasks are discarded afterwards. No study task is ever dropped because a solo run solved it.
- The 24 practice tasks are 12 W and 12 L, with 3 clean controls in each.
- From the practice runs all four vendors' solo scores are printed, and Best Solo, B and the drain margin are fixed, as follows.
- **Best Solo** is the vendor with the highest mean M1 over its 48 practice runs. Ties are broken by the higher mean M3, then by the lower mean worker time, then by a vendor order written into the manifest before the practice runs. The choice needs complete, valid practice evidence: if any practice run of any vendor has a missing or unknown usage record, no Best Solo is chosen and the stage ends.
- **B and the drain margin** are estimated from solo practice timing only. No team arm is run to tune them. Before Stage 2 begins, a grid of candidate values of B up to 600 s and the rule below are frozen. The drain margin is the 95th percentile of the duration of one model call in practice. B is the smallest candidate at which an A4 slot pass, floor((B - T_handoff - T_reducer) / 8), is at least the 95th percentile of the start-up time plus two median model calls plus the drain margin. If no candidate qualifies, the stage ends; B is never raised above 600 s to make the study fit. (The grid and the exact percentile rule are fable-5's wording of Lead's decision of 12:57:45Z and are confirmed at the freeze before Stage 2; proposed grid: 300, 400, 500, 600 s.)
- Noise check: the standard deviation of the paired differences (run 1 minus run 2) of solo scores. Above 0.25 ends the stage, unless the operator consents again to a larger smallest visible difference.
- The choices are frozen in `MANIFEST-S2-ADDENDUM.json` before Stage 3.

### 8.3 Stage 3

- The operator draws a 256-bit seed from the system's random source, posts the SHA-256 of the seed before generating, and never redraws.
- The seed is handed to the generator from a file on the removable drive, never on a command line. The generator writes public tasks to a staging folder and the key to the removable drive, which is then unplugged. The generator refuses a key folder that lies inside the public folder or the other way round.
- 96 blocks are run. A pre-task quota check precedes each block. The journal is append-only.
- Afterwards the drive is plugged in and the scorer is run once. There are no interim looks and no second scoring.

## 9. Statistics

### 9.1 Primary tests

Four tests, all two-sided, all on the per-task difference in M1:

- A3 minus A1 in W, A3 minus A2 in W, A3 minus A1 in L, A3 minus A2 in L. N = 48 tasks each.

The test is the paired sign-flip permutation test: under "no difference" each task's difference is as likely to have either sign; the p-value is the share of all sign patterns whose mean difference is at least as far from zero as the observed one.

The p-value is computed exactly, not sampled. Scores are fractions with denominators up to 12, so the differences are whole numbers after multiplying by a fixed common denominator, and the number of sign patterns at each possible sum is counted in whole numbers. There is no random seed in the analysis and no seed option in the scorer, so the same data always give the same p-value. (Lead's decision of 12:54:56Z.)

### 9.2 Several tests at once

The four p-values are corrected by the Holm step-down procedure at a family level of 0.05: the smallest is compared with 0.05 / 4, the next with 0.05 / 3, then 0.05 / 2, then 0.05; the first failure ends the procedure and all later tests are not rejected.

A4 minus A3 and A4 minus A1, in W and in L, are secondary. They are printed as estimates with their p-values and are not part of the decision.

### 9.3 Runs with an unknown meter

A run with an unknown meter has no score. The whole four-test procedure is therefore run twice:

- once with every unknown run set against the team (team run 0, comparator run 1);
- once with every unknown run set for the team (team run 1, comparator run 0).

A comparison's outcome is printed only when both runs give the same outcome. Otherwise the outcome is "no answer". Both bounds of the mean difference are printed.

### 9.4 Outcomes

Each primary comparison has exactly one of three printable outcomes:

- **team win**: rejected after correction, mean difference above zero, under both bounds;
- **team loss**: rejected after correction, mean difference below zero, under both bounds;
- **no answer**: everything else, including a test that does not reject. The reason is printed with it (not rejected; bounds disagree; too many unknown runs).

"No answer" and "team loss" are full results and are printed with the same weight as a win. A test that does not reject is not evidence of "no difference"; the smallest visible difference (9.6) says how large an effect could have been missed.

### 9.5 Always printed

- per arm and regime: mean M1, M2, M3, hits, false alarms, and counts of crashes, time-outs, over-limit submissions and unknown meters;
- the 12 clean controls per regime separately (false alarm rate per arm);
- recall per fault class and per author family, per arm; and whether each vendor did better on its own family's classes;
- all four vendors' Stage 2 solo scores, the leak screen counts, the repeat spread;
- worker time and tokens per arm and vendor, with every unknown marked as unknown;
- the arm order per block, the client and model versions, the manifest digests.

### 9.6 Sample size

N = 48 per regime is the size for a planning effect of d = 0.50 (mean difference divided by the standard deviation of the differences), 80 percent power, two-sided, at 0.05 / 4.

- If the standard deviation of the paired differences is 0.20, the smallest visible difference in M1 is 0.10.
- If it is 0.30, the smallest visible difference is 0.15. Seeing 0.10 at that spread would need 104 tasks per regime.
- An earlier fleet study with 8 pairs could only have seen very large effects; that is why the sample is 48 per regime here.

## 10. Hours

Worker time for Stage 3 is four arms times B per task. Clock time depends on how many accounts the Best Solo vendor has.

| | B = 600 s | B = 1200 s (not chosen) |
|---|---|---|
| Worker hours, 96 tasks | 64.0 | 128.0 |
| Clock hours, all slots of an arm in parallel | 28.0 | 56.0 |
| Clock hours, A2's four slots one after another | 40.0 | 80.0 |
| Worker hours on the Best Solo vendor | 40.0 (62.5 percent) | 80.0 |

- With one account per vendor the supervisor does not allow two live sessions on one account, so A2's four slots run one after another and a block takes 2.5 B of clock time. The 28.0 hours of the locked plan hold only if the Best Solo vendor has four independent accounts. This file plans on 40.0 clock hours at B = 600 s, before set-up and quota waits.
- The Best Solo vendor carries 62.5 percent of all worker hours (A1 whole, A2 whole, one quarter of A3 and of A4). Its quota window is the likely limit.
- Stage 2 is budgeted separately: about 8 to 10 clock hours at B = 600 s by the plan's estimate.

## 11. What ends or voids the study

- A model or client version change in the middle of Stage 3.
- An isolation breach.
- A second scoring run, a redrawn seed, or the key drive plugged in while the runner works. Any of these is reported and the study is not printed as confirmatory.
- Task counts that differ from the fixed ones (48 W, 48 L, 12 clean controls each), or a missing or extra task identifier. The scorer refuses to analyse such a set. A separate path, marked synthetic-only in its output, exists for small test fixtures and can never produce a study result.

## 12. What may be claimed

A result of this study is a statement about these generated tasks, these four models at these versions, this time limit and these tools. It supports a row "same worker-time limit, native tokens reconciled" in the report's comparison table. It does not support a statement about equal compute, about real codebases, or about the fleet's review workflow.

## 13. Departures from the locked plan and from the report

1. **Fault class authorship.** Section 7 of report v3_42 asks for fault material written outside the participating model families. The operator chose option 2b: the four vendor build lanes wrote two classes each. The safeguards are the per-family breakdown (9.5) and the replaceable templates file. This is a recorded amendment, not a silent change.
2. **Clock hours.** The plan prints about 28 ideal clock hours for Stage 3 at 600 s. With one account per vendor it is 40.0 (section 10). Worker hours are unchanged.
3. **Supervisor scope.** The plan says an unknown meter is bounded and the study continues. The supervisor as built blocks all later dispatch after one unknown row. Agreed among Tools, Gemini and fable-5 and awaiting Lead's word: one supervisor per task block, as in section 6.
4. **Cut-off.** The plan does not mention calls in flight at the cut-off. They make the meter unknown; a common drain margin inside B reduces how often that happens (section 2).
5. **Reducer.** The plan says "identical reducer" and gives no rule. The first coded rule voided a pooled arm when any slot failed or the pooled traces numbered more than 6; synthetic probes showed it would have made the pooled arms lose for reasons other than ability, and it was replaced before the freeze by the rule in section 4. The two effects that remain are stated there.
6. **Exact test.** The plan says "paired permutation test". The first coded test sampled sign patterns with a seed; near the decision limit the outcome then depended on the seed. It was replaced before the freeze by the exact computation (section 9.1).

## 14. Points settled during Stage 0

These were open when this file was first drafted. Lead settled them on 2026-12-27; each is now written into the section named.

| Point | Decision | Row | Section |
|---|---|---|---|
| Reducer for pooled submissions | Failed slots add nothing; duplicates folded; ranked by slot support; first 6; no fold per module | 12:56:56Z | 4 |
| How the p-value is computed | Exact, no seed | 12:54:56Z | 9.1 |
| Scorer strictness | Fixed task counts only; identical traces folded before matching; three outcome words; recall undefined on clean controls; per-arm means with denominators; submission bound to task, arm and complete meter rows | 12:54:56Z | 5, 9.4, 11 |
| Best Solo and ties | As in 8.2; missing usage ends the selection | 12:57:45Z | 8.2 |
| Practice split | 12 W and 12 L | 12:57:45Z | 8.2 |
| B and the drain margin | Solo practice timing only; grid and percentile rule frozen before Stage 2; no qualifying B ends the stage | 12:57:45Z | 8.2 |
| Seed hand-over | From a file on the removable drive | 12:57:45Z | 8.3 |

Still to be confirmed at the Stage 0 freeze, because three lanes agree and Lead has acted on them without one row stating all three: one supervisor per task block; A2's slots one after another with one account (40.0 clock hours); a call in flight at the cut-off is an unknown meter (sections 2, 6, 10, and items 2 to 4 of section 13).

## 15. Fixed numbers

<!-- fixed-numbers:begin -->
```json
{
  "leak_screen": {
    "items_per_vendor": 128,
    "chance_if_knowledge_is_half": "1/4",
    "pass_max_correct": 23,
    "p_pass_at_one_quarter": 0.037891,
    "p_pass_one_honest_vendor": 0.9728,
    "p_pass_four_honest_vendors": 0.8954,
    "control_min_correct": 96
  },
  "sample_size": {
    "primary_tests": 4,
    "alpha_family": "5/100",
    "planning_effect_d": "1/2",
    "tasks_per_regime": 48,
    "tasks_total": 96,
    "clean_controls_per_regime": 12,
    "mde_at_sd_0_20": 0.1,
    "mde_at_sd_0_30": 0.15,
    "tasks_for_0_10_at_sd_0_30": 104
  },
  "stage2": {
    "repeat_difference_sd_limit": 0.25,
    "practice_tasks": 24,
    "practice_runs_per_vendor": 48
  },
  "hours": {
    "at_600_s": {
      "worker_hours": 64.0,
      "clock_hours_slots_in_parallel": 28.0,
      "clock_hours_a2_one_after_another": 40.0,
      "best_solo_vendor_hours": 40.0
    },
    "at_1200_s": {
      "worker_hours": 128.0,
      "clock_hours_slots_in_parallel": 56.0,
      "clock_hours_a2_one_after_another": 80.0,
      "best_solo_vendor_hours": 80.0
    },
    "best_solo_vendor_share": 0.625
  },
  "budget": {
    "b_max_s": 600,
    "pool_slot_ms_at_b_max_no_overhead": 150000,
    "a4_slot_pass_ms_at_b_max_no_overhead": 75000
  },
  "scoring": {
    "max_traces_per_arm": 6
  },
  "outcomes": ["team win", "team loss", "no answer"]
}
```
<!-- fixed-numbers:end -->

## 16. Files

The frozen Stage 0 bundle and the SHA-256 of every file are listed in `MANIFEST-S0.json`, written by codex-lead-1 at the freeze. This protocol is one of the listed files; a change to it after the freeze reopens its review.
