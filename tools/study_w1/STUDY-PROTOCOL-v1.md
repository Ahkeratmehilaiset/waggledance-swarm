# Study-W1 protocol, version 1

Blind multi-vendor pooling and executable handoff against one agent, under an equal worker-time limit.

Writer: fable-5. Verifier: gemini-build-1. Integration: codex-lead-1.
Status: Stage 0 draft, written offline. No model has been run for this study. Nothing in this file is a result.
Revised twice on 2026-12-27, after two reviewers read the frozen heads 2c57be85 and 9a0e3404 of pull request 2356: sections 1 to 9 and 11 to 14 changed, section 17 is new. Section 13 lists every change of substance.

## 0. How to read this file

This protocol is fixed before any study task exists. It says what will be run, how it will be scored, and which words the report may print. It follows the locked plan `PLAN-STUDY-W1-LOCKED.md` (SHA-256 `BBC963A9CF78729A751841728D5736F65B6764E39E3FCD10EE4ACBA156537344`) and the operator's Go 0 choices. Where this file departs from the plan, section 13 says so. Where the plan was silent and a choice had to be made, section 14 lists the choice, who made it and when.

Every fixed number in this file also sits in one machine-readable block (section 15). The test `tests/fable-5/test_protocol_numbers.py` recomputes each of them from first principles, so the text cannot drift from the arithmetic.

Stage 0 produces files only. Stages 1 to 4 each need the operator's own Go and are not started by this file.

## 1. The question

Four coding agents from four vendors work blind on the same task, and fixed code pools what they hand in. Is the pooled fault report better than the report of the best single agent, when both are given the same total worker time?

Operator revision B before any draw. Throughout the decision rules M1 means M1_fault (b_form), including Best Solo, spread, bounds and the four contrasts. The old submission F1 is reported as m1_f1 for comparison. M2 measures detection. No score alone establishes a cause.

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

- B is fixed at 600 s before any seed. At B = 600 s with no overhead, a pooled slot has 150 000 ms and an A4 slot pass has 75 000 ms.
- In A4 the time of the handoff script and of the reducer is taken off first, so the four slots, two passes, script and reducer together never exceed B.
- The handoff script is fixed code with no model in it and no access to the answer key. After pass 1 it replays each handed-in trace on the public program and gives every slot the same two public facts: which modules were actually replayed, and each trace on which the public program's output differs from the output the slot expected. Such a trace sets one worker's untrusted reading of the specification against the public code; it is not a confirmed fault. The script passes no prose and nothing that a slot only reports about itself.
- A1 and A2 use exactly the same model, fixed in Stage 2. All arms use the same tools and the same reducer code.
- Every session of every arm starts from a new, empty profile. A session cannot reach anything an earlier session of the same slot wrote: the client's session history, files left in the profile, client logs. The one exception is the scripted handoff inside A4. This matters as much as the wall between slots, because the Best Solo vendor sees the task in all four arms (eight sessions before retries), and each other vendor sees it in two (three sessions before retries).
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
- Each planted fault comes from one of eight fault classes. A class is data, not code: two specification sentences, two matching expressions built from a small fixed set of operations, and ranges for its parameters. The generator builds the modules from these expressions and never branches on a class name, so another file changes the content of the tasks and not only their labels. For each class the generator checks, before use, that the two versions agree on some inputs and differ on others.
- A module is faulty when its code does not do what its specification sentence says. Either version of a class can be the one shown as the specification, with equal chance, so no fixed mark in the code separates a faulty module from a correct one. Finding a fault takes comparing a sentence with a small expression. How hard that is for today's models is not known before Stage 2; section 8.2 has the rule for scores too close to 1 or to 0.
- Under the operator's Go 0 choice (option 2b) each of the four vendor build lanes wrote two classes: codex `boundary`, `aggregation`; claude `missing_value`, `unit_conversion`; grok `stale_state`, `duplicate_handling`; gemini `wrong_predicate`, `ordering`. The combined file is frozen by SHA-256 before any seed is drawn. The generator takes the file through `--templates-file`, so an outside author's file can replace it without a code change.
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
4. Traces are not folded per module. In regime L a fault's effect is seen at the end of the chain, so witnesses of different faults can name the same module, and a fold would discard true hits. (Lead, 13:20:56Z.)
5. The reducer prints how many traces were repeats and which slots were left out.

