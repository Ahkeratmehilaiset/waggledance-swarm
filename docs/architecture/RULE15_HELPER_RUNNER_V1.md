# Rule 15 helper runner v1

**Status: build part, inactive.** Rule 15 (three-platform consensus) is not in
force. Nothing in this document grants permission to merge, deploy or send
anything. The runner sends nothing until every activation step below is done,
and those steps are the operator's.

This is one part of the Rule 15 build: the runner that asks a third-platform
helper (xAI, Google) for a review, the record it leaves, and the check that
reads that record. The quorum, the eligibility of reviewers and the merge
decision belong to the gate part and are not here.

## Parts

| File | Role |
|---|---|
| `.github/workflows/rule15-helper.yml` | The only place the runner executes. Trigger `pull_request_target` only, so the definition always comes from the default branch. |
| `tools/rule15_helper_runner.py` | Reads the change, refuses what may not be sent, sends one request, classifies the answer, writes the row. |
| `tools/rule15_helper_verify.py` | Reads the rows back from the repository and decides the helper seats. |
| `configs/rule15_helper_policy.json` | What may be sent, to which provider and model, with which limits. |
| `configs/rule15_helper_prompt_template.txt` | The fixed request text. |
| `configs/rule15_helper_activation.json` | The Git blob id of each file above, the names the parts share, and the digest of the activated environment settings. |

The five pinned files are one workflow, two standard-library Python scripts
and two data files. Every action in the workflow is pinned by commit id. The policy pins the
template by SHA-256; the activation manifest pins the workflow, both scripts,
the policy and the template by Git blob id. A unit test recomputes those ids,
so a change to any pinned file without the manifest fails CI.

## What a run does

The label `rule15-helper:xai` or `rule15-helper:google` is added to a pull
request from this repository into the default branch. The `review` job then:

1. Checks out the default-branch commit the run is defined by. It never checks
   out or runs pull request code.
2. Confirms that its own files are the activated ones (`selftest`).
3. Reads the settings of the environment that holds the provider key and ends
   unless they are the activated ones and serve the default branch alone
   (`runner-facts`).
4. Reads the earlier rows of this head from the repository (`prior`). Any
   inconsistency ends the run with a recorded refusal.
5. Fetches the merge base and the head into an empty bare repository and
   compares the two trees there. There is no working tree.
6. Refuses the change unless every changed path is inside the helper scope and
   outside every never-send class (`prepare`). A refusal is a row with outcome
   `refused`; nothing is sent.
7. Announces the attempt as a check run on the head commit, **before** sending.
8. Sends one request: the fixed template with the full diff. Nothing written by
   a lane is part of it.
9. Classifies the answer and attests the row.

The `seat` job runs after it, and on every other pull request event, and
decides the helper seats from what the repository holds.

Rule 15 r10 describes the runner as fetching the diff "through the API". This
build fetches the two commits by the Git protocol instead, because the compare
API stops at 300 files and the diff media type has size limits, while the rule
requires the full diff, never truncated. The property the rule asks for holds:
no pull request code is checked out or executed.

## What is never sent

The runner refuses the whole change, and records why, when any of these holds:

- a changed path is outside `sendable_path_patterns` (the Mind-class list and
  the nine Bridge files of the rule; a rename counts with both names);
- a changed path matches `never_send_path_patterns` (content rows, memory
  notes, evaluation material, key and credential files, data files, archives);
- a path has a shape the runner cannot classify;
- a changed entry is a symbolic link, a submodule or a binary file;
- the diff contains text matching `content_refusal_patterns` (key blocks,
  repository, provider and cloud tokens, bearer values, a Windows user
  profile path);
- the change is empty, has more files than `max_files`, or the diff is larger
  than `max_diff_bytes`. An oversized diff is refused, never shortened.

Such a change cannot obtain a helper seat and waits for the existing
exact-head procedure.

## Helper row v1

One row per run, schema `wd.rule15.helper-row.v1`, attested with
`actions/attest` under the predicate type named in the activation manifest.
The attestation has two subjects: one derived from the head commit alone, which
indexes every row of that head, and the SHA-256 of the change manifest.

