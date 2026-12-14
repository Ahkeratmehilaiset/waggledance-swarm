# Bridge final acceptance: single-signature boundary

> Status at v3.14.0 (2026-11-28): historical record, not a current
> procedure. PR #1751 merged on 2026-09-28 (`c5f7c933c`). Supervisor OFF
> (standing since 2026-09-30) supersedes the supervisor steps below: the
> `WD-Supervisor` task stays Disabled and starts nothing; Tools and the
> watchers start from one `wd_supervisor.ps1 -Apply -BridgeWorkersOnly` run
> in the non-elevated fleet wrapper (`WdBridgeLimitedBootstrap.ps1`), and the
> restore runs no scheduled-path supervisor proof
> (`ops/windows/reboot/start-wd-all.ps1`).
> The recognized RCO set is now `claude-rco-1`, `claude-rco-2` and
> `claude-rco-3` (`tools/check_rco_pass_present.py`); `claude-rco-3` has no
> lane in `ops/windows/reboot/wd-fleet.json`.

Status: preparation, not approval or deployment authorization.

The integration vehicle is PR #1751, `codex-lead-1/bridge-final-20260927`.
The operator requested one final approval after the swarm finishes construction,
testing and independent review. Earlier approvals of other PRs do not authorize
this integration. Intermediate heads and slice reviews are not final approvals.

## Required evidence before presenting the signature

1. Freeze the complete candidate. Record its full head, tree, main/base commit,
   constituent commits and exact changed paths. Preserve the unrelated dirty
   original worktree. Reconcile active claims before transferring source scope.
2. Record commands, platform, configuration and results for affected regressions.
   Exercise Windows PowerShell 5.1 and PowerShell 7 where supported; a Linux skip
   is not Windows evidence. Keep failed, cancelled and superseded runs distinct.
3. Require all required GitHub checks at that exact combined head to succeed.
   Collect independent RCO1 and RCO2 decisions and Lead/Tools build consensus at
   the same head. Resolve every veto; no slice vote substitutes for this step.
4. Stage the bundle in isolated audit output using the installer/runbook under
   Windows PowerShell 5.1. Verify the required helper set and every manifest hash.
   Do not activate wrappers, scheduled tasks, the reboot pointer or live lanes.
5. Present release notes, their SHA256, the unused proposed release tag, staged
   evidence and a bounded rollout plan. List intentional policy changes and
   unresolved limitations explicitly, not under a generic "all done" label.

Important regression axes include request/reply envelope parity; exact binding
and nonce rejection; UTC and canonical append order; repeated request handling;
requester-only cancellation; retained queue versus canonical delivery receipts;
session-owned claims across PowerShell/Python; runtime-root and code-pin
separation; launcher marker isolation; containment; and supervisor ownership.
Machine-wide Windows mutex interoperability must be measured with actual command
tokens, not inferred from parent process names. Expired probes prove nothing
about cross-integrity access. No live lock ACL change is part of preparation.

### Same-logon mutex policy and activation gates

New bridge mutexes use explicit creation security, not a shell's default DACL:
`D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;0x00120001;;;<current-enabled-logon-SID>)`.
There is no creator-user full-control ACE. Operational handles request only
`SYNCHRONIZE | MUTEX_MODIFY_STATE` (`0x00100001`). Derive exactly one enabled,
non-deny-only logon SID from the actual process token; missing or ambiguous
identity fails closed. Never rewrite an existing object's ACL, adopt it by
deletion, broaden access to another logon, or fall back to default security.
Existing-shape diagnostics use a separate read-only handle where permitted;
unreadable security is **unverified**, not a match. The extra `READ_CONTROL` in
the creation ACE allows same-logon, non-owner inspection without any ACL edit
right. Do not recursively write a bridge event while diagnosing a bridge lock:
preserve stderr diagnostics and keep stdout JSON-only.