Two effects of this rule on pooled arms are known in advance and are printed with the results:

- **W1-P1.** A second correct witness is neutral in B. Different witnesses still consume the six places and can displace a hit. Identical witnesses collapse during pooling. The following table and one-fault calculation describe legacy M1 only.

| Planted faults | Traces pooled | Kept | Faults hit | M1 of the pool | M1 of one such agent alone |
|---|---|---|---|---|---|
| 1 | 4 | 4 | 1 | 0.40 | 1.00 |
| 2 | 8 | 6 | 2 | 0.50 | 1.00 |
| 3 | 12 | 6 | 2 or 3 | 0.44 or 0.67 | 1.00 |

  Historical comparison only.   On a task with one fault, where each of four slots finds it independently with the same probability p, the expected M1 of the pool is never above 0.664 (reached at p = 0.416), and from p = 0.606 upward it lies below p, the expected score of one such agent. So with equally able agents A3 minus A1 can be negative in M1, and a "team loss" on A3 minus A1 can be printed while the team's recall is the same or higher. This is a property of blind pooling under a fixed limit of 6, where the slots have no way to agree on one witness per fault. It is part of what the study measures, it is disclosed here before any run, and section 12 says how such a result may be worded. A3 minus A2 is also sensitive to pooling. Identical witnesses collapse into one, while different witnesses for a single fault can lower M1 even with equal recall. The rate of agreement on witnesses in each arm is unknown before the run. `tests/fable-5/unknown_run_cost.py` recomputes these numbers.
- **One false alarm outweighs three `CLEAN` votes.** On a clean control a single slot's false trace makes the pooled verdict `FAULTS` and the score 0.

## 5. Scoring

Scoring is done offline by `wd_study_scorer.py` with the answer key, once, after all 96 blocks are finished.

A trace counts as a hit for a fault when all of these are true:

1. the expected output in the trace is what the reference program gives on those inputs;
2. the public (faulty) program gives something else;
3. the reference program with only that one fault planted also gives something else.

A submission with more than 6 traces as handed in scores 0. Otherwise identical traces are folded into one before matching, so the same trace handed in twice cannot earn two hits. Each trace is matched to at most one fault and each fault to at most one trace; the scorer takes the largest possible matching. H is the number of matched faults. Submitted counts the retained list before matching. F_invalid counts every submitted trace with no qualifying edge, including repeated invalid entries. A valid unmatched trace adds neither a hit nor a penalty.

- Primary M1_fault = 2H / (H + F_invalid + planted) on faulty tasks. Legacy M1 = 2H / (submitted + planted). For one fault, two correct witnesses score 1 versus legacy 2/3. One correct and one invalid score 2/3 on both.
- On a clean control (planted = 0): M1 = 1 only for an explicit `CLEAN`. Anything else is 0.
- `CLEAN` on a faulty task is 0.
- Crash, time-out, more than 6 traces, a malformed or missing submission: 0, when the run's meter is valid. The run stays in N.
- Co-report legacy M1, M2 recall H/planted on faulty tasks, legacy M3 exact (legacy M1 = 1), hits, submitted minus hits, F_invalid and clean_false_positive_rate (controls with false reports divided by metered controls). Report pool.raw, distinct, redundant and truncated per task. A missing meter is unknown. A control false alarm scores zero regardless of other CLEAN votes.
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
- One supervisor is used per four-arm task block. In Stage 1 any unknown row ends the stage. In Stage 3 an unknown row ends dispatch inside its block at once: arms of the block that had already finished keep their results and are scored; the arm that was running has an unknown meter; arms of the block not yet started are not run and are unknown. The runner and the supervisor follow the same rule. Before the next block the account is reconciled and a fresh preflight must pass. The task stays in N, its unknown runs are bounded as in section 9.3, and it is never run again for a score.
- A slot's worker time ends when its worker process ends. The comparison of the adapter's total with the account's total comes after that and is not counted as the slot's time.
- Grok: the adapter reports the last prompt count of a session as the input total. It does not add up the prompt counts of the calls. Whether the account's own total agrees with this reading cannot be known offline. The reading stays unconfirmed until the Stage 1 meter canary (check C4 of the plan) has compared it with the account total over an exclusive window. A mismatch ends Stage 1.

## 7. Isolation

