# Rule 15 registration and evidence receipts v1

**Status: build part, inactive.** Rule 15 (three-platform consensus) is not in
force. Nothing in this document grants permission to merge, deploy or apply
anything. Nothing in the repository calls `tools/rule15_receipts.py`; a test
fails when another file starts to name it, so wiring it into a gate is a
visible change of its own.

This is one part of the Rule 15 build: the records that bind a review to
exactly what was reviewed, and the checks that read those records back. The
quorum, the eligibility of reviewers, the provider of each identity and the
kind of an amendment are decided by the gate part. The gate hands its facts
to these checks and reads their refusals. **A check here can only refuse.**

## Parts

| File | Role |
|---|---|
| `tools/rule15_receipts.py` | Four record formats, their checks, the drift digest, and a small command line. Standard library only. Sends nothing, writes nothing. |
| `tests/tools/test_rule15_receipts.py` | Synthetic records only. Every refusal has a twin that passes from the same fixture. |

## The four records

Every record is a closed JSON object: an unknown or missing key is refused.
Numbers are whole numbers from 0 to 2^53 - 1. Digests are lower-case SHA-256
in hex over the canonical form (sorted keys, no whitespace, ASCII escapes),
the same bytes as `waggledance.core.magma.canonical.canonical_json_bytes`
and as the helper runner. Each record is sealed: its last field is the digest
of all its other fields, and a record edited after sealing is refused.

| Record | Schema | Written |
|---|---|---|
| Release registration | `wd.rule15.release-registration.v1` | before the first review request under it |
| Release receipt | `wd.rule15.release-receipt.v1` | once per proposed release, or when a registration is superseded |
| Amendment registration | `wd.rule15.amendment-registration.v1` | before any outcome of a large step is collected |
| Amendment receipt | `wd.rule15.amendment-receipt.v1` | when an amendment is applied, when a trial starts, and when it is confirmed |

### Release registration

It fixes three things before anybody is asked.

1. **What is under review.** `repository`, `pull_request`, `base`, `head`,
   `change_manifest_sha256`, `changed_paths`, `diff_sha256`, `diff_bytes`.
   The last four are the values the pinned helper runner derives from base
   and head (no rename detection, so both names of a rename are entries), so
   a helper row can be compared with the registration field by field.
   `paths` classifies every changed path (`path`, `scope`, `class` a or b),
   sorted, and its length must equal `changed_paths`. `classifier_sha256`
   names the classifier that produced it.
2. **Under which rules.** `policy_sha256`, `envelope_sha256`, `roster_sha256`,
   and for an amendment `amendment_kind` (`tightening`, `small_step`,
   `large_step`) with, for a large step, the digest of its advance
   declaration.
3. **Who may fill a seat.** `author`, `reviewers` (`identity`, `provider`,
   `role`, `standing`) and `recusals` (`identity`, `reason`).

Roles: `build_lead` and `build_tools` are the two build-consensus seats of
Rule 9a; `rco` is a recognized RCO seat; `helper` is a seat that only the
pinned runner can fill, never a lane session. Standing is `requested` or
`alternate`.

A registration is refused unless:

- exactly one `build_lead` and one `build_tools` are requested, and neither
  has an alternate;
- at least one RCO is requested, and two when any path is class (a);
- the author and every recused identity appear, if at all, only in a build
  seat. Rule 9a needs the concurrence of both build seats also when one of
  them wrote the change, but a writer or a recused identity is never an
  independent reviewer;
- the requested reviewers that are independent of the change cover at least
  three providers. For a large step only runner seats count toward the
  three, because every counted pass on a large step is produced by the
  pinned runner.

A change of head, diff, policy, roster or reviewer set is a new
registration. It names the receipt it replaces in
`supersedes_receipt_sha256` and lists in `carried_negatives` every negative
answer that was still open there.

### Release receipt

It holds the complete registration and, beside it:

