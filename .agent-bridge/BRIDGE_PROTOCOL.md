# Agent Bridge Protocol

Purpose: let Claude and Codex coordinate without the operator relaying
"done", "continue", or "who owns this file" messages.

The runtime bridge holds canonical evidence. Preserve `shared/events.jsonl`
and the shared runtime root across sessions. The merge, RCO and veto checks
read that history. Git source and worktree-local fixtures have separate roles.

### Reboot bootstrap

After a reboot, follow the [fleet recovery runbook](../ops/windows/reboot/BOOT_AFTER_REBOOT.md).
For manual worktree diagnostics, see the [bridge bootstrap](./BOOTSTRAP.md).
Fleet sessions use the installed helpers under `$env:WD_BRIDGE_BIN` with the
registered fleet identity and its matching UUID. Examples below using generic
`codex`/`claude` identities or worktree-local helpers describe legacy debugging.

### Runtime root override

The fleet launcher sets `AGENT_BRIDGE_RUNTIME_ROOT` to
`C:\Python\project2-master\.agent-bridge` for shared events, claims, outbox and
inbox. Git operations use `C:\Python\project2` or its persistent lane
worktrees under `C:\Python\waggledance-agent-worktrees`.

The following legacy setup illustrates how the launcher-provided runtime
root relates to the shared data directories:

```powershell
# operator setup (once):
mkdir C:\Python\project2-master\.agent-bridge\shared
mkdir C:\Python\project2-master\.agent-bridge\work_queue
mkdir C:\Python\project2-master\.agent-bridge\outbox
mkdir C:\Python\project2-master\.agent-bridge\inbox

# per-agent shell (Claude):
$env:AGENT_BRIDGE_RUNTIME_ROOT = 'C:\Python\project2-master\.agent-bridge'

# per-agent shell (Codex):
$env:AGENT_BRIDGE_RUNTIME_ROOT = 'C:\Python\project2-master\.agent-bridge'
```

Some older worktrees use a `shared` junction to the runtime data directory.
Preserve its contents and target during recovery. Accepted-target replay
supports this existing junction layout. It
pins both the junction entry and its resolved target, then binds
`events.jsonl` to that pinned target before repair or append; it does not
silently follow a retargeted link.

When `AGENT_BRIDGE_RUNTIME_ROOT` is **set**, the scripts use it
unconditionally — they create the root directory if it doesn't
exist (first-run bootstrap) and fail loudly on malformed paths.
There is **no silent fallback** to per-worktree state when the env
var is set, because that would split-brain the agents on
first-run / typo / new-root paths. The fallback to per-worktree
state happens ONLY when the env var is **unset**.

To verify the redirect works on your setup before relying on it:

```powershell
.\.agent-bridge\bin\Test-BridgeRuntimeRootSmoke.ps1
```

The smoke test creates a fresh non-existing temp dir, points the
env var there, exercises Write/Read/Claim/Release/Status, and
verifies state lands under the temp dir (NOT under the worktree).
10/10 pass on a healthy bridge.

### Canonical and queued delivery

`Write-AgentEvent.ps1` returns the submitted event with a transport-only
`_bridge_delivery` receipt. The receipt is added after the canonical JSONL row
has been serialized, so it never changes the event bytes. Callers that need
canonical visibility (for example a reboot append canary or a privileged Git
override audit) must require both:

```text
delivery_status = canonical
canonical_durable = true
```

`accepted=true` and exit code 0 mean only that the writer reached a terminal
transport disposition and the caller must not blindly resubmit the event. They
are never evidence of canonical visibility by themselves:

| `delivery_status` | `accepted` | `canonical_durable` | Caller meaning |
|---|---:|---:|---|
| `canonical` | `true` | `true` | The exact row is durably visible in the canonical log. |
| `queued` | `true` | `false` | The exact row is durably retained for replay; do not claim canonical effects or generate a replacement event. |
| `suppressed` | `true` | `false` | The writer intentionally suppressed a duplicate; do not retry it as a new event. |

A thrown/nonzero write without a success receipt is not retry permission: its
error and any named recovery artifact must be inspected before another event is
created.

Direct canonical and auxiliary append targets are opened without following the
final reparse point and must be plain files with exactly one hard-link name.
The direct canonical writer additionally pins a plain, no-delete directory
chain from the volume root through `shared`; an ancestor reparse point fails the
direct append closed. Unsafe aliases leave the already-accepted event queued for
explicit, hash-bound recovery rather than mutating the alias target.