| Field | Meaning |
|---|---|
| `provider`, `platform`, `api`, `endpoint`, `model` | The provider configuration of the policy at the time of the run. |
| `base`, `head` | The two full commit ids. |
| `change_manifest_sha256`, `changed_paths` | Digest and count of the canonical list of changed entries (status, modes, blob ids, path). |
| `diff_sha256`, `diff_bytes` | Digest and byte count of the full diff that was sent. |
| `policy_sha256`, `template_sha256` | The policy file and the template in use. |
| `request_sha256` | Digest over the provider configuration, policy, template, generation settings, base, head, change manifest and diff. A retry must carry the same value. |
| `attempt`, `sent` | `sent` is false and `attempt` is 0 for a refusal. |
| `outcome` | `pass`, `negative`, `invalid`, `transport_failure` or `refused`. |
| `refusal_class`, `reason`, `refusals` | Why nothing was sent, or why the answer was classified as it was. Paths and rule names only, never content. |
| `http_status`, `response_sha256`, `response_bytes`, `response_model` | The raw response as received. |
| `verdict_line` | The exact verdict line, for `pass` and `negative` only. |
| `started_utc`, `finished_utc` | Runner clock. |
| `runner` | Facts of the run, including `environment_settings_sha256`. |

`pass` and `negative` need exactly one verdict line, as the last non-empty
line of the answer, quoting the head and the digest of the sent diff:

```
RULE15-HELPER-VERDICT: PASS head=<head> diff_sha256=<digest>
RULE15-HELPER-VERDICT: NEGATIVE head=<head> diff_sha256=<digest>
```

A received answer that is anything else is `invalid`: cut off, another model
than the policy names, a second verdict line, a wrong head or digest, extra
words on the line. `pass`, `negative` and `invalid` are substantive and final
for that provider and that head. Only `transport_failure` (no response, or a
status other than 200) may be retried, with the same request digest, up to
`max_attempts`.

## What makes a row count

The verifier trusts no file, label, comment, commit status or anything a lane
host shows. For a head it:

1. Lists the attestations under the head subject in the repository's
   attestation store and verifies them with `gh attestation verify`, pinned to
   this repository, this workflow path, the default branch and GitHub-hosted
   runners. An attestation that is listed and does not verify is an anomaly.
2. Checks the signing certificate: source ref, signer workflow, trigger,
   runner kind, repository. These come from the run's identity token and are
   not writable by the workflow.