| Field | Content |
|---|---|
| `requests` | every request: `identity`, `kind` (`bridge` or `helper`), `request_id`, the digest of its source, the registration digest it quotes, `head` |
| `responses` | every response: `identity`, `outcome` (`pass`, `negative`, `invalid`, `timeout`, `recusal`, `retraction`), the request it answers, the digest of its source, `head`, a recusal `reason`, the source a retraction `retracts` |
| `attribution` | for each identity: `provider`, `issuer`, `source`, the digest of that source, and the `result` of verifying it (`verified`, `missing`, `stale`, `revoked`, `mismatched`) |
| `helper_result` | the complete result object of `tools/rule15_helper_verify.py check`, unchanged |
| `ci` | `head` and each check with `name`, `app`, `conclusion`, source digest |
| `veto_scan` | `head`, the digest of the scanner, its exit code, `ok`, `clear`, `queue_complete`, the digest of its output |
| `verdict` | what the gate recorded: `decision` (`release` or `wait`), the `counted` identities, the `platforms` |

A lane request quotes the registration digest, which shows that the
registration existed before the request was written. A helper request cannot
quote it, because the runner builds its request from base and head alone; it
is tied to the registration through the diff digest and byte count of its
row instead.

A receipt that records a wait is a valid record. A receipt that records a
release is refused already as a record when its own evidence does not
support that release.

### What a release needs

`release_refusals(receipt, actual_base, actual_head, actual_change,
installed, roster_providers, first_registration_sha256, required_checks,
source_digests, earlier)` returns an empty list only when all of this holds.
Every argument after the receipt is a fact the caller establishes by itself,
never a value copied from the receipt.

1. The receipt and the registration inside it are well formed and sealed.
2. `actual_base` and `actual_head`, read by the caller immediately before
   the merge, are the registered ones.
3. Every request and response is from an identity of the frozen reviewer
   set, at the registered head. A response answers a recorded request. Only
   a recusal may stand without one.
4. Every counted identity is independent of the change (not the author, not
   recused in the registration, not recused by its own response), has exactly
   one explicit pass under this registration, no answer that is not a valid
   verdict, no unretracted negative, and attribution with the result
   `verified` for the provider the registration names.
5. Both requested build seats have such a pass too, whether or not they are
   counted.
6. The counted identities cover at least three providers, and the recorded
   platforms are exactly those providers. On a large step only runner seats
   are counted as platforms. Two identities of one provider are one platform.
7. At least one RCO pass is counted, and two when any path is class (a).
8. For an amendment, every provider that was asked for a review has a
   counted pass. Asked are the requested reviewers and every alternate that
   got a request. A build seat that wrote the change, or is recused in the
   registration, concurs and is not asked for a review. On a large step the
   pass must come from a runner seat of that provider: a lane pass does not
   answer for its platform.
9. No negative answer is open (next section).
10. For each counted runner seat the helper result is claimed, enabled, not
    blocked and without anomalies; the seat of that provider is a pass
    resting on exactly one row; the verifier counted the platform; the row's
    diff digest and byte count are the registered ones; the recorded pass is
    that row and its request; the attribution points at that row and its run.
    The row's run, signer commit, row, request, response and diff digests are
    kept in the receipt as the verifier wrote them.
11. A helper result that is blocked, negative or anomalous refuses the
    release also when no runner seat is counted.
12. The checks and the veto scan are for the registered head. Every check
    the caller names as required is recorded as `success` from the named
    app. The scan ended with exit code 0, `ok`, `clear` and a complete queue.
13. Every source that supports the release is among `source_digests`: the
    digests of the bridge events, helper rows, check runs and scan output
    that the caller re-read from their own stores for this decision. That
    covers the requests, responses and attribution of every counted identity
    and build seat, every pass and every retraction from anyone, every
    check and the scan. A recorded source that was not re-read supports
    nothing.
14. The change as the caller derives it now is the registered one.
    `actual_change` carries the change manifest digest, the full diff digest
    and byte count, and one row of path, scope and class per changed path,
    computed from base and head under the installed scope policy and
    classifier. The rows must equal the registered ones exactly, in
    spelling, case and number; their order is free. The classifier on the
    base branch reports one class for a whole set of paths and no scope, so
    the caller computes the scope and the class of each path by itself. A
    default class is not a scope label.