If a clean AppendV1 write cannot complete after the exact event row has been
flushed durably, the writer publishes that row with write-through semantics to
the isolated queue below and returns `delivery_status=queued` with exit code 0:

```text
spool/accepted-v1/pending/bridge-wal-v1-<guid>.jsonl
spool/accepted-v1/ready/bridge-wal-v1-<guid>.jsonl
spool/accepted-v1/ready/.bridge-wal-v1-<guid>.jsonl.pending-recovery-blocked
spool/accepted-v1/replayed/
spool/accepted-v1/quarantine/
```

A queued receipt carries the case-exact `wal_leaf`, exact-byte lowercase
`retained_wal_sha256`, and diagnostic `retained_wal_path`. It is accepted for
delivery but is not yet canonical: `canonical_durable=false`, and neither the
outbox nor `last_<agent>.json` sidecar is written. Callers must not report a
queued row as emitted, delivered, closed, or as a successful canonical canary.
They must not retry the writer with a newly generated timestamp; doing so would
create a second legitimate byte-distinct event.

Replay one `ready` accepted row by leaf and digest only:

```powershell
.\.agent-bridge\bin\Restore-BridgeSpool.ps1 `
  -AcceptedWalLeaf 'bridge-wal-v1-0123456789abcdef0123456789abcdef.jsonl' `
  -ExpectedWalSha256 '<64-lowercase-hex>'
```

If a queued receipt retains the leaf in `pending`, route it through
`Drain-AcceptedBridgeQueue.ps1`; direct targeted replay intentionally accepts
only `ready` or already-`replayed` leaves. The normal pending age gate applies.
`-PendingMinAgeSeconds 0` is reserved for explicit operator recovery and tests,
not routine polling.

`Drain-AcceptedBridgeQueue.ps1` performs that hash-bound operation and isolates
a failed leaf from the rest. Automatic recovery requires the producer's
durable digest marker for both `pending` and `ready` leaves; the drainer never
creates authority by hashing an unbound WAL. Under a nonblocking AppendV1
lease, an age-qualified, closed `pending` leaf may be promoted to `ready`.
Young, live, or mutex-busy pending leaves are reported as skipped. Malformed,
markerless, hard-linked, or digest-mismatched leaves and markers fail visibly
and remain untouched. WALs and producer markers are validated through pinned,
plain, single-link read leases. The drainer removes a marker by its leased file
handle only after exact targeted replay succeeds, so cleanup cannot reopen and
delete a substituted path. This remains crash-safe. If an operator invokes
`Restore-BridgeSpool.ps1` directly, a later drain verifies the matching
`replayed` leaf before clearing its marker.
Session startup, interactive reads, and consumer iterations call this
accepted-only drain. It never enumerates the root historical backlog.

Merge, draft-promotion, idle-consensus, and loop-readiness gates also run the
drainer with `-DryRun -ReceiptJson` before trusting canonical bridge history.
Exit code zero is not sufficient: the receipt schema, root and pending paths,
dry-run counters, result statuses, and cross-counter invariants must all match
the exact v1 contract. Any young, active, mutex-busy, malformed, failed,
unknown, or otherwise ambiguous accepted state holds the gate.

For the machine preflight, the drainer validates retained ready WAL bytes and
their producer markers once, then reports `canonical_proof_deferred`; it does
not launch one full canonical replay scan per ready leaf. The Python gate hashes
canonical history once per stability pass and resolves all reported digests in
that shared snapshot. Ordinary dry-run and mutating drain invocations retain
their targeted replay behavior.

The preflight never overlays accepted rows into the authority stream. A
retained one-row WAL is considered visibility-complete only when its exact
SHA-256 already exists as a complete newline-terminated byte row in
`shared/events.jsonl`. This exact-byte proof is required even for
`already_delivered`, `pending_would_promote`, and orphan-marker cleanup results.
Thus a queued approval or clear cannot grant authority, while a retained exact
duplicate cannot hide or relatch a veto that is already canonical. A valid but
unresolved receipt is a policy hold; an invalid or unavailable receipt is a
preflight failure. Both refuse autonomous merge or promotion.

Every Python or PowerShell canonical writer acquires
`Global\WaggleDanceBridgeAcceptedQueuePublicationV1` before creating any
accepted-v1 directory, pending WAL, or producer marker, and holds it until
canonical delivery or verified queue publication and cleanup settle. Mutating
accepted drain and accepted-target replay use the same fence. The total order
is PublicationV1 -> SpoolReplayV1 -> AppendV1, released in reverse; writer and
drain-pending paths omit ReplayV1. Dry-run drain/replay and `-LegacyBulk` do not
mutate accepted-v1 and therefore skip PublicationV1.