Before activation **and after reboot**, enumerate actual creator/opener tokens:
all lanes, supervisor-started Tools consumers, watchers, drain and heartbeat
jobs. Record PID/start time and logon SID. Require one shared logon session;
report any mismatch and stop. Scheduled tasks or services may use another logon
even under the same user; today's matching process list proves nothing about
the next boot. Low-integrity behavior needs measured evidence, not inference
from a parent CLI. No privilege elevation or principal changes are authorized.

After old-generation creators and handle holders have quiesced, positively
verify each production bridge lock's new creation and expected ACL, or inspect
its existing ACL. A wrong or unreadable shape blocks rollout verification.
Process absence alone is insufficient: the old object survives until its last
handle closes. Never stop both RCO lanes together to accomplish this check.
If safe sequencing cannot satisfy the check, stop and report rather than force.

This policy covers bridge publication, append and spool-replay locks. It does
not claim to fix the fleet reboot-control or supervisor reconcile mutexes,
which retain their existing creation policy. Cross-logon access and the known
Python per-claim locking race (#1567) remain explicit limitations.

## What the single approval must bind

The final direct operator instruction must include the complete head and tree,
current main/base, tag, release-notes SHA256, and explicit delegation to the named
executor `codex-lead-1` for manual merge plus conditional release and rollout.
It must identify denylisted bridge infrastructure changes and any intentional
security or recovery-policy changes. Do not treat a peer relay or an agent's
`agent=operator` event as an operator signature.

The charter's automatic merge path cannot admit denylisted bridge paths through
`operator_path_exception`. Do not alter that gate or manufacture a MAGMA receipt.
If explicitly delegated in the eventual signature, the manual command is:

```text
gh pr merge 1751 --repo Ahkeratmehilaiset/waggledance-swarm --squash --match-head-commit <signed-full-head>
```

No admin or force options. Recheck current head/base, canonical RCO decisions,
build consensus and veto absence immediately beforehand. A changed head or base
invalidates approval; do not silently rebase. Record the verbatim instruction,
UTF-8 hash, observed channel/time and actual effects in a
`wd.operator-signed-merge.v1` audit. This is session-observed authorization, not
cryptographic authentication or autonomous consensus authority.

## Conditional success path after approval

1. Verify the resulting main tree equals the signed candidate tree. Wait for
   both Tests and WaggleDance CI on the resulting main commit. Failure means no
   release or deployment, even if the manual merge already completed.
2. Stage that main commit and compare file set/content hashes against reviewed
   staging. Only documented commit-addressed metadata may differ. Publish the
   reviewed release/tag at the verified main commit; do not dispatch Docker or
   stable release workflows.
3. Activate through the verified installer/runbook and update the reboot pointer.
   Re-pin `WD-AgentValue-Weekly`, preserving its principal and enabled state.
4. Obtain fresh checkpoints and idle evidence. Restart one lane at a time:
   RCO1, RCO2, Tools, Lead, Fable last. Never stop both RCOs together. Choose clean
   versus resumed startup from current persistence evidence; do not repeat old
   transcript archival. Before Lead's restart, persist exact continuation and
   completed effects to prevent replay.
5. Verify generation, manifest pin, PID plus start time, transcript growth and a
   bound bridge exchange per lane. Check actual Claude process marker absence,
   one Tools owner and the scheduled-path supervisor result. An opaque healthy
   native terminal may remain UNVERIFIED; never label it verified ownership.

Stop on a failed check and report completed effects. Keep prior bundles/backups.
Do not discard new work during rollback. A source revert needs a new reviewed PR
and approval; the success-path signature does not authorize arbitrary recovery.

Preserve the merge-driver HOLD. Excluded work includes Stage-2 cutover,
HUMAN_APPROVAL collection, new runtime authority, `claim_safe` or
`consensus_grade` upgrades, and unrelated historical/application PRs. Report only
the measured continuity interval; no promise of future uninterrupted operation.