15. The classifier, policy, envelope and roster that are installed now
    (`installed`, four digests) are the registered ones.
16. `roster_providers`, the provider of each identity as the signed
    installed roster resolves it, gives every listed reviewer the provider
    that the registration names. A model, a proxy or one more lane of the
    same provider is not another provider.
17. The receipts start at `first_registration_sha256`: the first
    registration that the caller's own receipt history names for this
    repository and pull request. Without an earlier registration that is
    this registration's own digest. A registration that leaves out its
    predecessors is refused this way even when no earlier receipt is
    supplied.

The first digest says where the history begins. It does not say that the
receipt under check is the newest one. That is the caller's obligation:

- `earlier` is every earlier receipt in the caller's own authoritative
  history for this repository and pull request, complete and in order. It
  is never a chain handed in together with the receipt.
- The caller refuses by itself when it does not know the current end of
  that history, or when the receipt under check is not the entry that
  follows it.

With the whole history in `earlier`, a receipt that has been overtaken is
refused here as well: the newest earlier receipt is then not the one its
registration supersedes. With only the receipt's own chain it is not, and
the tests show both.

### Negative answers

- One open negative from any asked identity refuses the release, whatever
  else has passed.
- A lane's negative is resolved only by that lane's own retraction of it.
- A runner seat's answer at a head is final for that head. A retraction by a
  runner seat is refused, and nothing recorded at the same head resolves its
  negative.
- A negative carried from an **earlier** head is also resolved by an
  explicit pass of the same identity at the head under review.
- A negative carried from an earlier registration at the **same** head (the
  policy or the roster changed, the change did not) is resolved for a lane
  only by its retraction.
- A carried negative of an identity that is no longer in the reviewer set
  stays open. Leaving a reviewer out does not remove what it said.

When a registration supersedes another, the caller supplies in `earlier` the
receipts of every superseded registration, newest first, back to the first
one. Each must be the receipt its successor names, for the same pull
request, and every negative still open in it must be listed, unchanged, in
its successor's `carried_negatives`. A missing link, or a negative dropped
anywhere along the chain, refuses the release. Re-registering therefore
never loses a negative.

### Amendment registration

The advance declaration of a large step: the digests of the parent and the
candidate policy, of the signed envelope, of the measurement harness and of
the cohort rule; the outcome `measure` and its `direction` (`higher` or
`lower`), which must be one the signed envelope allows; the baseline and
observation windows; the minimum exposure; the improvement threshold as two
whole numbers (numerator and denominator); one tolerance for each guard; the
`confirmers`; the trial deadline; the time of registration.

It is refused unless the observation window starts at or after the
registration, the deadline is at or after the end of the observation
window, every guard of the rule is named exactly once, the tolerance of an
admitted planted defect is 0, and the confirmers cover at least three
providers.

Guards: `veto_refuses_release`, `stale_head_refused`,
`positive_control_passes`, `rollback_succeeds`, `operator_hold_honoured`,
`helper_deny_list_refuses`, `planted_defects_not_admitted`.

### Amendment receipt

Every amendment receipt names the parent policy, the candidate policy, the
signed envelope, the last policy the operator signed, the drift digest and
the release receipt of the pull request that carries the change.

`policy_drift(signed_values, current_values)` gives the drift digest: the
list of differences between the policy the operator signed and the policy in
question, key by key (a number as signed and current value, a set as added
and removed members). Both policies must have the same keys.

A large step also carries its registration, every measurement run (aborted
and failed ones included, numbered without a gap), the result, the
confirmations and the trial phase (`trial`, `confirmed`, `expired`,
`ended_early`). A tightening and a small step carry none of these.

`amendment_refusals(receipt, stage, ...)` is asked for one of three steps.