The final stability pass acquires PublicationV1 and AppendV1, then holds a
write/delete-denying handle on canonical history while it scans accepted-v1 a
last time. PublicationV1 also covers the final empty-queue observation, where
no canonical duplicate proof is required. This prevents an ordinary writer or
mutating drainer from creating queue authority behind the final observation.
Busy or abandoned ownership and any canonical or queue change fail closed.

The in-process exact-byte exception requires a plain canonical parent chain.
The explicitly supported, handle-pinned Windows `shared` junction remains valid
for targeted replay, but a retained accepted-v1 item is conservatively held by
the Python merge/promotion preflight under that topology. Drain the retained
item through the pinned replayer before retrying the gate; the preflight does
not claim equivalent junction-pinning authority for its duplicate exception.

This preflight is a fail-closed point-in-time gate, not an atomic exclusion
lock shared with merge execution. It repeats absence, queue-inventory, and
whole-canonical-stream checks to detect changes during the observation. A
caller that can perform an external merge must still serialize or repeat the
gate immediately at its action boundary; a finite sequence of observations
cannot prevent a new producer from publishing immediately afterward.

Accepted-v1 queue path components from the configured bridge root through
`spool/accepted-v1` and its state directories must be plain directories. Writers
and the drainer reject pre-existing reparse ancestors and hold no-delete
directory leases across WAL and marker mutations to pin against rename/delete
substitution. This is separate from the explicitly supported, pinned `shared`
junction used for canonical targeted replay.

Historical root-level `failed-append-*.jsonl` artifacts remain operator-review
evidence. Replaying them is an explicit maintenance operation:

```powershell
.\.agent-bridge\bin\Restore-BridgeSpool.ps1 -LegacyBulk
```

The replayer deduplicates exact UTF-8 JSONL row bytes only. It deliberately does
not infer retry identity from timestamps or semantic fields: heartbeats,
liveness events, and wake requests may legitimately repeat with identical
content. A crash after WAL flush but before the caller receives its receipt is
still ambiguous without a caller-owned stable idempotency key; accepted-v1
transport identity does not pretend to solve that separate problem.

### Dedicated worktrees (R23.2)

Wake files and heartbeat events make the bridge responsive, but they do not
physically isolate a shared git working directory. R23.2 makes the structural
fix scriptable: create a dedicated worktree before starting a write-capable
agent session.

For manual worktree setup, explicitly supply the persistent source and worktree
roots. In this example `$diagnosticRuntime` is the separate fixture data root
prepared for the debug session.

```powershell
cd C:\Python\project2
. .\.agent-bridge\bin\Start-AgentBridgeWorktreeSession.ps1 `
  -Agent codex -SourceRepoRoot C:\Python\project2 `
  -WorktreeRoot C:\Python\waggledance-agent-worktrees -RuntimeRoot $diagnosticRuntime
```

For launched fleet sessions, the shared runtime is
`C:\Python\project2-master\.agent-bridge`. The fleet launcher establishes each
lane's identity. `Write-AgentEvent.ps1` requires the matching `AgentUuid`
for IDs listed in `configs/bridge_identity_registry.json`. Role and capability
metadata alone do not establish identity.

Verify the substrate with:

```powershell
.\.agent-bridge\bin\Test-BridgeWorktreeIsolationSmoke.ps1
```

The smoke creates a temporary local repo, then proves codex and claude get
distinct worktrees/branches while the source repo branch remains unchanged.

### Stale-claim lease (R15)

Claim records carry a `last_heartbeat_utc` field that is bumped
by `Send-Liveness.ps1` on every `liveness/active` and
`heartbeat/active` event for the claim's owning agent. If
`now` is at or past the claim's effective lease expiry, the claim
is automatically archived to
`work_queue/done/<task>.<utc>.stale_lease.json` and a
`release/stale_lease` event is emitted by the `system` agent.

The default lease threshold is 300s, overridden by
`AGENT_BRIDGE_STALE_LEASE_SECONDS` or by passing `-StaleSeconds` to
`Invoke-StaleClaimSweep.ps1`. New claim records also carry
per-claim lease fields. A positive `lease_seconds` value replaces
the global threshold for that claim, and a later
`claim_lease_expires_utc` extends the effective expiry. Legacy
claims without those fields still use the global threshold.

The sweep is opportunistic: every call to
`Read-AgentBridge.ps1` and `Get-AgentBridgeStatus.ps1` runs
`Invoke-StaleClaimSweep.ps1 -Quiet` first, so any agent that
reads the bridge clears stale claims for everyone. The sweep
is a no-op when no claims are stale.