3. Checks that every announced attempt (check run on the head commit, created
   by the repository's CI app) has its attested row, and every sent row its
   announced attempt. A missing counterpart is an anomaly.

A `pass` fills the seat only when, in addition:

- at the signing commit every pinned file is the activated blob;
- the repository still holds the workflow run that signed it, and its path,
  trigger and commit are the expected ones;
- it was produced under the activated environment settings;
- base, head and change manifest are the ones the verifier computed itself;
- policy, template, provider configuration and answering model are the
  current ones, and the request digest recomputes;
- the verdict line is exact.

A `negative` from the pinned workflow path on the default branch is kept
whatever the runner revision was and whatever became of its run. One negative,
or one anomaly, leaves **every** helper seat at that head unfilled. No later
pass erases it; the pull request needs a new head.

The first read after a run can show an announced attempt whose row the store
does not list yet. The verifier reads again a bounded number of times
(4 reads, 15 seconds apart). An anomaly that stays is returned as it is.

## Seat result and the gate

`rule15_helper_verify.py check` writes schema `wd.rule15.helper-seat.v1`:
`base`, `head`, `change_manifest_sha256`, `claimed`, one entry per provider in
`seats` (`platform`, `state`, `reason`, `rows`, `evidence`), `anomalies`,
`blocked`, `counted_platforms` and `ok`. `state` is `pass`, `open`, `negative`
or `anomaly`. `counted_platforms` is empty whenever `blocked` is true, and each
platform appears in it at most once. `evidence` names, for each substantive
row, the run, the signing commit and the digests, so that a receipt can cite
its source.

`ok` is true when the pull request makes no claim, or when it claims and at
least one platform is counted. The claim is the label `rule15-autonomous`.

What the gate part must do, because this part cannot:

- Run the verifier itself, from its pinned installed copy, with
  `--claimed true`, immediately before a merge, and use `counted_platforms`.
  The label is writable by lanes and a check run concluded before the label
  was added says nothing about a claim.
- Confirm that the required check `rule15-helper-seat` on the head comes from
  this workflow path on the default branch and from the repository's CI app.
  A required status check is matched by app and name, not by workflow file.
- Decide whether the helper wrote or designed the change. The runner has no
  way to know.
- Record issuer, source reference and verification result for each counted
  seat in the release receipt.

## Activation

Each step is the operator's act. Until all are done the runner is inert.

1. Create the environment `rule15-helper`. Deployment branches: selected
   branches, `main` only. Administrator bypass: off. Put the provider keys
   there as environment secrets `RULE15_HELPER_XAI_API_KEY` and
   `RULE15_HELPER_GOOGLE_API_KEY`. A repository secret would also be readable
   by a workflow changed on a lane branch.
2. Read the digest of those settings
   (`rule15_helper_verify.py environment --repo-root . --repository <owner/name>`)
   and set it as `environment_settings_sha256` in the activation manifest. Set
   the two model ids in the policy to the exact strings the providers return
   in their responses. Both edits belong to the head that is signed. As
   shipped, the digest and both model ids are empty, and with either empty no
   request is sent and no pass counts.
3. Allow `pull_request_target` for this workflow path in the repository's
   Actions event policy. From 2026-12-02 GitHub blocks that trigger in public
   repositories unless a policy allows it.
4. Create the labels `rule15-helper:xai`, `rule15-helper:google` and
   `rule15-autonomous`.
5. Set the repository variable `RULE15_HELPER_ENABLED` to `true`.
6. Only after step 3 and after the workflow is on `main`: require the status
   check `rule15-helper-seat` on `main`, with its source set to GitHub Actions.
   Required earlier, it would leave every pull request waiting.
7. Show that every lane credential lacks administrator rights and write
   access to workflows, Actions, attestations, variables, environments and
   secrets. Rule 15 names this as an activation prerequisite.
8. Record the controls the rule lists: one successful live run; a same-named
   job from a lane branch that does not satisfy the gate; a commit status and
   an attestation issued with a lane login that do not count.

## What is and is not shown

Shown by tests in this repository (`tests/tools/test_rule15_helper_runner.py`,
`tests/tools/test_rule15_helper_verify.py`), with a stand-in provider and a
stand-in GitHub CLI: classification and refusals; the change read from two
real commits without a checkout; answer parsing; finality and retry; every
condition on a counted pass; the two-record cross-check; the workflow's
trigger, pins, permissions and step order.

Not exercised, because nothing is activated: a live workflow run; the
`actions/attest` step with these inputs; the JSON that `gh attestation verify`
prints; the two provider APIs; the environment API (the repository has no
environment today); the event policy. The first live control run is where
these are shown, and a difference there fails closed: no row, or a row that
does not count.

Known limits:

- The diff is untrusted text inside the request. The template tells the
  helper to treat it as data, and the other two platforms review the same
  change, but a helper can be talked into a pass by text in a diff.
- A provider that answers under another model name than the policy has gives
  an `invalid` answer, which is final for that head.
- An announced attempt whose row is lost (a cancelled or failed run) leaves
  the head blocked. The answer is unknown, so this is intended; the way on is
  a new head.
- A credential with attestation or Actions write access can delete a row or a
  run. That removes a pass or blocks the head. It cannot create a pass.
- `python3`, `git` and `gh` come from the GitHub-hosted runner image and are
  not pinned by digest.
- More than 100 attestations under one head subject make the verifier stop.
- Personal data is recognized only as far as the listed path and text
  patterns reach. The main protection is the scope itself: code and tests of
  the listed paths, and nothing else, can be sent.
- Once the seat check is required, every pull request waits for it. On a pull
  request without the claim label it passes by itself; if it fails there, the
  cause is the job, not the change, and the job is run again.
- Rows are attested in a public repository: digests, counts, model ids and
  run facts are public. The raw answer is kept as a workflow artifact. Neither
  holds the diff.
- A change of any pinned file voids passes signed under the earlier files.
  Pull requests that hold such a pass need a new head.