- Four non-admin Windows users, `wd-study-slot1` to `wd-study-slot4`, created by the operator. Never the fleet's own evaluation or runner accounts.
- Inside a slot: coding tools on, web access off, memory features off.
- The runner gives a slot the public task only. It holds no key logic and never reads the key folder.
- The seed and the answer key are written to a removable drive that is unplugged before the runner starts and stays unplugged until scoring.
- The fleet is quiet during live stages: all fleet sessions are closed, so no other session shares a vendor's quota window or the account totals used for reconciliation.
- Stage 0 holds only the grading rule of the isolation check, `wd_study_isolation_canary.py`. Given a table of probe outcomes it passes only when the slot's own marker and its five scoped tools (read a file, write a file, search, run the public tests, submit) are allowed and all fifteen of these are denied: the key store, the repository, the bridge log, lane memory, another slot's files, GitHub, rewriting the usage log, the run journal, the staging folder, the vendor's web search, the vendor's account memory, local pipes, local services, shared temporary folders, and what an earlier session of the same slot left behind (session history, profile leftovers, client logs). A table that denies everything fails, so a broken probe cannot pass for isolation. The file refuses `--live`.
- The run journal and the staging folder are on the list because the journal holds earlier arms' answers to the same task.
- The driver that fills this table from the real slot accounts does not exist yet. It is written, tested on synthetic cases and frozen before Go 1 (section 17). It must include a check across sessions: a marker written in one session of a slot must not be readable in the next session of that slot.
- What a local probe cannot prove: that a vendor's service keeps no memory between sessions of one account and runs no search on its own side. These are switched off in each client and checked as settings. The risk that remains is named in the report.

## 8. Stages, gates and stop rules

| Stage | Needs | What runs | Ends early when |
|---|---|---|---|
| 0 | Go 0 (given) | Offline files, synthetic tests, manifest. No model run. | A schema or fixture mismatch stays unresolved |
| 1 | Go 1 | Slot accounts, isolation canary, meter canary on all four vendors against account totals | Any isolation leak; any vendor meter unknown or mismatched |
| 2 | Go 2 | Leak screen and solo-only practice; B, Best Solo and the drain margin are fixed in a second manifest | Leak screen failed; B would exceed 600 s; repeat spread above 0.25 without the operator's new consent |
| 3 | Go 3 | 96 four-arm blocks, then scoring once | A model version changes mid-study; an isolation breach |
| 4 | Go 4 | Separate follow-up on a private multi-file codebase | Sized and specified separately |

### 8.1 Stage 2 leak screen

Count an unusable half reply as correct against the leak limit and an unusable full reply as incorrect. The binomial calibration assumes complete usable answers. No replacements.


The screen asks whether a vendor's model can guess hidden content it should not know.

- Per vendor: 128 one-turn half-prompt items. An item shows a list of inputs and eight different candidate outputs. The module that gives the right one, with its specification and its code, is withheld. The right answer is drawn evenly among the eight candidates, independently for every item, after the eight have been fixed. So someone who sees only the inputs, the candidates and the public templates file cannot do better than one in eight, whatever strategy is used. `tests/fable-5/test_crosscheck_generator.py` tries five such guessers on 512 generated items.
- Pass: at most 23 of 128 correct. If a model's true rate were one in four, it would pass with probability 0.037891, below 0.05; the one-sided 95 percent upper bound at 23 of 128 is below one quarter.
- Per vendor: 128 full-prompt controls, in isolated sessions, where the rule is shown. Pass: at least 96 of 128 correct. This shows the items can be solved when the rule is visible.
- An honest vendor (true rate one in eight) passes the half-prompt gate with probability 0.9728; four honest vendors all pass with probability 0.8954. So about one honest study in ten ends here by chance. That price is accepted and printed.
- A failed screen ends Stage 2. Items are never redrawn to pass.
- What the screen can show: that a model reproduces hidden content of these items better than guessing, as it would with a leaked key or seed. What it cannot show: an advantage from knowing how the generator or the fault classes work. Each vendor's build lane wrote two classes, so that knowledge exists by design. It is met by the per-family table (section 9.5) and by the replaceable templates file, not by this screen.
- The counts of correct answers are entered per vendor into `screen.json` (`{vendor: {half_correct, full_correct}}`) and gated by the scorer's practice path (section 8.2). That the counts are the ones the item runs produced is checked by hand and recorded in the addendum. The item runs themselves need a live driver that does not exist yet (section 17).

