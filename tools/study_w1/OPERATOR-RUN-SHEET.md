# Study-W1 operator run sheet, version 1

Writer: fable-5. Verifier: gemini-build-1. Integration: codex-lead-1.
Goes with `STUDY-PROTOCOL-v1.md`. Where the two differ, the protocol governs.

## 0. What this sheet is

This is the list of things only the operator does, in order, for Stages 1 to 3 of Study-W1. Stage 0 (the offline build) needs nothing from the operator.

- Nothing on this sheet is started by Stage 0. Each stage needs the operator's own Go.
- Agents do not create Windows accounts, do not change access rights, do not sign in to any vendor, do not draw the seed, do not handle the removable drive and do not run the scorer. Those are the operator's acts.
- The paid cost is 0 EUR. The price is quota and clock hours (section 7).

**State of the commands.** The generator and the scorer have command lines today; they are printed below as they stand at draft time (generator `0408FDD0`, scorer `7EDBBB22`). The live drivers do not exist in Stage 0 by design: the isolation canary refuses `--live`, and the runner has no command line of its own. The exact command lines for Stages 1 to 3 are added to this sheet when the tools for that stage are frozen, and the sheet is then listed again in the manifest. Do not run a live stage from this draft.

Words used: `<BUNDLE>` is the folder of the frozen Stage 0 bundle; `<USB>` is the removable drive; `<STAGING>` is a new empty folder on the computer for public tasks; `<RUNS>` is a new empty folder for the run journal.

## 1. Once, before Stage 1

### 1.1 Physical

- [ ] One removable drive, empty, used for nothing else until the study is scored. Label it.
- [ ] A place to keep it unplugged where it will not be plugged in by mistake.

### 1.2 Windows accounts

- [ ] Create four standard (non-admin) users: `wd-study-slot1`, `wd-study-slot2`, `wd-study-slot3`, `wd-study-slot4`.
- [ ] Do not reuse the fleet's own evaluation or runner accounts for this.
- [ ] Each slot user must be unable to read: the other slots' profile folders, the repository folders, the bridge folder, the shared memory folder. The isolation canary checks exactly this in Stage 1; a failed probe ends the stage.

### 1.3 Vendor clients inside the slots

- [ ] In each slot, install and sign in to the vendor client that slot will run. Signing in is done by you, never by an agent.
- [ ] Coding tools on. Web access off. Memory features off.
- [ ] Write down each client's version and each model's exact name. A version or model change in the middle of Stage 3 voids the study, so turn off automatic client updates for the duration if the client allows it.
- [ ] The Best Solo vendor is chosen in Stage 2. Until then, assume any of the four may need four slots' worth of sign-ins. With one account for that vendor, arm A2 runs its four slots one after another (section 7).

### 1.4 Quiet fleet

- [ ] Before every live stage: close all fleet sessions. Three fleet lanes share one vendor's quota window with any study slot of that vendor, and the meter check compares against account totals that must change only because of the study.
- [ ] Keep them closed until the stage has ended.

## 2. Stage 1: isolation and meter check (needs Go 1, about half an hour)

1. Quiet fleet (1.4).
2. Run the isolation canary with its eight probes on the real slots. Command line: added at the Stage 1 freeze.
3. Run the meter canary for all four vendors: a normal call, a retried call, a call over the limit and a cut-off call, each compared with the account's own total over a window in which nothing else used the account.

End the stage, write down what happened, and do not go on, when:

- any isolation probe leaks;
- any vendor's meter comes back unknown or does not match the account total.

There is no "three of four vendors passed". All four pass or the stage has failed.

## 3. Stage 2: leak screen and solo practice (needs Go 2, about 8 to 10 clock hours by the plan's estimate)

No team arm is run in this stage.

Before the first run, the candidate values of B, the percentile rule for B and the drain margin, and the vendor order for ties are frozen in a manifest (protocol 8.2).

1. Quiet fleet.
2. Draw a practice seed (section 5.1) into a file on the drive. It is a different seed from the study seed.
3. Generate the practice set: 12 W and 12 L practice tasks and the leak screen items.

   ```
   python -I -B <BUNDLE>\wd_study_gen_i1.py --seed-file <USB>\w1-practice-seed\seed.txt --templates-file <BUNDLE>\templates\combined-2b.json --templates-sha256 <digest from MANIFEST-S0.json> --tasks-out <STAGING>\practice --key-out <USB>\w1-practice-key --n-w 12 --n-l 12 --leak-n 128
   ```

   Both output folders must be new. The generator refuses a key folder inside the public folder or the other way round, and refuses a templates file whose digest is not the one given.
4. Unplug the drive.
5. Leak screen, per vendor: 128 half-prompt items and 128 full-prompt controls, one turn each, isolated sessions. Command line: added at the Stage 2 freeze.
6. Solo practice, per vendor: the 24 practice tasks, each run twice. Command line: added at the Stage 2 freeze.
7. Plug the drive in and score the screen and the practice runs.
8. The results fix Best Solo, B and the drain margin by the frozen rules. They are written to `MANIFEST-S2-ADDENDUM.json`. Nothing is chosen by eye.