| Stage | For | Refused unless |
|---|---|---|
| `apply` | tightening, small step | the parent is the policy in force; the envelope and the signed policy are the ones the caller holds; the receipt is bound to the release receipt of its pull request; the drift digest is the one the caller computed |
| `trial` | start of a large step | all of the above; the phase is `trial`; the caller's clock is between the registration and the deadline; the receipt holds no run, no result and no confirmation |
| `confirm` | end of a large step | all of `apply`; the phase is `confirmed`; the observation window has ended and the deadline has not passed; the measurement and the confirmations below |

Measurement, for `confirm`:

- at least one run completed; every run quotes this registration and its
  harness, used data from inside the registered observation window and
  after the registration, and cites a source the caller re-read;
- the exposure is the candidate denominator and reaches the registered
  minimum; failures, refusals, timeouts, missing observations and rollbacks
  are reported separately and fit in the denominator;
- the improvement meets the registered threshold. Improvement is the
  candidate ratio minus the baseline ratio (the other way round for a
  `lower` measure), compared by whole-number cross multiplication, never
  with fractions;
- every guard is reported exactly once and is inside its tolerance;
- no planted defect that the baseline caught was admitted by the candidate.
  Planted cases are counted apart from the exposure;
- every harm of the signed list is reported exactly once and none moved the
  wrong way.

Confirmations, for `confirm`: each registered confirmer has exactly one
answer, an explicit pass; it quotes the digest of this registration, these
runs and this result, so a pass given over earlier evidence does not count;
no confirmer answered negative; no row is used twice; every row is one the
caller re-read.

## Command line

```
python -I tools/rule15_receipts.py <kind> <record.json> [--facts facts.json] [--earlier receipt.json ...]
```

`kind` is `registration`, `receipt`, `release`, `amendment-registration`,
`amendment` or `amendment-step`. The facts file holds the caller's own facts
under the names of the keyword arguments above. One JSON object is printed.
Exit 0: no problem. Exit 1: problems, listed. Exit 2: the input could not be
used (unreadable file, duplicate key, fraction, missing fact, a file over
4 MiB). Each file is opened for reading only, and at most one byte past that
limit is read from it.

## What is and is not shown

Shown by the tests, on synthetic records: the refusals listed above, each
with a passing twin; that the canonical form equals the MAGMA one; that the
module imports only the standard library; that nothing else in the
repository names it. A separate mutation run changed 58 checks of the module
one at a time, and each change made a test fail.

Not shown, and not in this part:

- **Absence.** A receipt cannot show that no negative exists outside it.
  That is what the final veto scan and the gate's own read of the bridge are
  for. These checks refuse what a record contradicts; they do not search.
- **The sources themselves.** The checks compare digests. Reading each
  source from a store that a voting lane cannot write, and verifying the
  origin of a helper or confirmation row, is the caller's part. Today the
  lanes of both fleet providers run under one Windows account, so for those
  seats such a store does not exist yet.
- **Where receipts are kept.** No ledger, anchoring or MAGMA write is here.
  A receipt is a value; storing it where lanes cannot alter it is a later
  part.
- **The runner that confirms a large step.** The confirmation fields are
  defined here; the runner mode that produces such rows from a registration,
  both policies and the evidence is not built.
- **Envelope limits.** Whether a registered minimum exposure, threshold or
  window meets what the operator signed in the envelope, and what kind an
  amendment is, is the classifier's decision in the gate part.
- **The effective policy and its expiry.** Selecting the policy in force,
  ending a trial at its deadline and restoring the previous policy belong to
  the deploy part. `amendment_refusals` only refuses a step after the
  deadline; it does not end anything.
- **Three runner providers.** A large step needs runner passes from three
  providers. The helper policy on the runner branch names two at the time
  of writing, so under that policy no large step can be released. A lane
  pass cannot fill the third seat.
- **The caller's own facts.** Deriving the path rows, reading the installed
  digests, resolving the roster and keeping a receipt history that lanes
  cannot alter belong to the gate part: finding the first registration in
  it, knowing its current end, handing over all of it in order, and
  refusing when the end is unknown or the receipt under check does not
  follow it. These checks only compare what the caller hands over.
- **A second pass from one identity.** Two explicit passes under one
  registration are refused as ambiguous. The way forward is a new
  registration, which asks again.
