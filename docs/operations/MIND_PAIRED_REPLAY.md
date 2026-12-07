# Evaluating Mind during a task

The offline replay compares three ways a fleet member can answer the same question. The direct arm reads recent admissible bridge events. The Mind arm supplies references from a recorded candidate response. The combined arm uses both under the same evidence budget. A fourth, optional Finnish retrieval experiment is reported separately.

## Choose a question

A current-status question asks what is true at a specific time. For example, “Which test is running now?” A historical question asks for an earlier decision and its source. For example, “Why was the test window shortened?” Include questions whose answer is absent from the source material. Label each question before comparing methods.

For each comparison, keep the same cutoff, caller and recipient scope, source prefix, language, number of references and byte budget. Freeze the acceptable source references and answer criteria. Grade without showing reviewers the arm names. Keep private questions, answer keys and event text outside Git and the bridge.

## What improvement would justify using Mind?

For a question such as *Mitä tehtävää kaista tekee nyt?*, look up the current claim and its latest bound response in the bridge. For *Miksi päädyimme tähän ratkaisuun?*, try retrieving the earlier decision. Check whether its cited event actually gives the reason and whether a later decision explicitly replaced it. If the recipient cannot read the evidence, return an unknown result. These are the two workflows the replay compares.

Before evaluating a new retrieval configuration, freeze an independently authored Finnish holdout with at least 20 answerable historical questions, separate current-status questions and negative controls. Count the questions the combined arm gains **and** those it loses relative to direct reading. The fleet proposed advancing to a pilot when the combined arm answers at least half the historical questions correctly, gains at least three net correct historical answers, preserves every correct direct status answer, returns zero false answers on negative controls and discloses zero unauthorized citations. Report the sample sizes, delivery cost and measured latency alongside the decision. Re-run a changed configuration on a fresh holdout.

The public harbour drill in `tests/fixtures/mind_paired_replay_example.json` illustrates a current-status question, a historical decision and an unanswerable question. Its sources include an unrelated checklist, a different team's inspection and an event after the cutoff. It is suitable for testing the scoring procedure. An estimate of usefulness requires independently graded material from the intended workflow.

## From evaluation to an in-task pilot

1. Capture the three answers against the same admissible evidence and freeze the run before opening the answer key. Use both Finnish and English. Record the route as unmeasured if no authorized capture exists.
2. Have an independent grader assess the blinded answers. Publish aggregate totals, failures and examples from the public fixture. Retain the private questions and evidence in the originating workspace.
3. If the agreed thresholds are met, propose a pilot on one named lane. The existing session entry accepts `--mind-local-candidate-ask` and a question file. A lane-facing pilot would need to call that entry through its approved launcher with the lane's own scoped policy and time budget, then verify the source references before presenting an answer. Obtain the operator's deployment decision for that change.
4. Compare the pilot's end-to-end response time, source accuracy, abstentions and actual decisions changed with the direct reader. A child agent may receive a bounded reference only when its own scope permits it. Use the direct bridge reader to verify current task state. Expand lane access only after reviewing the pilot evidence.

## Interpret the result

- A source hit means an admissible reference matches a labelled source. A strict answer pass also requires a correct answer. A valid-looking identifier alone cannot establish either.
- Keep a genuine abstention, a refusal, a timeout and an arm that never ran distinct. Report an unmeasured arm without a success rate.
- An explicit correction can supersede an earlier decision. Other participants may send independent answers under the same task. Check the recipient's access again before handing over evidence.
- Report Finnish and English results separately, with denominators and paired gains and losses. Label timings from recorded or synthetic fixtures as such.

## Historical baseline

The November 2026 pre-installation experiment scored 5 of 46 answerable questions in English and 0 of 46 in Finnish under the strict rule. Its state subset scored 0 of 11. A different experiment measured recent bridge messages on eight state questions. Ten messages per build lane scored 6 of 8, and twenty scored 8 of 8. The semantic route was unmeasured on that set. On the ten historical questions from the same second experiment, the corresponding direct reads scored 1 and 2. A new measurement needs the same admissible inputs for all three arms.
