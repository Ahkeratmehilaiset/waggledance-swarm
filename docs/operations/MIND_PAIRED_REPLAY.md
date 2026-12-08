# Evaluating Mind during a task

The offline replay compares three ways a fleet member can answer the same question. The direct arm reads recent admissible bridge events. The Mind arm supplies references from a recorded candidate response. The combined arm uses both under the same evidence budget. A fourth, optional Finnish retrieval experiment is reported separately.

## Choose a question

A current-status question asks what is true at a specific time. For example, “Which test is running now?” A historical question asks for an earlier decision and its source. For example, “Why was the test window shortened?” Include questions whose answer is absent from the source material. Label each question before comparing methods.

For each comparison between direct, Mind and combined retrieval, give all arms the same question wording, cutoff, caller and recipient scope, source prefix, reference limit and byte budget. Freeze the acceptable source references and answer criteria. Grade without showing reviewers the arm names. Keep private questions, answer keys and event text outside Git and the bridge.

## When the operator asks in Finnish

For offline trials, the provisional default is to keep the operator's Finnish question verbatim and let the lane phrase an English search for it. Preserve IDs, paths and quoted literals exactly in the search. Check that the cited events actually support the answer at the requested time and that the recipient may see them. Return the answer to the operator in Finnish, or report `unknown` when the evidence cannot establish it.

Measure the effect of this choice with three searches for each frozen case. Run the operator's original Finnish, the English rendering the lane actually produced, and an independently written English reference. Record the lane's wording before showing it the reference or any search hits. Use the same frozen questions and source rows, cutoff, scope, retrieval configuration, byte budget and top three results for all three variants. Include questions whose answers are absent. Grade answer correctness, admissible source hits and correct abstentions per case, then compare paired gains and losses.

Report hits from the prewritten English references separately. They show how retrieval performed with those reference queries. Measuring the lane's translation requires its recorded English rendering and the result of searching that exact wording.

## What improvement would justify using Mind?

For a question such as *Mitä tehtävää kaista tekee nyt?*, look up the current claim and its latest bound response in the bridge. For *Miksi päädyimme tähän ratkaisuun?*, try retrieving the earlier decision. Check whether its cited event actually gives the reason and whether a later decision explicitly replaced it. If the recipient cannot read the evidence, return an unknown result. These are the two workflows the replay compares.

Before evaluating a new retrieval configuration, freeze an independently authored Finnish holdout with at least 20 answerable historical questions, separate current-status questions and negative controls. Count the questions the combined arm gains **and** those it loses relative to direct reading. The fleet proposed advancing to a pilot when the combined arm answers at least half the historical questions correctly, gains at least three net correct historical answers, preserves every correct direct status answer, returns zero false answers on negative controls and discloses zero unauthorized citations. Report the sample sizes, delivery cost and measured latency alongside the decision. Re-run a changed configuration on a fresh holdout.

The public harbour drill in `tests/fixtures/mind_paired_replay_example.json` illustrates a current-status question, a historical decision and an unanswerable question. Its sources include an unrelated checklist, a different team's inspection and an event after the cutoff. It is suitable for testing the scoring procedure. An estimate of usefulness requires independently graded material from the intended workflow.

## From evaluation to an in-task pilot

1. Capture the three answers against the same admissible evidence and freeze the run before opening the answer key. Use both Finnish and English. Record the route as unmeasured if no authorized capture exists.
2. Have an independent grader assess the blinded answers. Publish aggregate totals, failures and examples from the public fixture. Retain the private questions and evidence in the originating workspace.
3. If the agreed thresholds are met, propose a pilot on one named lane. The existing session entry accepts `--mind-local-candidate-ask` and a question file. A lane-facing pilot would need to call that entry through its approved launcher with the lane's own scoped policy and time budget, then verify the source references before presenting an answer. Obtain the operator's deployment decision for that change.
4. Compare the pilot's end-to-end response time, source accuracy, abstentions and actual decisions changed with the direct reader. A child agent may receive a bounded reference only when its own scope permits it. Use the direct bridge reader to verify current task state. Expand lane access only after reviewing the pilot evidence.

## Run the public example

From the repository root, run `python -m pytest -q tests/tools/test_wd_mind_paired_replay_integration.py`. The baseline uses three public harbour questions and prerecorded answers. Two answers cite eligible events. Only one gives the correct answer, and the third question receives the expected abstention. The baseline declares the Mind and combined arms unmeasured. A separate synthetic case records three references from the ranker to exercise stale-reference scoring and recipient delivery.

For a frozen replay, first record the references each arm cited. Generate the verdicts using the recipient scope, source prefix and cutoff in the manifest.

```powershell
python tools/wd_mind_answer_provenance.py verdicts --manifest manifest.json --runs runs.jsonl --out provenance.jsonl
```

Set `provenance_file` to the output filename and `provenance_sha256` to the digest the command prints. For each recorded context, supply `delivered_context_file`, its SHA-256 digest in `delivered_context_sha256`, and the exact UTF-8 byte length in `delivered_bytes`. The budget covers the evidence shown to the answer stage, including separators. Older records with only a reported byte count appear under `declared_only`.