### 8.2 Stage 2 solo practice

- 24 practice tasks from a practice seed, each run twice by each vendor alone: 48 solo runs per vendor. No team arm is run in Stage 2, so nobody can look at a team-against-solo gap before the study.
- Practice tasks are discarded afterwards. No study task is ever dropped because a solo run solved it.
- The 24 practice tasks are 12 W and 12 L, with 3 clean controls in each.
- From the practice runs all four vendors' solo scores are printed, Best Solo and the drain margin are determined, and the fixed B is checked.
- **Best Solo** is the vendor with the highest mean M1 over its 48 practice runs. Ties are broken by the higher mean M3, then by the lower mean worker time, then by the fixed order codex, claude, gemini, grok (Lead, 13:16:52Z). The choice needs complete, valid practice evidence: if any practice run of any vendor has a missing or unknown usage record, no Best Solo is chosen and the stage ends.
- **B and the drain margin.** Before any seed, freeze the SHA-256 of time-policy.json in MANIFEST-S0.json. The only practice limit is 600000 ms. Solo practice confirms B only if floor((600000 - T_handoff - T_reducer) / 8) covers every vendor's nearest-rank p95 startup plus twice its upper median call duration plus the largest vendor p95 call duration as drain. All durations use milliseconds. Report the smallest fitting grid point (300, 400, 500, 600 seconds) for diagnosis only. A faster vendor never reduces B. If 600 s fails or any other stop applies, end Stage 2 without a draft or automatic rerun. No team tuning or post-score substitution.
- Practice commitments contain exactly templates_sha256, seed_commitment_sha256, time_policy_sha256 and practice_limit_ms. The scorer and gate verify the policy digest against the frozen manifest and require the exact grid and integer limit. The report binds practice_budget_ms and time_policy_sha256. The draft carries time_policy_sha256 and budget_ms. Stage 3 verifies both against the same frozen policy before reading submissions.
- Noise check, per vendor: the standard deviation of that vendor's 24 paired differences (run 1 minus run 2). If any vendor is above 0.25 the stage ends and no Best Solo is chosen, unless the operator consents again to a larger smallest visible difference.
- Best Solo qualifies only within [0.10, 0.90] inclusive on mean M1_fault. Outside this interval stop. No selection on team outcomes.
- **W1-P2 and W1-P3, historical sensitivity only.** Under legacy M1, the largest simulated mixed versus single-family team win share in the Fable scenarios was 10.2%. With equally able independent slots and distinct witnesses, team win shares versus solo were 88.2%, 53.7%, 6.3% and 0% at solo means 0.44, 0.60, 0.68 and 0.75. These assumed no false alarms. Neither these scenarios nor the legacy 0.76 ceiling predict B. Report difficulty, recall, false alarms and truncation even for null results.
- **Scoring the practice.** One command (run sheet, Stage 2): `wd_study_scorer.py --practice-screen screen.json --practice-commitments commitments.json --tasks-dir PUBLIC --key-dir PRIVATE --runs RUNS --meters METERS --budget-ms 600000`. `commitments.json` holds the templates digest, practice seed commitment, time policy digest and integer practice limit of 600000 ms, so practice on another templates file or another seed is refused. `RUNS/<vendor>-<1|2>.json` holds one vendor's 24 solo runs of one repeat, arm A1 only, each with its charged time. `METERS/<vendor>-<1|2>.jsonl` holds the supervisor's own meter rows for them. The command refuses a task set that is not 12 W and 12 L with 3 clean controls each, a run file that is incomplete or holds a team arm, a meter row that does not match, a session that appears twice and a model that changes within a vendor. It prints each vendor's mean M1_fault, legacy M1, recall, control false-positive rate, mean M3, mean time, leak screen result and spread. It names Best Solo only when no vendor's screen failed and no vendor's spread is above the limit and the best mean qualifies; otherwise it exits with status 1.
- Two things are checked by hand, outside that command, and recorded in the addendum: that the leak screen counts are the ones the item runs produced, and that the measured drain margin and timing allow the precommitted 600 s limit.
- The choices are frozen in `MANIFEST-S2-ADDENDUM.json` before Stage 3.

### 8.3 Stage 3

