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
| `.github/workflows/rule15-helper.yml` | The only place the runner executes. Trigger `pull_request_target` only, so the definition always comes from the default branch. Only the pinned files are checked out. |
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

1. Checks out the pinned files, and nothing else, of the default-branch
   commit the run is defined by. It never checks out or runs pull request
   code.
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
   `refused`; nothing is sent. A refusal that an earlier row already records
   is not written again.
7. Announces the attempt as a check run on the head commit, **before** sending.
8. Sends one request: the fixed template with the full diff. Nothing written by
   a lane is part of it.
9. Classifies the answer and attests the row. The run log shows the answer
   only after the row is attested.

One request at a time is made for one provider and one head commit, whichever
pull request asked: a second run waits and then finds the first one's row.

The `seat` job runs after it, and on every other pull request event, and
decides the helper seats of the head commit from what the repository holds. It
is never skipped, because a skipped job counts as a passed check.

Rule 15 r10 describes the runner as fetching the diff "through the API". This
build fetches the two commits by the Git protocol instead, because the compare
API stops at 300 files and the diff media type has size limits, while the rule
requires the full diff, never truncated. The property the rule asks for holds:
no pull request code is checked out or executed.

## What is never sent

The runner refuses the whole change, and records why, when any of these holds:

- a changed path is outside `sendable_path_patterns` (the Mind-class list and
  the nine Bridge files of the rule; a rename counts with both names);
- any part of a changed path, a directory name or the file name, matches one
  of `never_send_name_patterns` (content rows, memory notes, evaluation
  material, key and credential files, data files, archives, attribute files).
  Case is ignored, so `MEMORY/note.md`, `secrets/x.py` and
  `Get-WdMindSecret.ps1` are refused like `memory/note.md` and `secret.txt`;
- a path has a shape the runner cannot classify, or a character outside ASCII;
- a changed entry is a symbolic link, a submodule or a binary file, including
  a file that the repository's attributes at the head declare binary or not
  diffable;
- the rendered diff holds a NUL byte;
- the diff contains text matching `content_refusal_patterns`: key blocks;
  repository, provider, cloud and chat tokens; web tokens; bearer and basic
  authorization values; a URL with a password; a user profile path in its
  Windows, Git Bash or WSL form; an `AppData` path; an e-mail address other
  than a no-reply or example one;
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
than the policy names, a second line that looks like a verdict in any case or
spelling, a wrong head or digest, extra words on the line, or an answer larger
than `max_response_bytes`. `pass`, `negative` and `invalid` are substantive
and final for that provider and that head. Only `transport_failure` (no
response, a connection cut inside the response, or a status other than 200)
may be retried, with the same request digest, up to `max_attempts`.

## What makes a row count

As evidence of a helper answer the verifier trusts no file, label, comment,
commit status or anything a lane host shows. For a head it:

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
- the repository still holds the workflow run that signed it, its path and
  trigger are the expected ones, and its record names this head. (GitHub's
  record of a run on this trigger names the head of the pull request; the
  default-branch commit that defined the run is in the signing certificate.
  Read on three runs of one public repository on 2026-11-29, not yet on a
  run of this workflow.);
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
`base`, `head`, `change_manifest_sha256`, `claimed`, `enabled`, one entry per
provider in `seats` (`platform`, `state`, `reason`, `rows`, `evidence`),
`anomalies`, `blocked`, `counted_platforms` and `ok`. `state` is `pass`,
`open`, `negative` or `anomaly`. `counted_platforms` is empty whenever
`blocked` is true or `enabled` is false, and each platform appears in it at
most once. `evidence` names, for each substantive row, the run, the signing
commit and the digests, so that a receipt can cite its source.

`check` has no default for the claim or the switch; a caller that leaves
either out gets a usage error, never a result.

- `--claimed true|auto|false`. The claim is the label `rule15-autonomous`,
  and it belongs to the head commit: with `auto` the verifier asks the
  repository whether any open pull request whose head is this commit carries
  the label. A second pull request at the same commit without the label
  therefore cannot report success for it. A listing that cannot be read is an
  error, never "not claimed".
- `--enabled true|false`. The operator's switch, as the caller read it. With
  `false` no seat is counted, whatever rows exist: the one switch stops new
  requests and the use of earlier answers alike.

`ok` is true when no open pull request at the head claims, or when one claims
and at least one platform is counted. For a head that nobody claims the result
is `ok` even when the evidence could not be read (the result then carries
`unread` and counts nothing); with the switch off the evidence of such a head
is not read at all. For a claimed head every read error fails the check.

What the gate part must do, because this part cannot:

- Run the verifier itself, from its pinned installed copy, with
  `--claimed true` and with `--enabled` set to the value of the repository
  variable as the gate itself read it, immediately before a merge, and use
  `counted_platforms`. The label is writable by lanes and a check run
  concluded before the label was added says nothing about a claim.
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
5. Set the repository variable `RULE15_HELPER_ENABLED` to `true`. Setting it
   to anything else later stops the route: no request is sent and no helper
   seat is counted, also for answers that were given while it was on.