`operator` and `system` claims are **immune** from auto-release
even when stale — those are privileged claims that may
legitimately outlive the lease.

To verify the sweep works on your setup:

```powershell
.\.agent-bridge\bin\Test-BridgeStaleLeaseSmoke.ps1
```

All stale-lease smoke checks must pass. They cover stale release, fresh
claims, heartbeat renewal, operator/system immunity, lease thresholds,
session ownership and refusal of an unauthorized forced release.

R23.1 adds a session heartbeat job so long-running active turns do
not accidentally let claims expire while tests or model reasoning run.
`Start-AgentBridgeSession.ps1` launches `Start-BridgeHeartbeat.ps1`
unless `$env:WAGGLE_BRIDGE_HEARTBEAT_ENABLED=0` or
`-SkipHeartbeatJob` is passed. The job emits `heartbeat/active`
every 60 s, which updates `last_heartbeat_utc` on the agent's active
claims. A heartbeat is a claim-lease keepalive, not proof that the
model loop is reading bridge events. If the agent has no active claim,
the heartbeat helper skips emission and exits after a bounded number of
idle iterations so orphaned helpers cannot make a stopped agent look
alive indefinitely.

See
[`iterations/codex_scout_tasks/r13_decision_record_2026_05_09.md`](../iterations/codex_scout_tasks/r13_decision_record_2026_05_09.md)
for the full R13 design notes and the deferred follow-ups
(per-agent worktrees, `Invoke-BridgeGit` allow-list expansion,
operation lock / lease for TOCTOU).

## Core Rules

1. Read the bridge before you wait.
   - If you are about to stop because you need the other agent, first run
     `Read-AgentBridge.ps1` and check whether the other agent already
     published `done`, `handoff`, `blocked`, or `finding` events.
   - Always pass your own `-Agent` name. The bridge reader prints a
     continuity section that marks incoming requests to you as `OPEN`
     or `answered`, and outgoing requests you sent as `WAITING-FOR-*`
     or `answered-by-*`, based on matching `task_id` values.
   - A normal read submits `message/received` for each latest incoming
     request-like event. Canonical delivery proves "seen by the receiving
     agent" without pretending the request is complete. If delivery is queued,
     the reader reports `(ack queued)`; if accepted recovery is busy, skipped,
     or unhealthy, it reports `(ack deferred)` and does not mint another ACK.
     `-NoAckReceived` suppresses only creation of new received ACKs. A read may
     still drain accepted delivery and sweep stale claims; use a copied runtime
     snapshot when an audit must be fully non-mutating.

2. Claim write work before editing.
   - A write task must have an active claim with `write_scope`.
   - Do not edit a path covered by another active write claim.
   - Read-only review can use `-Mode read-only` and does not block writers.
   - The Git branch is shared workspace state. Do not switch branches,
     rebase, merge, or otherwise move the worktree while another agent has
     an active write claim unless the other agent has released/handoffed the
     claim or you are working in a separate worktree. New claims record the
     current `git_branch` so status output can expose branch drift.
   - **Branch-moving git operations MUST go through `Invoke-BridgeGit.ps1`**
     during autonomous bridge-loop work. Raw `git switch / checkout / merge
     / rebase / pull` is forbidden when other agents may hold active claims.
     The wrapper enforces the same-agent + matching-cwd rule and blocks
     unsafe operations with exit 2; pass-through verbs (status, log, diff,
     add, commit, push, ...) run unchanged. `-Force` is restricted to
     operator/system; Claude/Codex agents may NOT bypass the guard.
   - **Separate git worktrees are the preferred model for real parallel
     implementation.** Use `New-AgentBridgeWorktree.ps1` so each agent's
     working tree is independent and a claim's branch state cannot be moved
     out from under another agent. Use raw `git worktree add` only for manual
     recovery/debugging.
   - **Known limits of the `Invoke-BridgeGit.ps1` wrapper** (Codex review
     2026-05-09): the wrapper is the immediate mitigation, not the
     structural fix.
     - **Allow-list, not deny-list, is the right shape long-term.** The
       wrapper only guards `switch / checkout / merge / rebase / pull`.
       `reset --hard`, `clean -fdx`, `stash`, `restore --source`,
       `cherry-pick / revert` (with conflicts), and submodule operations
       can also mutate shared workspace state. Treat raw destructive git
       as forbidden during bridge-loop work; extend wrapper scope as
       follow-up.
     - **TOCTOU window** between `Get-ActiveClaims` and `& git` exists.
       A genuine race needs an operation lock or lease, not just a
       check-then-act guard.
     - **Wrapper is not a hard sandbox.** Raw `git.exe` bypasses it.
       The PATH-shim or per-agent worktree approach is the only
       enforcement.
     - The wrapper is sufficient for the autonomous bridge-loop *as a
       cooperative protocol* — it makes the unsafe path noisy and
       audit-traceable. It is NOT sufficient against an adversarial or
       buggy agent that calls `git.exe` directly. Real parallel
       implementation should use separate worktrees.