Prepare the grading packet with the next command. Give the grader only `prepared/grading.jsonl`. Once the grader returns `grades.jsonl`, run the score command to apply the frozen labels and produce aggregate counts.

```powershell
python tools/wd_mind_paired_replay.py prepare --manifest manifest.json --runs runs.jsonl --out-dir prepared
python tools/wd_mind_paired_replay.py score --manifest manifest.json --prepared prepared --labels labels.json --grades grades.jsonl --out scorecard.json
```

The manifest identifies the source prefix, recipient scope and provenance files by digest. The public integration test shows how to encode each artifact and bind it to the manifest.

To pass a recorded result to another lane offline, call `tools.wd_mind_replay_handoff.integrate` with the source-prefix bytes, candidate IDs, the upstream outcome, and the receiving lane's own scope and cutoff. Its `route` argument accepts the ranker's outcome directly. The function checks every reference for that recipient and applies the tighter of the caller's budget and the transport limits of three references and 8192 serialized bytes. A denied or stale reference withholds the whole list. The public integration test exercises two recipients with different access to the same ranked result.

## Record retrieval outcomes for scoring

For each case in an `expected` arm, freeze the ranker's outcome, reason and complete ordered `ranked_doc_ids` before recipient handoff. Keep this evaluator record within its authorized offline workspace. For retrieval-only rows in `runs.jsonl`, map the ranker's `outcome` as follows.

```json
{
  "CANDIDATES": "candidates",
  "ABSTAIN": "abstain",
  "NO_ANSWER": "nonresponse",
  "UNMEASURED": "unavailable",
  "REFUSED": "refused"
}
```

The ranker emits `NO_ANSWER` when upstream supplied no candidates, `UNMEASURED` when vector scores were unavailable, and `REFUSED` for rejected input. Only an evaluated `ABSTAIN` earns credit on a negative control. An observed timeout has its own scorer outcome, `timeout`.

Set `answer` to null for each retrieval-only row. For `candidates`, put every originally ranked ID in `source_event_sha256` so the offline provenance checker can evaluate it against the frozen recipient scope and cutoff. When grading an actual answer, record `answered`, its text and the references that answer originally cited. Measure the evidence bytes that the answer stage actually received.

Record delivery separately under the same case, arm and recipient, with the handoff outcome, its permitted IDs and the delivery byte count. Send only the recipient-filtered handoff. For example, a three-reference ranking with one stale ID can earn an admissible source hit while registering one inadmissible citation. The recipient handoff returns `no_evidence` and delivers zero IDs. For a pilot decision, report attempted inadmissible citations and actual unauthorized disclosures separately. A withheld or unavailable delivery alone cannot establish that the producer selected zero inadmissible references.

Each planned case in an expected arm stays in its answerable source denominator or negative-control denominator. Missing case rows count as `nonresponse`. On answerable cases, `unavailable`, `refused`, `nonresponse`, `timeout` and `abstain` earn zero strict passes. A candidates-only result can establish a source hit while its strict answer grade is unknown. If an entire optional arm had no authorized capture, declare the arm `unmeasured` in the manifest and omit its run rows. Its rates are then unmeasured.

## Interpret the result

- A source hit means an admissible reference matches a labelled source. A strict answer pass also requires a correct answer. A valid-looking identifier alone cannot establish either.
- Keep a genuine abstention, a refusal, a timeout and an arm that never ran distinct. Report an unmeasured arm without a success rate.
- An explicit correction can supersede an earlier decision. Other participants may send independent answers under the same task. Check the recipient's access again before handing over evidence.
- Report Finnish and English results separately, with denominators and paired gains and losses. Label timings from recorded or synthetic fixtures as such.

Read `source_pairwise` for answerable cases where the candidate arm gained or lost an admissible source hit relative to direct reading. Read `wrong_but_cited` for answers graded incorrect despite citing an admissible gold source. A candidates-only row can earn a source hit while its strict answer result is unknown.

For incomplete strict grading, report `strict_graded_pass` with `strict_graded`, `strict_ungraded` and the full `strict_eligible` denominator. Divide observed passes by all eligible cases for a conservative rate, and give the number still ungraded. The legacy `strict_pass` and `pairwise` totals require complete grading. `strict_pairwise_coverage` reports wins, losses and ties for the pairs with known results alongside eligible and ungraded pair counts. The scorer excludes citations marked stale at the manifest cutoff. For a question about an earlier state, choose the cutoff for the state the question asks about.

Keep the optional bilingual arm unmeasured until its document frequencies come from the frozen source prefix and its thresholds have been calibrated on separate development data. Record its tuning fingerprint before independent authors create the evaluation questions. The implementation defaults are uncalibrated.

## Historical baseline

The November 2026 pre-installation experiment scored 5 of 46 answerable questions in English and 0 of 46 in Finnish under the strict rule. Its state subset scored 0 of 11. A different experiment measured recent bridge messages on eight state questions. Ten messages per build lane scored 6 of 8, and twenty scored 8 of 8. The semantic route was unmeasured on that set. On the ten historical questions from the same second experiment, the corresponding direct reads scored 1 and 2. A new measurement needs the same admissible inputs for all three arms.