6. Only after step 3 and after the workflow is on `main`: require the status
   check `rule15-helper-seat` on `main`, with its source set to GitHub Actions.
   Required earlier, it would leave every pull request waiting.
7. Show that every lane credential lacks administrator rights and write
   access to workflows, Actions, attestations, variables, environments and
   secrets. Rule 15 names this as an activation prerequisite. Show the same
   for workflow tokens: the repository's default workflow permission is
   read-only (it is today: read on 2026-11-29 as
   `default_workflow_permissions: read`), or every workflow that runs pull
   request code declares read-only permissions. `ci.yml` and `tests.yml`
   declare none and run pull request code, so with a read-write default the
   test code of a pull request could delete a row, rename an announced
   attempt and create a check named like the seat check.
8. Record the controls the rule lists: one successful live run; a same-named
   job from a lane branch that does not satisfy the gate; a commit status and
   an attestation issued with a lane login that do not count.

## What is and is not shown

Shown by tests in this repository (`tests/tools/test_rule15_helper_runner.py`,
`tests/tools/test_rule15_helper_verify.py`), with a stand-in provider and a
stand-in GitHub CLI: classification and refusals; the change read from two
real commits without a checkout, including files that the repository
declares binary; answer parsing; finality and retry; the runner's command
line from a local remote to the written row; the HTTP call against a local
server (a cut reply, an oversized one, a redirect); every condition on a
counted pass; the two-record cross-check; the claim read per commit; the
switch; that neither script runs another file beside it; the workflow's
trigger, pins, permissions and step order.

A separate read for defects by a fresh session of the author's own model
(2026-11-29) found fifteen points; the ones that were defects are fixed and
tested here, and the rest are in the limits below. That read is a quality
pass by the same model, not an independent review.

Not exercised, because nothing is activated: a live workflow run; the
`actions/attest` step with these inputs; the JSON that `gh attestation verify`
prints; the two provider APIs; the environment API (the repository has no
environment today); the event policy; the record and the check runs of a run
of this workflow; the sparse checkout. The first live control run is where
these are shown, and a difference there fails closed: no row, or a row that
does not count. Use a throwaway head for it: an `invalid` answer is final and
three transport failures use up a head.

Known limits:

- The diff is untrusted text inside the request. The template tells the
  helper to treat it as data, and the other two platforms review the same
  change, but a helper can be talked into a pass by text in a diff.
- A provider that answers under another model name than the policy has gives
  an `invalid` answer, which is final for that head.
- **A new head is a new request.** Finality is per helper and head, as the
  rule says. Any new commit, an empty one included, lets the same helper be
  asked again, and its earlier negative binds only the earlier head. A
  helper's answers vary between requests, so a negative can be asked again at
  the cost of one commit. This part does not close that, and binding the
  answer to the unchanged diff would not either (one changed line makes a new
  diff). It is an open point for the rule and the gate: for example the
  earlier negatives of the same pull request shown to the helper, or counted
  and limited by the gate.
- An announced attempt whose row is lost (a cancelled or failed run) leaves
  the head blocked. The answer is unknown, so this is intended; the way on is
  a new head.
- A credential or a workflow token with attestation, checks or Actions write
  access can delete a row, rename an announced attempt or cancel a run. That
  removes a pass or blocks the head, and with both records of a negative gone
  the head can be asked again. It cannot create a pass. Activation step 7 is
  what excludes it.
- The required check is one name on one commit, and several runs can report
  it (one per pull request at that commit, one per event). Each run decides
  for the commit, not for its own pull request, but GitHub shows the latest.
  The gate's own run of the verifier immediately before the merge is the
  decision; the check is the second layer.
- `python3`, `git` and `gh` come from the GitHub-hosted runner image and are
  not pinned by digest. Git 2.40 or later is needed (the attributes of the
  head are named as the attribute source); an older Git ends the run.
- More than 100 attestations under one head subject make the verifier stop.
  A refusal that is already on record is not written again, so request labels
  alone do not reach that number.
- Personal data is recognized only as far as the listed path and text
  patterns reach. The main protection is the scope itself: code and tests of
  the listed paths, and nothing else, can be sent.
- Once the seat check is required, every pull request waits for it. On a pull
  request without the claim label it passes by itself; if it fails there, the
  cause is the job, not the change, and the job is run again.
- Rows are attested in a public repository: digests, counts, model ids and
  run facts are public. The row does not hold the diff. The raw answer is
  kept as a workflow artifact, and an answer can quote lines of the diff.
- A change of any pinned file voids passes signed under the earlier files.
  Pull requests that hold such a pass need a new head.