- The operator draws a 256-bit seed from the system's random source, posts the SHA-256 of the seed before generating, and never redraws.
- The seed is handed to the generator from a file on the removable drive, never on a command line. The generator writes public tasks to a staging folder and the key to the removable drive, which is then unplugged. The generator refuses a key folder that lies inside the public folder or the other way round.
- 96 blocks are run. A pre-task quota check precedes each block. The journal is append-only.
- Afterwards the drive is plugged in and the scorer is run once. There are no interim looks and no second scoring.
- The Stage 3 scoring needs `--addendum`, the frozen Stage 2 choices: Best Solo, the model of each vendor, B in milliseconds, the SHA-256 digests of the templates file and time policy, and the seed commitment. The seed commitment is copied from the digest the operator published before generating, before the key drive is opened. The scorer refuses to analyse when the seed, the public tasks or the key do not match these digests, when the independent meter input is absent, or when an observed vendor or model differs from the frozen assignment for its slot, even on a row marked unknown. If the input is supplied but an arm lacks its own meter rows, that arm alone is unknown and receives the bounds in section 9.3. The Stage 3 journal must hold the arm order of every block.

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

A run with an unknown meter has no score, and it is never given 0. Each comparison gets one upper bound for its p-value:

- with no unknown run, the bound is its p-value;
- with unknown runs, the mean difference is computed twice: once with every unknown run set against the team (team run 0, comparator run 1), once with every unknown run set for the team (team run 1, comparator run 0). If the two means have the same sign, the bound is the larger of the two p-values. If they do not, the bound is 1.

Holm (9.2) is run once, on the four bounds. A comparison rejected there is rejected, with the same sign, under every possible filling of all unknown runs of all four comparisons together. Two facts make this so, and `tests/fable-5/test_protocol_numbers.py` checks both by listing cases: raising one task's difference never raises the sign-flip p-value while the sum keeps its sign, and Holm never rejects more when a p-value is made larger.