End the stage and do not go on, when:

- a vendor has more than 23 of 128 half-prompt items right, or fewer than 96 of 128 controls right. Do not redraw items to pass. (About one honest study in ten ends here by chance; that is known and accepted.)
- no candidate B up to 600 s qualifies;
- any practice run has a missing or unknown usage record (then no Best Solo can be chosen);
- the spread of the solo repeat differences is above 0.25. Only you can decide to continue with a larger smallest visible difference, and that decision is recorded before Stage 3.

Practice tasks are thrown away after this stage. They are never used in Stage 3.

## 4. Stage 3: the study (needs Go 3; plan on 40 clock hours at B = 600 s, before set-up and quota waits)

1. Quiet fleet. All fleet sessions closed for the whole stage.
2. Check that client and model versions are the ones written down in Stage 2.
3. Draw the study seed into a file on the drive (section 5.1). Once. Never redraw.
4. Compute the seed's hash (section 5.2) and post it where it is timestamped, before generating anything.
5. Generate the study set:

   ```
   python -I -B <BUNDLE>\wd_study_gen_i1.py --seed-file <USB>\w1-seed\seed.txt --templates-file <BUNDLE>\templates\combined-2b.json --templates-sha256 <digest from MANIFEST-S0.json> --tasks-out <STAGING>\study --key-out <USB>\w1-key --n-w 48 --n-l 48 --leak-n 0
   ```

   The line it prints as `seed_commitment_sha256` must equal the hash you posted in step 4. If it does not, stop; do not run anything.
6. **Unplug the drive.** It stays unplugged until step 9.
7. Run the 96 four-arm blocks from `<STAGING>\study` into `<RUNS>`. Command line: added at the Stage 3 freeze.
   - You may interrupt between blocks, never inside one. The runner says when a block has ended.
   - Before each block the runner checks quota. If it reports too little quota, wait; do not shorten a block.
   - If a meter comes back unknown, the runner does not start the next block until the account has been reconciled and a fresh preflight has passed. The task that had the unknown meter is not run again.
8. When all 96 blocks are done, check the journal lists 96 task identifiers, 48 W and 48 L.
9. Plug the drive in.
10. Score, once:

    ```
    python -I -B <BUNDLE>\wd_study_scorer.py --tasks-dir <STAGING>\study --key-dir <USB>\w1-key --runs <RUNS> --meters <folder of the meter rows, named by the runner> --budget-ms <B in ms from MANIFEST-S2-ADDENDUM.json> --out <RUNS>\w1-result.json
    ```

    The scorer has no seed option: the analysis has no random part. It refuses a task set that is not 48 W and 48 L with 12 clean controls each. Do not pass `--synthetic-fixture`, `--expected-n-w` or `--expected-n-l`; those exist for small synthetic test sets only, and a result made with them is not a study result. Use the line from the frozen sheet.
11. Keep `<RUNS>`, `<STAGING>\study` and the drive's contents unchanged. They are the evidence.

End the stage and report, when:

- a client or model version changes during the stage;
- an isolation breach is seen.

## 5. Drawing a seed and its hash

### 5.1 Draw (PowerShell, as yourself, with the drive plugged in)

```
New-Item -ItemType Directory <USB>\w1-seed
$seedBytes = [byte[]]::new(32)
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($seedBytes)
-join ($seedBytes | ForEach-Object { $_.ToString('x2') }) | Set-Content -NoNewline -Encoding ascii <USB>\w1-seed\seed.txt
```

The seed is 64 hexadecimal characters. It is never typed on a command line, never pasted into a chat or the bridge, and never copied to the computer's own disk.

### 5.2 Hash (same window, right after)

```
-join ([Security.Cryptography.SHA256]::Create().ComputeHash($seedBytes) | ForEach-Object { $_.ToString('x2') })
```

Post this hash, not the seed. Then close the window.

## 6. Never

- Never redraw a seed, for any reason.
- Never plug the drive in while blocks are running.
- Never run the scorer a second time on the study, and never look at scores before all 96 blocks are done.
- Never drop, repeat or replace a study task. A crashed run scores 0 and stays in; an unknown meter is bounded and stays in.
- Never raise B above 600 s or change B after Stage 2.
- Never update a client or change a model during Stage 3.
- Never let a fleet session run during a live stage.

If one of these happens anyway, write down what and when. The study is then reported as not confirmatory. That is a result that can be printed; hiding it is not.

## 7. Time and quota

| | B = 600 s |
|---|---|
| Worker hours, Stage 3 | 64.0 |
| Clock hours, Stage 3, one account per vendor | 40.0 |
| Clock hours, Stage 3, four accounts for the Best Solo vendor | 28.0 |
| Worker hours on the Best Solo vendor | 40.0 (62.5 percent) |
| Stage 2, by the plan's estimate | about 8 to 10 clock hours |
| Stage 1 | about half an hour |

Set-up and quota waits come on top. The Best Solo vendor's quota window is the likely limit; Stage 3 will span several days of quiet-fleet windows.

## 8. What the result can say

One of three words per comparison: team win, team loss, no answer. All three are printed with the same weight. The scorer writes them; nobody edits them.