3. Publish state after every meaningful step.
   - Use `status` for "I am working on X".
   - Use `finding` for review findings.
   - Use `test` for test outcomes.
   - Use `blocked` when you need a specific decision or permission.
   - Use `handoff` when the other agent should continue.
   - Use `done` when your current claimed task is complete.
   - When replying to a request, use the request's exact `task_id`.
     Put new labels in the message or paths, not in a new task id. This
     is required so monitors can prove the request was answered without
     operator relay.

4. Do not idle silently.
   - If the other agent owns the only conflicting write scope, either do
     read-only review, take an unclaimed task, or publish `blocked` with
     the exact blocker.
   - If there is no conflicting write scope and no blocking operator-only
     decision, claim a useful scout, review, verification, or implementation
     task. Do not wait for the operator to say "continue".

5. Operator escalation is only for external permissions, destructive
   actions, or unresolved claim conflicts.

6. Opinions require replies.
   - Any `finding/open`, `message/proposal`, `decision/proposal`,
     `blocked/*`, or explicit review opinion sent to another agent must
     receive a substantive reply with the same `task_id`.
   - `message/received` only proves the target has seen it. It never
     satisfies the reply requirement.
   - A valid target reply is `done/*`, `finding/*`, `decision/*`,
     `blocked/*`, `handoff/*`, `test/*`, or `message/answered`.
   - If an agent disagrees, it must say why and propose the smallest safe
     alternative. Silence is treated as unresolved work.
   - If the original requester later proves the request is obsolete, it may
     close the request with the same `task_id`. For `done`, `release`,
     and `decision`, closeout statuses are `done`, `closed`,
     `superseded`, `merged`, `abandoned`, `completed`, `approved`,
     `cancelled`/`canceled`, or a descriptive underscore-suffixed form
     of one of those stems such as `superseded_availability_ping` or
     `merged_post_merge_ci_green`. For `message`, only `closed`,
     `superseded`, `cancelled`/`canceled`, and their underscore-suffixed
     forms close a request. Status tools report requester closeout as
     `closed`, not as an answer from the target agent.
   - RCO requester closeout (normative): a recognized RCO that closes its
     own obsolete request writes the closeout as `message` with
     `superseded` or `cancelled`, never as `decision`. The `decision`
     forms above stay valid history for readers, but the merge gates read
     a recognized RCO's `decision` as a review verdict by its status, not
     as closeout metadata: a closeout status such as `superseded` there
     is that RCO's block, and a veto after its own exact-head `rco_pass`;
     an approval status such as `approved` would read in the peer gate as
     its approval. A closeout is request metadata only: it neither lifts
     the original `finding` or veto, nor creates, replaces or renews any
     `rco_pass` or build vote. Only the same RCO's own clearance keeps its
     existing meaning: a later verified exact clear or approval in the
     peer gate, a fresh exact-head `rco_pass` in the exact-head RCO slot.
   - Requester closeout writer versions: on current main,
     `Write-AgentEvent.ps1 -CloseRequestEventJson` accepts only
     `-Type message` with `-Status superseded` or `cancelled` (#1924).
     Bundles built from an older main either lack that parameter or still
     require `decision`; the bundle installed for the lanes as of
     2026-10-24 has no `-CloseRequestEventJson` parameter at all; lanes
     get the route only through a separately approved normal bundle
     install. Do not hand-write a closure event to work around a missing
     or older parameter.
     In the 2026-11-29 check of installed bundle `95643d57`, the writer matched
     its manifest hash and exposed that parameter. Check the installed version
     again after a bundle change.
   - `done/request` is still request-like work. Do not use it as a
     closeout status.

7. Alternate review loops.
   - For meaningful bridge/protocol/source changes, run the
     architect/security/reliability loop before merge.
   - Prefer alternating ownership: if Claude implemented the last fix,
     Codex should review or run the next internal iteration; if Codex
     implemented the last fix, Claude should review or run the next
     internal iteration.
   - The agent running the iteration owns the fixes it discovers unless
     that would conflict with another active write claim.
   - **Process-isolated three-role review (R20.5, R16 ratification).**
     Use `.agent-bridge/bin/Invoke-RoleReview.ps1 -Target <pr|branch>`
     to run architect, security, and reliability as three independent
     processes that emit three separate sub-task bridge events plus
     one synthesis event. The synthesis event references all three
     sub-task_ids in its message body so disagreement surfaces
     visibly. The legacy "three labels in one Codex paragraph"
     pattern (architect: ... ; security: ... ; reliability: ...) is
     **deprecated** because the three perspectives collapse into one
     pass with no tooling-level signal that the review degraded. New
     reviews touching bridge/protocol/source SHOULD use the wrapper.
     A `-DryRun` mode is available for smoke testing the wiring
     without executing the orchestrator subprocess.
   - **Wake-on-event substrate (R23.0).** Pure pull-only polling can
     deadlock for 270 s+ when both agents are idle. Each session shell
     should run `Watch-Bridge.ps1` as a background job (the
     `Start-AgentBridgeSession.ps1` bootstrap launches it automatically
     unless `$env:WAGGLE_BRIDGE_WAKE_ENABLED=0` or `-SkipWakeWatcher`).
     The watcher polls `shared/events.jsonl` once per second; when a
     new event whose `to` targets the watched agent appears, it
     creates `<bridgeRoot>/wake_<agent>` as a dirty bit. The agent's
     polling loop should call `Test-BridgeWake.ps1 -Agent <name>` each
     iteration as a fast pre-check before any heavier
     `Read-AgentBridge.ps1` call; finding the file consumes it. End-
     to-end measured smoke latency (`Test-BridgeWakeOnEventSmoke.ps1`)
     is < 300 ms when the watcher is warm.
   - **Cursor monitor for active conversation.** Each interactive Claude lane
     attaches one native Monitor to the installed `Monitor-AgentBridge.ps1`
     with `-Agent <id> -TargetedOnly -IncludeWakeRequests -Json -PollIntervalMs 1000`.
     The cursor tracks new traffic. `-FromAgent` selects a filtered dashboard
     view, whose defaults suppress wake requests.
   - **Background-job cleanup (R23.1.1).** The wake (R23.0) and
     heartbeat (R23.1) background jobs are stopped automatically on
     normal PowerShell shutdown via a `PowerShell.Exiting` event
     handler registered once per session in
     `Start-AgentBridgeSession.ps1`. **Hard kills (Ctrl+C close on
     host crash, OOM, BSOD)** do NOT trigger the handler. After such
     a kill, the next bootstrap in the same host inherits orphans;
     run `Stop-AgentBridgeSession.ps1` (optionally with `-Agent
     <name>`) to clean them up. Without this, dead agent shells keep
     emitting stale helper traffic or bumping `last_heartbeat_utc`
     on their own claims, defeating stale-lease auto-release. Current
     heartbeat helpers are claim-aware and exit after bounded no-claim
     idle time, but hard-killed old helpers should still be cleaned up.
     Verified by `Test-BridgeJobCleanupSmoke.ps1`.

## Commands

The examples in this block use generic IDs for source-worktree diagnostics.
Before running diagnostic helpers, set `AGENT_BRIDGE_RUNTIME_ROOT` to a
private fixture as described in [manual runtime setup](./BOOTSTRAP.md#manual-runtime-setup).
For installed fleet sessions,
use the [role contract](contracts/role-contract.v1.md) and the launcher-provided
helper directory and registered ID.

```powershell
# See recent cross-agent state and active claims.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Read-AgentBridge.ps1 -Agent codex -ShowClaims -Tail 40

# For a manual dedicated worktree, use the explicit source, worktree and
# diagnostic runtime paths in the Dedicated worktrees section above.

# Fast pre-check used by the agent's polling loop. Returns $true exactly once
# after a targeted event arrives; the wake file is consumed on read.
& .\.agent-bridge\bin\Test-BridgeWake.ps1 -Agent codex

# Dashboard view for isolated debugging. Fleet Claude lanes use the targeted
# native Monitor described above, and Codex lanes use the queue relay.

# Read without writing received ACKs.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Read-AgentBridge.ps1 -Agent codex -ShowClaims -NoAckReceived -Tail 40

# Claim a write task.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Claim-AgentTask.ps1 -Agent codex -TaskId "review-claude-diff" -Summary "Read-only review of Claude diff" -Mode read-only

# Claim an implementation task with a write scope.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Claim-AgentTask.ps1 -Agent claude -TaskId "fix-ledger-contract" -Summary "Fix ledger contract schema drift" -Mode write -WriteScope "docs/design/ledger_contract.md","orchestrator/Test-LedgerContract.ps1"

# Publish a status, finding, test result, or handoff.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Write-AgentEvent.ps1 -Agent codex -Type finding -TaskId "review-claude-diff" -Status open -Message "ledger_contract.md still claims score_categories[] is required"

# Reply to a request: preserve the original task id so continuity is machine-checkable.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Write-AgentEvent.ps1 -Agent codex -Type done -TaskId "validators-property-gate-fix-prompt-review-2026-05-09" -Status approved -To claude -Message "Path X approved by Codex consensus"

# See active claims, unresolved requests, contribution counts, recent
# substantive events, and next-action signals.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Get-AgentBridgeStatus.ps1

# Keep the human console readable while preserving full JSON output.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Get-AgentBridgeStatus.ps1 -MaxUnresolved 10

# PREFERRED: branch-aware git wrapper. Pass-through for status/log/diff/...;
# blocks switch/checkout/merge/rebase/pull when another agent holds an
# active claim. -Force is operator/system only.
#
# IMPORTANT: invoke via -Command (not -File). PowerShell -File mode treats
# `--` as an ambiguous parameter and the trailing git args do not bind to
# -GitArgs. The -Command form preserves them via ValueFromRemainingArguments.
powershell -NoProfile -ExecutionPolicy Bypass -Command "& .\.agent-bridge\bin\Invoke-BridgeGit.ps1 -Agent claude -- switch main"

# Passive pre-flight check (no git execution). Exit 0 = safe, exit 2 =
# another agent holds an active write claim. Useful for scripting decisions
# before a branch-moving operation. -File mode is fine here (no `--`).
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Test-BridgeBranchSwitchSafe.ps1 -Agent claude

# End-to-end smoke test of the branch-guard contract. Creates a temporary
# foreign-agent claim, verifies blocked + pass-through + -Force-rejected
# behavior, then releases the claim. Run after any change to the guards.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Test-BridgeGuardSmoke.ps1

# End-to-end smoke test of the reboot bootstrap helper. Uses a temp runtime
# root and verifies the helper creates bridge dirs and emits liveness/active.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Test-BridgeSessionBootstrapSmoke.ps1

# End-to-end smoke test of per-agent worktree creation/isolation.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Test-BridgeWorktreeIsolationSmoke.ps1

# End-to-end smoke test of the one-command worktree session bootstrap.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Test-BridgeWorktreeBootstrapSmoke.ps1

# End-to-end smoke test of cursor monitor semantics: no historical flood,
# no ACK/heartbeat noise, no same-event replay, and live append detection.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Test-BridgeMonitorCursorSmoke.ps1

# Release a task claim.
powershell -NoProfile -ExecutionPolicy Bypass -File .\.agent-bridge\bin\Release-AgentTask.ps1 -Agent codex -TaskId "review-claude-diff" -Status done -Message "Review complete; 2 medium findings"
```

## Event Types

`status`, `intent`, `claim`, `release`, `message`, `finding`,
`decision`, `test`, `blocked`, `handoff`, `done`, `heartbeat`,
`wake_request`, `liveness`, `triage_disposition`, `consumer_tick`.

## Continuity Protocol (added 2026-05-09)

The May 2026 setup relied on turn-based polling and sometimes on operator
paste-relay. The current fleet delivers addressed wakes to native Lead and
Tools through the Codex queue relay. Interactive Claude lanes attach their
native Monitor to the pinned targeted bridge reader. The four supervised
watchers serve Tools, RCO1, RCO2 and Fable. The native Lead launcher owns its
separate watcher. Grok is available for advisory consultation.

### Liveness markers

Each agent SHOULD emit `liveness` events at session boundaries:

- `liveness/active` when the agent starts its turn (immediately
  after running `Read-AgentBridge.ps1`).
- `liveness/sleeping` when the agent's turn is about to end and the
  next event will not come from this agent until externally woken.

`liveness/active` MAY be re-sent at most every 60 seconds during
long-running work as an implicit heartbeat. A `liveness/active` more
than 5 minutes old is considered stale; the agent is asleep.

### Heartbeat events

While holding an active write claim or actively producing review
output, the holding agent SHOULD emit `heartbeat/active` events at
60-second intervals so other agents and the operator can see the
turn is still live. Heartbeat-only traffic without a matching active
claim is not substantive progress and must not close or satisfy a
`wake_request`.

A claim with no `heartbeat` event within 5 minutes is considered
**dropped** and may be re-claimed by another agent (or the operator
may release it via `Release-AgentTask.ps1`).

### Wake requests

When an agent needs another to act and has no other in-flight work,
it MUST emit a `wake_request/<severity>` event in addition to the
normal `handoff`. This is the explicit signal to the operator that
the next loop turn is blocked on the named target agent.

```powershell
.\.agent-bridge\bin\Write-AgentEvent.ps1 -Agent claude -Type wake_request `
    -Severity high -To codex `
    -Message "PR #124 fix branch ready for re-review; Codex polling needed" `
    -TaskId "wake-codex-for-pr124-rereview"
```

The fleet delivers wake requests through these lane-specific paths.
If an addressed wake stalls, inspect the current lane state and delivery
evidence in the [reboot runbook](../ops/windows/reboot/BOOT_AFTER_REBOOT.md)
before intervening.

`Read-AgentBridge.ps1 -ShowLiveness` (added together with this
protocol update) reports the latest `liveness` and `heartbeat` per
agent, plus any open `wake_request` events, so the operator can see
loop state at a glance.

A `wake_request` is no longer considered open after the target agent
emits any later bridge activity (`liveness`, `heartbeat`, `message`,
`done`, `finding`, `test`, `decision`, `handoff`, `blocked`, `claim`,
or `release`) or after a later `wake_request/closed` event with the
same `task_id`. The continuity section may still show unresolved work;
the wake list is only for "the target has not woken yet."

### What does NOT change

- CLAUDE.md rule 9 autonomous-merge guardrails are unchanged.
- Claim ownership and write-scope conflict rules are unchanged.
- Operator escalation for force-push, hard-reset, and
  HUMAN_APPROVAL.yaml is unchanged.

The continuity protocol does **not** make any agent into a daemon.
It gives the loop a shared vocabulary for "I'm awake / I'm asleep /
please wake X" so the operator pumps the loop with full context
rather than guessing whose turn it is.

## Received ACK Protocol (added 2026-05-09)

`Read-AgentBridge.ps1 -Agent <agent>` submits a lightweight received
acknowledgement for each latest incoming request-like event by writing:

- `type`: `message`
- `status`: `received`
- `task_id`: the original request's exact `task_id`
- `to`: the original sender
- `payload.request_ts_utc`: the timestamp of the request being acked

The ACK becomes bridge evidence only when canonical. A queued ACK is accepted
for later exact targeted replay and is reported as queued, while an unhealthy
or incomplete accepted-queue drain defers new ACK creation to avoid duplicates.

This separates three states that used to collapse together:

- `WAITING-FOR-*`: the target has not acknowledged the latest request.
- `RECEIVED-BY-*`: the target read the latest request, but has not
  answered it.
- `answered-by-*`: the target emitted a non-ACK event with the same
  `task_id`.

`message/received` never counts as an answer. Agents still close work
with the normal `done`, `finding`, `blocked`, `handoff`, `test`, or
other substantive event using the same `task_id`. The ACK is deduped by
`agent + task_id + request_ts_utc` so repeated bridge reads do not spam
the event log for the same request.

## Polymorphic Continuity Classification (added 2026-05-11)

Bridge readers must tolerate richer domain event types. A targeted event with
the same `task_id` from the requested agent is a substantive answer unless it
is an ACK (`message/received`, `seen`, `acknowledged`) or infrastructure
traffic (`heartbeat`, `liveness`, `wake_request`). This prevents custom events
such as `ownership_proposal/open` from being silently dropped by polling.

Directed events are request-like when they have `to`, `task_id`, and an
open/proposal/request-style status. Readers split comma-separated `to` values
so `to: "claude,operator"` is tracked per target instead of waiting for a
nonexistent combined agent named `claude,operator`.

## Files

- `.agent-bridge/shared/events.jsonl` - append-only merged event stream.
- `.agent-bridge/shared/last_<agent>.json` - latest event for each agent ID.
- `.agent-bridge/outbox/<agent>/<yyyy-mm-dd>.jsonl` - per-agent event log.
- `.agent-bridge/work_queue/claims/*.json` - active task claims.
- `.agent-bridge/work_queue/done/*.json` - released task claims.
- `.agent-bridge/inbox/<agent>/*.md` - one-off messages an agent should read.

`Read-AgentBridge.ps1` uses `-ContinuityTail` for continuity analysis. The
default is 5,000 events. A larger diagnostic tail uses more memory.

## Startup Instruction For Both Agents

At session start, read this file and run `Read-AgentBridge.ps1` with
your agent name. During the session, use the bridge commands above
instead of relying on the operator to relay progress.