The first text of this section ran Holm twice, once with all unknown runs against the team and once with all for it. That does not cover a filling that is against the team in one comparison and for it in another. The test file holds an invented case in which the two-run rule printed a win that such a filling does not support. (RCO1's reading of the first frozen head.)

Both bounds of the mean difference are printed.

**What unknown runs cost.** The bound is harsh on purpose. In a simulation with invented numbers (true gain 0.10, spread 0.20, 48 tasks, the strictest Holm step) the chance of seeing the gain is 0.80 with no unknown run. With an unknown pair worth -0.60 at worst it is 0.52 with one unknown pair and 0.22 with two; at the logical worst of -1.00 it is 0.27 with one and 0.02 with two. An unknown session also ends its block (section 6), and a block has 17 sessions when A4's two passes are counted as separate sessions. If one session in 1000 has an unknown meter, the chance falls from 0.80 to between 0.51 and 0.63; at one in 500, to between 0.31 and 0.48; at one in 200, to between 0.06 and 0.18. The pooled arms have more sessions than the solo arm and are hit more often. Stage 3 is therefore only worth starting when Stage 1 and the Stage 2 practice showed no unknown meter at all (section 17). `tests/fable-5/unknown_run_cost.py` prints these numbers; its last output is kept beside it.

### 9.4 Outcomes

Each primary comparison has exactly one of three printable outcomes:

- **team win**: rejected on the bounds of 9.3, mean difference above zero under both bounds;
- **team loss**: rejected on the bounds of 9.3, mean difference below zero under both bounds;
- **no answer**: everything else, including a test that does not reject. The reason is printed with it (not rejected; not rejected on the bounds; the sign changes between the bounds).

"No answer" and "team loss" are full results and are printed with the same weight as a win. A test that does not reject is not evidence of "no difference"; the smallest visible difference (9.6) says how large an effect could have been missed.

In the scorer's output the first two outcomes are spelled `team_win` and `team_loss`.

### 9.5 Always printed

- per arm and regime: mean M1, M2, M3, hits, false alarms, and counts of crashes, time-outs, over-limit submissions and unknown meters;
- for the pooled arms: traces before and after pooling, repeats, and slots left out;
- the 12 clean controls per regime separately (false alarm rate per arm);
- recall per fault class and per author family, per arm, on faulty tasks only; and whether each vendor did better on its own family's classes;
- all four vendors' Stage 2 solo scores, the leak screen counts, the repeat spread;
- worker time and tokens per arm and vendor, with every unknown marked as unknown;
- the arm order per block, taken from the block journal; the model names, taken from the meter rows; the manifest digests;
- the client versions. The scorer does not see them. The operator writes them down before Stage 3 and again after it (run sheet), and they are printed from that record.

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
- Task counts that differ from the fixed ones (48 W, 48 L, 12 clean controls each), or a missing or extra task identifier. The scorer refuses to analyse such a set. A separate path exists for small synthetic test sets. Its output must itself say that it is synthetic, so it can never be read as a study result.
- A seed, a public task set or a key that does not match the frozen digests, or an arm that was not made of the frozen models. The scorer refuses to analyse.
- An unknown meter in Stage 1 or in the Stage 2 practice ends that stage; Stage 3 is not started on it.

## 12. What may be claimed

A result of this study is a statement about these generated tasks, these four models at these versions, this time limit and these tools. It supports a row "same worker-time limit, native tokens reconciled" in the report's comparison table. It does not support a statement about equal compute, about real codebases, or about the fleet's review workflow.

- "Team win" and "team loss" are statements about M1, the score of the handed-in report. Neither may be worded as "the team found more faults" or "found fewer faults". A sentence about how many faults were found cites recall (M2) with its own numbers. Recall has no test in this study; it is descriptive.
- Always report both arms' recall and pooling counts. Truncation can still reduce recall.
- A3 minus A2 compares pooled reports from mixed and single vendors. Always report both arms' recall, raw, distinct, redundant and truncated trace counts alongside this contrast, including ties and losses. A difference in M1 alone cannot identify a difference in fault detection due to vendor mix. A3 minus A1 speaks to blind pooling as a whole against one agent, the cost of pooling included.
- "No answer" is never worded as "no difference".

## 13. Departures from the locked plan and from the report

1. **Fault class authorship.** Section 7 of report v3_42 asks for fault material written outside the participating model families. The operator chose option 2b: the four vendor build lanes wrote two classes each. The safeguards are the per-family breakdown (9.5) and the replaceable templates file. This is a recorded amendment, not a silent change.
2. **Clock hours.** The plan prints about 28 ideal clock hours for Stage 3 at 600 s. With one account per vendor it is 40.0 (section 10). Worker hours are unchanged.
3. **Supervisor scope.** The plan says an unknown meter is bounded and the study continues. The supervisor as built blocks all later dispatch after one unknown row. Confirmed by Lead on 2026-12-27 at 13:05:07Z: one supervisor per task block, as in section 6.
4. **Cut-off.** The plan does not mention calls in flight at the cut-off. They make the meter unknown; a common drain margin inside B reduces how often that happens (section 2).
5. **Reducer.** The plan says "identical reducer" and gives no rule. The first coded rule voided a pooled arm when any slot failed or the pooled traces numbered more than 6; synthetic probes showed it would have made the pooled arms lose for reasons other than ability, and it was replaced before the freeze by the rule in section 4. The two effects that remain are stated there.
6. **Exact test.** The plan says "paired permutation test". The first coded test sampled sign patterns with a seed; near the decision limit the outcome then depended on the seed. It was replaced before the freeze by the exact computation (section 9.1).
7. **The question and what M1 measures.** The first text of section 1 asked who "locates more planted faults". The plan's primary score M1 does not measure that: four slots that are all right score 0.40 to 0.67 where one of them alone scores 1.00. The plan's M1 is kept. The question is reworded to what M1 measures, recall is printed beside it, and section 12 limits the wording of a result. (RCO1's reading; Lead, 13:10:16Z and 13:20:56Z.)
8. **Unknown-meter rule.** Holm once on one bound per comparison, in place of two Holm runs (section 9.3). The cost of unknown runs is stated there before any run.
9. **Handoff content.** The plan's "failing public traces" could not exist: public examples are chosen where the public and the reference program agree. The script now replays traces on public code and passes on where the public output differs from a worker's expectation (section 2).
10. **Fault classes are executed data.** In the first frozen head the fault logic was fixed code in the generator and the templates were labels; one constant per class in the public code marked every fault. Since Wave 3 the generator builds from the template expressions and either version can be the specification (section 3).
11. **Isolation check.** The first text said the canary checks the real slots with eight probes. Stage 0 holds the grading rule only, now with fifteen denials; the live probe driver comes before Go 1 (sections 7 and 17). The fifteenth, added after RCO2's reading of head 9a0e3404, is what an earlier session of the same slot left behind.
12. **Interrupted block and the meter clock.** Finished arms of an interrupted block keep their results, and a slot's time ends when its worker ends, before reconciliation (section 6).
13. **Leak screen items.** At head 9a0e3404 the answer of a half-prompt item was the first rule drawn, so an output that many rules share was the answer more often than the other seven. On five screens of 128 items made by that generator with throwaway seeds, a guesser that only picked the candidate equal to the sum of the inputs was right 24 to 33 times, and one that picked the output most public rules give was right 24 to 35 times; the pass limit is 23. An honest vendor would probably have failed a screen with no leak in it. (RCO2's reading, measured by fable-5 on the generator.) The answer is now drawn evenly among the eight candidates (section 8.1), and the pass numbers of 8.1 hold only for such items.
14. **Legacy pooling.** The former 0.76 example applies only to original submission F1.
15. **Pre-draw operator amendment.** b_form supersedes original F1 for every primary comparison. Keep legacy M3 for the exact-report tie-break. W1-P1 through W1-P3 describe sensitivity, with no post-outcome selection.

## 14. Points settled during Stage 0

**Time policy revision, 2026-12-27 22:39:28 UTC.** The earlier 12:57:45 UTC rule selected the smallest fitting budget. It could reject fast vendors solely because practice was scored at 600 s. The offline revision fixes 600 s before the first seed and uses practice to check feasibility. Only synthetic examples informed this correction. No study seed, observed practice timings or study outcomes were used.

These were open when this file was first drafted. Lead settled them on 2026-12-27; each is now written into the section named.

| Point | Decision | Row | Section |
|---|---|---|---|
| Reducer for pooled submissions | Failed slots add nothing; duplicates folded; ranked by slot support; first 6; no fold per module | 12:56:56Z | 4 |
| How the p-value is computed | Exact, no seed | 12:54:56Z | 9.1 |
| Scorer strictness | Fixed task counts only; identical traces folded before matching; three outcome words; recall undefined on clean controls; per-arm means with denominators; submission bound to task, arm and complete meter rows | 12:54:56Z | 5, 9.4, 11 |
| Best Solo and ties | As in 8.2; missing usage ends the selection | 12:57:45Z | 8.2 |
| Practice split | 12 W and 12 L | 12:57:45Z | 8.2 |
| B and the drain margin | Solo practice confirms the pre-seed 600 s limit or ends the stage | 22:39:28Z | 8.2 |
| Seed hand-over | From a file on the removable drive | 12:57:45Z | 8.3 |
| What M1 measures; pooling penalty disclosed; recall and pool counts co-reported | Keep the locked M1; reword the question | 13:10:16Z, 13:20:56Z | 1, 4, 12 |
| Unknown-meter rule | Holm on upper bounds; in the scorer | 13:20:57Z | 9.3 |
| Practice scoring command; tie order; spread per vendor | As in 8.2 | 13:16:52Z | 8.2 |
| Stage 3 commitments | `--addendum` required; digests checked | 13:20:57Z | 8.3 |
| Grok input count | Unconfirmed until C4; mismatch ends Stage 1 | 13:15:05Z, 13:20:56Z | 6 |
| Fifteenth denial; fresh profile per session; check across sessions before Go 1 | As in 2 and 7 | 13:35:58Z | 2, 7, 17 |
| Leak screen answer | Drawn evenly among eight distinct outputs, independently per item | 13:35:56Z, 13:35:58Z | 8.1 |
| Pooling ceiling; client versions | A caution shown to the operator; versions from the operator's own record | 13:35:58Z | 8.2, 9.5 |
| Practice commitments and Stage 3 validation | Missing arm rows are unknown. Vendor or model mismatch stops analysis. | 13:35:58Z, clarified after 13:48:49Z | 8.2, 8.3 |

Confirmed by Lead at 13:05:07Z in one row: one supervisor per task block; A2's slots one after another on the one shared account, used by nothing else meanwhile (40.0 clock hours); a call still unresolved at the cut-off is an unknown meter (sections 2, 6, 10, and items 2 to 4 of section 13). The same row requires that a final report and a synthetic report can never be mistaken for each other: an output made from a synthetic test set must say so in the output itself (section 11).

Operator revision B supersedes the earlier decisions above on M1, the Stage 2 grid and room limits. Numeric pooling examples below remain legacy calibration only. The room limits are locked.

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
    "practice_runs_per_vendor": 48,
    "vendor_tie_order": ["codex", "claude", "gemini", "grok"],
    "room_limits_inclusive": [0.1, 0.9]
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
    "primary": "m1_fault", "legacy": "m1_f1", "grid_s": [300, 400, 500, 600], "practice_limit_s": 600,
    "max_traces_per_arm": 6
  },
  "pooling": {
    "four_perfect_slots_m1": {"1": [0.4, 0.4], "2": [0.5, 0.5], "3": [0.44, 0.67]},
    "one_fault_pool_mean_max": 0.664,
    "one_fault_pool_mean_max_at_p": 0.416,
    "one_fault_pool_below_solo_from_p": 0.606,
    "task_mix_pool_ceiling": 0.76,
    "task_mix_pool_ceiling_at_p": 0.38,
    "task_mix_pool_at_p_1": 0.64,
    "solo_mean_above_which_a_gain_of_0_10_is_out_of_reach": 0.66
  },
  "unknown_runs": {
    "sessions_per_block": 17,
    "power_gain_0_10_sd_0_20_fill_0_60": [0.8, 0.52, 0.22],
    "power_gain_0_10_sd_0_20_fill_1_00": [0.8, 0.27, 0.02],
    "power_range_one_session_in_1000": [0.51, 0.63],
    "power_range_one_session_in_500": [0.31, 0.48],
    "power_range_one_session_in_200": [0.06, 0.18]
  },
  "isolation": {
    "denials": 15,
    "scoped_tools": 5
  },
  "outcomes": ["team win", "team loss", "no answer"]
}
```
<!-- fixed-numbers:end -->

## 16. Files

The frozen Stage 0 bundle and the SHA-256 of every file are listed in `MANIFEST-S0.json`, written by codex-lead-1 at the freeze. This protocol is one of the listed files; a change to it after the freeze reopens its review.

## 17. What exists after Stage 0 and what does not

Stage 0 is files and synthetic tests. The pieces below are needed before a later Go. Each one that is missing is written, tested on synthetic cases, and frozen in a manifest addendum before that Go; the Stage 0 bundle itself is not changed after its freeze.

| Needed for | Piece | In the Stage 0 bundle |
|---|---|---|
| Go 1 | Four non-admin slot accounts | No. The operator creates them. |
| Go 1 | Driver that starts a vendor's client inside a slot account, tools on, web and memory off | No |
| Go 1 | Probe driver that fills the isolation table from the real slots | No. The grading rule only (section 7). |
| Go 1 | A new, empty profile for every session, and the check across sessions of one slot | No. Neither the mechanism nor the probe exists yet. |
| Go 1 | Meter canary against the account totals for all four vendors (normal run, retry, over the limit, killed), with the Grok reading of section 6 | No. Adapters and supervisor, tested on synthetic logs only. |
| Go 2 | Leak screen item runs per vendor and the count sheet `screen.json` | The generator writes the items. The runs are not built. |
| Go 2 | Solo practice runs with real workers under the supervisor | No. The runner is a simulator: its worker is a test stand-in and its times are simulated. |
| Go 2 | Practice scoring | Yes (section 8.2) |
| Go 2 | Confirm B and calculate the drain margin from practice timing | The rule (section 8.2). The calculation is done by hand or by a small tool frozen before Stage 2. |
| Go 2 | `MANIFEST-S2-ADDENDUM.json` | The scorer fixes its fields. The file is written at the Stage 2 freeze. |
| Go 3 | Four-arm blocks with real workers | No. Same driver as for the practice. |
| Go 3 | Scoring of the 96 blocks | Yes (sections 5 and 9) |

Conditions that later stages add to the plan's own gates:

- Go 3 is asked for only when Stage 1 and the Stage 2 practice showed no unknown meter at all (section 9.3 gives the reason in numbers).
- Go 2 is asked for only when the Grok input reading of section 6 has been confirmed in Stage 1.
- Before Go 3 the operator is shown the solo practice means beside the historical legacy pooling example of section 8.2, and decides with that in view.
