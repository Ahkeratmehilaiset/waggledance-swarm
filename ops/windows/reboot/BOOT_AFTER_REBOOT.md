# WaggleDance: reboot recovery

Tools cold-start validation rejects an unresolved previous owner or local
`.pending` journal before CLI updates and lane startup. Preserve that
evidence and reconcile the interrupted attempt before restarting; a readiness
timeout does not establish that the previous work completed.

When the operator explicitly identifies unrelated Codex/Claude sessions, an
individual restore can pass `-ExternalSessionsPath <absolute-json-path>` and
`-ExternalSessionsHash <SHA256>` to `start-wd-all.ps1` (including `-Auto`). The
`wd.external-agent-sessions.v1` snapshot contains `expires_at_utc` (within 24
hours) and `processes`: exact `pid`, `name`, `process_start_utc`,
`executable_path`, and `command_line` values from the reviewed process snapshot.
These sessions remain external and are never adopted or stopped. A changed
process lifetime, changed snapshot, expired approval, or same-lane launcher
still blocks startup. Without the explicit parameters, only an external runner
listed in the verified fleet manifest's `external_native_runners` may be
discovered automatically. Its exact executable and full command must match;
each launch captures and rechecks its current PID and creation time, plus the
child's exact executable and bounded command prefix. No PID is persisted as an
approval. Unknown, ambiguous or changed identities still block startup. An
external runner upgrade that changes its approved path needs a reviewed manifest
update, not a broader process exemption.

Apply checks Codex, Claude Code and Grok CLI updates before starting fleet
workers. A live native process can defer its provider's update. `-SkipCliUpdate`
skips the updates. A Codex or Claude update failure stops restore. A Grok-only
update failure is recorded and the other lanes continue.
This does not reorder unrelated Windows autostarts: an external job that already
started can legitimately defer its provider's update.

The opt-out read-only conversation monitor is requested before worker startup,
so it can show partial or failed restore. Opening the monitor does not mean that
the fleet is ready. `-NoBridgeConversation` suppresses it; DryRun opens no window.

The single-command reboot entry point is:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-all.ps1 -Auto
```

Run `-Auto` from a non-elevated PowerShell after Windows sign-in. The wrapper
requests UAC elevation for fleet preflight and restore. After a successful
DryRun and Apply, the original Limited process bootstraps Tools and the four
supervised bridge watchers. Starting `-Auto` in an elevated shell is refused.

Cold-start preflight resolves each native lane's saved conversation before CLI
updates or scheduler changes. Lead uses its reconciled recorded Codex thread ID
in the normal Codex terminal. RCO1, RCO2 and Fable resume
the newest **named lane conversation** in their own canonical worktree with
`claude --resume <exact-UUID>`; they never use account-wide `--continue` or fork
the conversation. Selection uses the first main-thread timestamp, not file
modification time. Conflicting, incomplete, or ambiguous named history stops
preflight instead of silently opening an empty conversation. A genuinely empty
history starts the initial visual bootstrap once.

An operator may deliberately start one interactive Claude lane (RCO1, RCO2 or
Fable) in a **new conversation** instead, for example for a new-session canary.
First read the exact conversation the default launch would resume, then name it:

```powershell
$Old = '<exact lowercase UUID printed as resume: by the plain -DryRun>'
$Reason = '<why this lane starts a new conversation>'
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-agent.ps1 -Agent claude-rco-2 -DryRun
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-agent.ps1 -Agent claude-rco-2 -FreshSession -SupersededThreadId $Old -FreshSessionReason $Reason -DryRun
powershell -STA -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-agent.ps1 -Agent claude-rco-2 -FreshSession -SupersededThreadId $Old -FreshSessionReason $Reason
```

`-FreshSession` runs every normal resume check first, so conflicting, incomplete
or ambiguous named history still stops the launch. It then refuses unless
`-SupersededThreadId` equals the conversation the default launch would resume,
both before bridge bootstrap and again just before the CLI starts; it also
refuses when there is no recorded conversation, for Lead, Tools, managed lanes
and with `-RecoverInteractive`, `-RetireManagedAttempt` or
`-CheckManagedAdmission`. The CLI starts without `--resume`, with the full
initial startup prompt and visual bootstrap plus a fixed note naming the
superseded UUID. The handshake and `-DryRun` output record `fresh_session`,
`superseded_thread_id` and `fresh_session_reason`; the bridge target-state event
records `fresh_session` and `superseded_thread_id`, and `native_thread_id` stays
empty exactly as on a first launch. The old transcript is neither moved nor
changed. The new conversation carries the lane name, so the next plain launch
resumes it. No fleet launcher passes this switch; it is one lane, one explicit
operator command.

Every interactive Claude launch, a default resume as well as `-FreshSession`,
refuses before bridge bootstrap while the lane already has a live launcher or a
native CLI under one. It runs the same availability check as managed lanes and
native Lead: a native `claude.exe`/`codex.exe` without verified launcher
ancestry also stops it unless it is an operator-approved external runner. Close
the old lane session first; the refusal never stops or adopts it.

The continuation turn checks compact state and live bridge claims, then resumes
the latest unfinished authorized work. Completed effects are reconciled before
retrying; cancelled work and explicit operator pauses/HOLDs stay stopped.
Native Lead and Tools use the same automatic bridge relay: the wrapper polls its
targeted wake sentinel once per second and uses
`codex queue --thread <saved UUID> --message <notification>`. For Lead the relay
runs inside the Lead launcher. In generations containing the native Lead
producer change (#1856), the launcher starts its own session-owned
`Watch-Bridge.ps1` watcher (`SkipWakeWatcher = $false` for native Lead).
WD-Supervisor does not create a Lead watcher on that path. Disabling the
supervisor therefore does not disable a verified running session producer;
its lifetime belongs to the Lead launcher. The supervisor keeps a sole
existing external Lead watcher until a new-generation session producer can be
verified, so a later relaunch may temporarily leave both producers running.
Retirement requires the separately verified launcher-side retirement path,
not an unverified "Running" flag or a PID-only stop.

An older already-running Lead launcher may still have `SkipWakeWatcher = $true`.
Installing new files does not update that session or its inherited pins. If it
has no external watcher, it still receives no idle bridge wake and needs
operator input. Before a cold install containing #1856, follow the approved
canary runbook's L1 sequence (current-generation `start-wd-all.ps1 -DryRun`,
then `-Auto -SkipCliUpdate` from a non-elevated shell, including the Tools
handoff) or its explicitly selected L2 relaunch. Do not infer readiness from
the new source alone or silently repin a live session.
`.codex-audit/wd-turn-loop/native-bridge-wake.json` in the Lead worktree records
the last delivery. Codex receives the notification while idle and serializes it
behind an active turn. Window focus and minimization do not affect delivery.
Operator messages and `/model` continue to use the normal Codex UI.

Wake bursts are coalesced over five seconds. The relay moves the sentinel to an
owned snapshot and records submission before invoking Codex. A confirmed queue
receipt consumes that snapshot; newer wake writes remain for the next delivery.
An uncertain queue result stops automatic delivery with evidence preserved,
rather than replaying an ambiguous attempt. Queue acceptance is not task
completion. The exclusive relay lock prevents concurrent delivery helpers.

Tools uses `conversation_surface=native_terminal`: the Limited supervisor opens
one Windows Terminal window named `codex-tools-1`, running normal Codex with its
recorded conversation UUID and workspace-write permissions.
The launcher holds the existing Tools ownership lock for the terminal lifetime.
The former custom UI and its Automation toggle are inactive on this path. The
saved conversation and interrupted-work evidence are preserved; unresolved
attempts still block a replacement. A live Tools process from another generation
requires a controlled handoff, rather than automatic process termination.

Tools readiness v3 means `terminal_ready` with scope `native_cli_only`: the
wrapper and native process identities match. It does not claim a completed model
turn or ongoing task progress. Check those in the visible terminal and bridge
evidence. Closing Codex ends this Tools session. `/model` remains available.

## Model selection and capacity

The installed native lanes use `model=native` and `effort=native`. These are
launcher policy labels, not model IDs: neither label is passed to the provider.
The launcher omits model/effort overrides and resumes the exact conversation;
the CLI applies its saved conversation/settings and current provider defaults.
Changing models in the native UI no longer competes with a hard-coded reboot
model. New provider-supported models do not require editing the launcher.
Actual model and effort must be observed from native telemetry, not inferred
from a handshake's requested policy. Explicit model/effort pairs remain
supported in a committed fleet configuration, with the same identity and
permission checks. Dynamic selection is not enabled on legacy managed paths.

This does not create quota capacity. Native authentication and rate-limit
errors remain errors; selecting another model does not prove a different quota
pool. Existing quota monitoring and disabled idle cron remain in force. This
release does not claim automatic cross-provider task handoff or quality-verified
quota-based model switching. A failed or blocked turn is never a completed task.

The reusable PowerShell result validator is shipped as the manifest-pinned
`tools-bootstrap/.agent-bridge/bin/CheckedPowerShellResult.ps1`. Dot-source the
file under the verified `WD_BRIDGE_BIN` and use `Invoke-CheckedResult` for a
PowerShell result contract; check a native child's exit code immediately inside
the callback. An old `$LASTEXITCODE` is not the result of a PowerShell function.

Already-live lane wrappers are identified using their original deployment hash,
including wrappers whose process command line omits `-ManifestPath`. CLI binary
changes after launch or other identity mismatches still require a controlled
handoff; a launch plan must never guess that a conflicting process is disposable.

The elevated child of `-Auto` keeps a transcript under
`C:\Python\wd-reboot-runtime\elevated-auto`. If the elevated process fails, the
parent PowerShell prints the transcript tail and its exact path.

Its non-mutating verification mode is:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-all.ps1 -DryRun
```

Without a mode switch the launcher defaults to byte-inert DryRun. Direct
`-Apply` omits the Limited bootstrap for Tools and the four watchers. Use the non-elevated `-Auto`
wrapper for the complete restore. Leave the native windows open after recovery.
Lead and Tools use separate Codex conversations. RCO1, RCO2 and Fable each
use their own Claude conversation. The native Lead launcher owns its watcher.

Legacy Tools local-window readiness v2 reports verified transport availability separately
from native checkpoint progress. An open window is not evidence of useful work.
In legacy headless mode, readiness v1 follows the first tick, which can take
several minutes. During the bounded readiness wait, `-Auto` prints progress every
30 seconds. A present but unattested record is a launcher/process-identity problem.
The colored read-only bridge monitor is requested before worker startup.
Use `-NoBridgeConversation` only when deliberately opting out of that extra view.
This separate colored monitor is the default operational bridge view. The bridge
tab inside either conversation GUI is currently an unconnected placeholder, not
an integrated monitor. Closing the Tools window ends that Tools session.

Restore requires the `WD-Supervisor` scheduled task to be Disabled throughout.
The non-elevated wrapper calls `WdBridgeLimitedBootstrap.ps1` after the elevated
restore returns. The helper runs `wd_supervisor.ps1 -Apply -BridgeWorkersOnly`
and verifies Tools and the watchers for Tools, RCO1, RCO2 and Fable.

Only for legacy interactive Lead configurations without `native_resume_policy`, after the
`codex-lead-1` lane has completed its bridge-bootstrap
handshake, the restore also reconciles exactly one separate Codex prompt-watcher
window. It targets only the terminal title `codex-lead-1` and runs the bundled,
hash-verified `Watch-CodexPrompts.ps1` with `-AllowAll -NoAllNighter`. This is
intentionally dangerous: `-AllowAll` bypasses both that script's command
allowlist and denylist and can approve any Codex command prompt it recognizes
after the desktop-idle guard permits input. Keep the prompt-watcher window open
only while this unattended behavior is intended. Claude lanes already use
`--dangerously-skip-permissions`, and Tools uses approval policy
`never`; neither receives a UI prompt watcher.

DryRun verifies the prompt-watcher script and reports whether it would keep or
launch the single Lead watcher. A non-canonical Lead watcher or more than one
watcher targeting `codex-lead-1` is an ambiguous conflict and stops recovery
before CLI updates or process launches. The prompt watcher is separate from the
four supervised bridge watchers. The native Lead default
does not launch this UI approval watcher; a pre-existing watcher blocks the
Lead startup until it is deliberately closed through a controlled handoff.
Failure to materialize a
new watcher window after all lane handshakes is non-fatal: the launcher warns,
leaves unattended Lead prompt approval disabled, and still completes the
verified fleet restore. A later `-Auto` run reconciles the watcher again.

The DryRun includes the supervisor's byte-inert watcher plan. A single stale
watcher is replaceable only when its command tuple, identity, runtime root,
bundle-generation path, deployment manifest, and script hash all verify. Any
unverified or duplicate watcher, persistent replacement marker, or busy
reconciliation mutex blocks watcher and Tools reconciliation and fails the
launcher before CLI or Grok mutation. The supervisor still enforces the
merge-driver HOLD before returning that conflict.

The restore checks the fleet before launching workers. Apply checks Codex,
Claude Code and Grok CLI updates, resolves the Grok CLI's provider-default
model when available, and resumes each verified persistent C-drive worktree at
its current branch and HEAD. The committed branch/HEAD remains a recorded
deployment baseline. Recovery never
fetches, checks out, resets, creates a branch, or creates a replacement
worktree.

The fleet manifest selects native model and effort for Lead, Tools, RCO1, RCO2
and Fable. Operators select the model in the native UI or user settings.

Lead's local conversation explicitly preserves its approved full-access/never
workflow through the pinned `existing_interactive` permission setting. This is
visible in the window and does not grant new task, merge or deployment authority.
Its reviewed Codex configuration fingerprint is checked at launcher admission
and again immediately before native dispatch; it is not continuous runtime policy
revocation after the process starts.
Tools keeps workspace-write/never with network access; Codex protected-Git paths
remain protected. Read-only reconciliation never inherits Lead full access.
See `docs/architecture/BRIDGE_OPERATOR_CONVERSATION_V1.md` in the source repository
for pending-work recovery and the difference between transport and completed work.

Durable bridge state, compact lane checkpoints, current Git worktrees, and
pushed savepoints are the resume substrate; a provider transcript is not the
authority. Each lane's first local resume record is
`<worktree>\.codex-audit\wd-current-state.json`. Lanes update it atomically with
`C:\Python\Write-WdLaneCurrentState.ps1` after every bounded slice. Large
Markdown handoffs remain audit history and are read only as fallback when the
compact state is missing, inconsistent, or insufficient for a named historical
fact. A green checkpoint must still be saved with `tools/savepoint.ps1`, because
no launcher can reconstruct bytes that were never durably written before a
power loss.

The dated `WD_CURRENT_REBOOT_STATE_20260725.md` is retained as historical
evidence but is no longer a default startup input. Startup reads the current
pointer, compact lane state, live bridge next action/claims, fleet roles, lane
prompt, and `WD_SWARM_PARALLEL_POLICY_V1.md` before considering old handoffs.
The launcher also requests a bounded Mind status read. Its result is advisory
(`authority=none`), and refusal of that read lets the lane continue.

The parallel policy keeps independent work moving on separate axes: Lead owns
core integration, Tools owns tooling/tests/docs, RCO1 and RCO2 perform
independent exact-head reviews, and Fable owns a disjoint producer slice. The
Lead maintains ready work for each available lane. Same-file edits, promotions,
merges, deploys, and exact-head dependencies remain serialized. Tools keeps one
bridge identity but may parallelize read-only discovery and file-disjoint test
processes inside one tick; only its parent consumer claims work and emits bridge
events. Existing evidence is reused only when SHA, relevant files, command,
configuration, and material environment inputs match exactly.

The pinned parallel policy records an earlier source state. The queueing Grok
lock and requester binding are on main since PR #1810. The review fallback
exists in source and defaults off. An ordinary advisory consultation grants
no vote. DUAL-RCO means two distinct eligible recognized reviewers. RCO1 and
RCO2 are provisioned here, while RCO3 is recognized but unprovisioned.

The hook installer example in the pinned policy lists only the lane options.
`Install-WdClaudeCapacityHooks.ps1` also requires the worktree, manifest path,
manifest SHA-256 and expected settings SHA-256. It reports a plan unless
`-Apply` is specified.

The near-term sequence in `WD_SWARM_TARGET_STATE_V1.md` dates to 2026-08-21.
The launcher now checks canonical append per lane and verifies the installed
commit-addressed bundle. The bridge SLO and 100 real queries require separate
measurement evidence.

Read-only fleet parallelism/status view after restore:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\Get-WdSwarmParallelStatus.ps1
```

It reports compact checkpoint health/age, lane task/status, exact-HEAD match,
pending bridge wake sentinels, runnable lanes, and exact duplicate write-scope
claims. It never acknowledges traffic or mutates bridge/Git state.

Each native interactive Claude lane disables **session-only** cron after
restart with manifest-pinned command-line settings (`CLAUDE_CODE_DISABLE_CRON=1`).
Existing cron jobs stop firing without deleting their history. Empty-queue polling
must not consume model turns. Keep a dynamic `ScheduleWakeup` only for actual pending
work or a known quota reset, then verify configured and actually-fired evidence.
Neither a timer nor a native Monitor interrupts a running or hung turn.

Each interactive Claude lane also attaches one native `Monitor` tool to the
pinned `Monitor-AgentBridge.ps1 -Agent <lane> -TargetedOnly -IncludeWakeRequests
-Json -PollIntervalMs 1000`. The flag matters: the dashboard default suppresses
wake requests. Establish the monitor before the first inbox read. Every cron
and monitor turn checks new addressed work before considering a no-op, even if
an idle one-shot is pending. A future idle timer never covers an unread request.
Use the pinned Raw reader for full payloads; report errors instead of bypassing
it with direct log reads. Process presence and configured schedules alone are
not proof that messages reach a model turn.

A successful `-Auto` reports process-current Tools and watchers.
`Test-WdBridgeResponsiveness.ps1` is the separate response check. It sends a fresh bounded request to Tools, RCO1, RCO2 and Fable through the
canonical bridge and verifies full-payload correlation, a computed answer,
UUID and current session/run within five minutes. Missing/invalid replies
fail the response check. The result is
`C:\Python\wd-reboot-runtime\bridge-functionality-current.json`; each run
first replaces any old success with a non-passing checking record. Lead's
native terminal identity is verified separately; Grok is not polled or charged.
The same script is the post-install bridge release acceptance check. A staged
or installed bundle without a new passing response report is not a verified
runtime release. Read-only dry runs do not send these requests.

CLI updates are checked independently per provider. An existing Codex native
session defers only `codex update`; an existing Claude native session defers
only `claude update`. The corresponding `codex.update_status` or
`claude_code.update_status` records `deferred_live_sessions`; an idle provider
may still be updated. Repeated `-Auto` calls must not replace a binary
underneath an attested live session. Fleet Claude child processes also
set `DISABLE_AUTOUPDATER=1` locally so the fleet updater owns binary changes.
This does not change the operator's global Claude settings.

Keep turns bounded. On a no-op monitor or dynamic-loop turn, confirm the
existing dynamic one-shot from its recorded scheduler receipt and leave it unchanged. Do not rearm
merely to end a turn: even remaining-time rearming can round the target forward
one minute per call. Schedule only when no one-shot remains or a real scheduling
change requires it, and record the scheduler's confirmed target in compact state.
Native cron tools are unavailable; never create a replacement idle backstop.
After a one-shot actually fires and its slice finishes, choose one new future
eligibility deadline and record the confirmed target. A pending wake that goes
missing before it fires instead recovers its existing confirmed target. If that
target is already due, read the bridge and execute the eligible slice now.
The launcher's current scheduling instruction supersedes legacy role-prompt
self-pacing clauses only; it does not change role permissions or task authority.

An explicitly managed lane uses a launcher-owned runner instead of an interactive
CLI prompt. Without a conversation surface this is `Invoke-WdLaneTurnLoop.ps1`;
the managed Codex Lead's `local_window` selects
`Invoke-WdCodexConversationLoop.ps1` and `Show-WdOperatorConversation.ps1`.
All three scripts are hash-pinned and loaded from the verified byte snapshots.
The conversation window requires an STA PowerShell host, which the fleet
launcher supplies. Each managed Lead turn has a deliberate 3,600-second
wall-clock limit. Turn receipts and local diagnostics are under the worktree's
`.codex-audit/wd-turn-loop/`. It must not also create a competing native cron.
A valid fresh task-blocked checkpoint keeps future wakes/backstops available;
waiting for a peer or CI does not finish that task or disable the lane. Missing
or invalid receipts and ambiguous/crashed turns still require reconciliation
before another model turn.
The default Lead is now `interactive` with `conversation_surface: none`.
It opens the standard Codex terminal with its saved or default model and
reasoning level. The operator can change them with `/model`. No custom Lead
window or UI approval watcher starts. Native permissions preserve the previously
approved `danger-full-access` / `never` posture.

When `.codex-audit/wd-turn-loop/conversation.json` records a clean existing Lead
thread, the launcher uses `codex resume <exact-thread-id>` in the canonical
worktree. It never guesses with `--last`. Unresolved managed work blocks this
handoff, and the lane lease is held while the native terminal runs. Previously
delivered initial image/context is not replayed. Codex restores conversation
history in its own terminal. Bridge identity and pinned helpers are established
before native launch; the colored read-only bridge monitor remains separate.
Native startup does not attach the former managed wake consumer. Idle wake goes
only through the codex-queue relay described above, which needs a running
watcher for `codex-lead-1`.
RCO1, RCO2, Fable and Tools retain their independent sessions.

Do not edit an installed hash-pinned manifest in place. An already-open
interactive Lead is preserved: installing source files changes neither its
running launcher nor its relay, and does not transform that live session into a
managed one. See `docs/architecture/BRIDGE_WAKE_CONTINUATION_V1.md` and
`docs/architecture/BRIDGE_OPERATOR_CONVERSATION_V1.md` in the repo.
Deployed whole-fleet preflight checks native occupancy for a missing managed
lane before Apply changes other processes. The lane rechecks at launch; this
read-only check does not reserve ownership. Unresolved turn journals are checked
under the runner lease and can still stop a later turn. Fleet restore completion
proves bootstrap identity, not that a managed model turn has completed or that
an owner in termination hold is healthy. Inspect owner state and fresh receipts.
The status view reports configured and observed modes separately. Its
`configured_conversation_surface` is only a next-start setting;
`conversation_control_verified: false` does not assert a working GUI or RPC
channel from a manifest or bootstrap handshake. A retained
interactive Lead remains externally unsupported. Unknown native processes
must first be attributed to their owning sessions and deliberately closed after
saving their work, or relaunched through marked launchers. Do not kill or adopt
them merely to clear a launch guard, and do not delete unresolved turn journals.

### Operator-only inspection and retirement of an unresolved Lead attempt

If the old managed Lead is no longer live but its owner/pending journal blocks
startup, first ask the installed launcher for a byte-inert plan:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-agent.ps1 -Agent codex-lead-1 -RecoverInteractive -DryRun
```

After reviewing the printed pointer, pending record and 64-hex digest, start the
manual inspection only from an interactive Windows Terminal:

```powershell
powershell -STA -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-agent.ps1 -Agent codex-lead-1 -RecoverInteractive
```

This is a Lead-only, operator-explicit read-only inspection prompt. It verifies
the original managed/local-window/full-access configuration and config baseline,
canonical paths, bundle/CLI pins, a cold lane lease, owner/native inactivity and
the unresolved evidence. It rejects ambiguous PIDs, any live owner/native,
`-NonInteractive`/redirected input, and Codex/Claude/Lead-launcher ancestry. A
signed same-user, same-session Microsoft Windows Terminal is the narrowly allowed
boundary when that terminal's own parent has already exited. This is an advisory
same-user operator boundary plus typed confirmation below, not cryptographic
human attestation. The launcher holds the lane lease for the whole inspection.
It does not replay work, mutate the journal, fabricate a checkpoint, release a
claim, or establish whether an external effect occurred.

If inspection supports abandoning the uncertain attempt, copy the exact printed
digest, record a reason, and run the retirement plan before the real operation:

```powershell
$Digest = '<exact 64-hex review digest>'
$Reason = '<why this uncertain attempt is being abandoned>'
powershell -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-agent.ps1 -Agent codex-lead-1 -RetireManagedAttempt -ReviewedJournalDigest $Digest -RetirementReason $Reason -DryRun
powershell -STA -NoProfile -ExecutionPolicy Bypass -File C:\Python\start-wd-agent.ps1 -Agent codex-lead-1 -RetireManagedAttempt -ReviewedJournalDigest $Digest -RetirementReason $Reason
```

The real retirement command requires an interactive console and typing the
displayed first 12 digest characters. It recomputes the digest while holding the
cold lease, archives the original journal byte-for-byte to
`<worktree>\.codex-audit\wd-retired-conversations\<digest>\journal`, writes a
verified sibling `retirement-manifest.json`, and moves the runtime owner pointer
to sibling `runtime-owner-pointer.json` **last**. A failure before that final move
restores the journal when possible and leaves the original pointer blocking.
Existing/partial archives are never overwritten. The operation records an
operator-abandoned uncertain attempt; it does not assert success, prove effects
were undone, alter compact state, release/transfer bridge claims, or mark a bridge
task complete.

After successful retirement, use the ordinary fleet DryRun/Apply flow to create a
genuinely new managed Lead thread. It starts PAUSED and does not automatically
inherit the retired transcript or record. Before directing further work, paste
the printed manifest path, digest and reason into that window as advisory context.
This explicit human handoff is not new authority and does not make the old result
verified.

Before each lane invokes its model, the launcher verifies
`WaggleDanceSwarmAi.png` by its pinned hash and delivers that exact image once
in the lane session's initial model turn. Codex lanes receive it as the native
initial image input; Claude lanes must use their visual Read tool on the same
PNG before reading the bridge. The image remains the primary north-star and is
not replaced by a prose interpretation. It is direction, not evidence of a
current capability, and grants no capability or authority.

Each lane also writes one `target_state_manifested` status event and one
unaddressed `append_canary` for that reboot run through the manifest-hashed
writer. The canary must complete within five seconds. The launcher preserves
the frozen canonical prefix and requires the pre-existing spool inventory to
remain byte-exact through restore. `WD-Supervisor` stays Disabled. Failure
to append either event prevents that lane from launching.

The Grok provider default is the authoritative, non-hard-coded choice available
to this account after the CLI update. The resolver verifies that it occurs
exactly once in the provider's available-model list and records both the model
and exact high-effort invocation. It does not guess a “strongest” model from
version-like names.

The resolved Grok model and exact invocation examples are written to:

- `C:\Python\WD_GROK_MODEL_CURRENT.json`
- `C:\Python\WD_GROK_MODEL_CURRENT.md`

## Pinned bridge code package

Every reboot bundle carries the bridge communication code that lanes execute
after launch, so no session depends on a worktree-relative or mutable helper:

- `tools-bootstrap\.agent-bridge\bin\*` (all bridge PowerShell helpers);
- the `tools`, `waggledance`, `configs`, `sandbox`, `schemas` and `docs` files
  listed under `python_files` in `bridge-code-files.json`;
- `tools-bootstrap\python-wheels\*.whl`, the manifest's ten version- and
  SHA-256-pinned wheels, including pydantic, jsonschema and their dependencies;
- `tools-bootstrap\python-site\`, those wheels extracted without bytecode.

Every file is hashed in `deployment-manifest.json`. `BridgeCodeContext.ps1`
re-verifies the package before each lane or Tools launch: a missing file, a
hash mismatch, an unlisted file, a `__pycache__` directory or a bundle that
predates the package fails closed. There is no fallback to local copies.

The interpreter is the per-user `bridge_python.executable` from
`wd-fleet.json` (the same trust rules as the Tools lane: absolute `.exe`
under the per-user `Programs\Python` root, never WindowsApps, no reparse
points, sha256 recorded). Only its standard library is used; every
third-party import resolves inside `python-site`, and a launch-time import
smoke proves it.

The launcher exports only these discovery variables to the CLI process, and
the Tools consumer exports them to each `codex exec` tick. No `PYTHONPATH`,
`PYTHONSAFEPATH` or `PYTHONNOUSERSITE` reaches the model shell, so the task
worktree's own `waggledance` and `tools` imports, tests and development are
unaffected:

| variable | value |
|---|---|
| `WD_BRIDGE_CODE_ROOT` | `<bundle>\tools-bootstrap` |
| `WD_BRIDGE_BIN` | `<bundle>\tools-bootstrap\.agent-bridge\bin` |
| `WD_BRIDGE_PYTHON`, `WD_BRIDGE_PYTHON_SHA256` | pinned interpreter and its hash |
| `WD_BRIDGE_PYTHON_SITE` | `<bundle>\tools-bootstrap\python-site` |
| `WD_BRIDGE_GENERATION` | the bundle source commit |
| `WD_BRIDGE_PYTHON_WRAPPER` | `<bundle>\Invoke-WdBridgePython.ps1` |
| `WD_BRIDGE_BUNDLE_ROOT`, `WD_BRIDGE_RUNTIME_ROOT` | bundle directory; bridge data root |

Invoke bridge helpers through those variables, never through a
worktree-relative `.agent-bridge\bin` copy:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:WD_BRIDGE_BIN\Get-BridgeNextAction.ps1" -Agent <agent> -Json
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:WD_BRIDGE_BIN\Read-AgentBridge.ps1" -Compact
& "$env:WD_BRIDGE_PYTHON_WRAPPER" tools/bridge_next_action.py --agent <agent> --json
```

Python isolation exists only inside `Invoke-WdBridgePython.ps1`: it verifies
the tool and definition hashes, then runs the tool with `-S -B`, `PYTHONPATH`
set to the pinned code root plus `python-site`, `PYTHONSAFEPATH`,
`PYTHONNOUSERSITE` and `PYTHONDONTWRITEBYTECODE`, restores the process
environment afterwards and preserves the caller's working directory. Global
and user site-packages are never on its import path.
`Read-AgentBridge.ps1 -Compact` uses the wrapper automatically. The wrapper
keeps the tool's output on the pipeline and publishes its exit code as
`$LASTEXITCODE`; from a separate process call it through `-Command` and
forward that code. The
operator-owned role prompts under `C:\Python\wd-agent-prompts\` should be
migrated to the same forms. Git, build, test and merge commands keep the lane
worktree as their cwd; the pinned code root is never a task repository.

Staging a new generation without touching the live fleet:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File ops\windows\reboot\Deploy-WdRebootBundle.ps1 -StageOnly
```

`-StageOnly` materializes the pushed commit, downloads the pinned wheels with
`pip download --require-hashes` (or reads them from `-WheelSource <dir>` with
the same hash check), extracts the site with `--no-compile`, verifies the
commit-addressed directory recursively and returns before any machine
wrapper, data copy, state pointer, Grok resolve or task registration is
written. The running supervisor, its watchers and every live session keep
the previous generation. Activation is a separate, coordinated cold switch:
run the installer without `-StageOnly` only after the supervisor task has
been disabled and its current invocation has exited naturally, then verify
and re-enable. The installer's rollback is exception-only (a failed machine
write restores the timestamped backup under `C:\Python\wd-reboot-backups`);
it is not crash-atomic, so keep that backup inventory until the switch is
verified.

## Worker lanes: Grok Build and Antigravity (optional)

Two optional worker lanes, `grok-build-1` and `gemini-build-1`, are described by
`wd-worker-lanes.json` in the bundle. They are not fleet lanes. They have no vote, no
review slot, no merge, no wake watcher and no Mind read, and nothing in the fleet waits
for them. `wd-fleet.json` still pins exactly four windowed lanes.

`wd-worker-lanes.json` says `"enabled": true`, so `-Auto` opens the worker windows last,
from the same non-elevated window that starts the bridge watchers, and only after the
fleet restore succeeded. A dry run and a direct `-Apply` open none. An installed package
whose file says `"enabled": false` prints one line and opens no worker window.

The launch line of `grok-build-1` carries deny rules for what a worker lane never does:

- landing a change without the gate: `gh pr merge`, `gh pr close` and `gh api`;
- touching the login all lanes share: `gh auth`, `gh secret`, `gh variable`, and any git
  command that names the credential store;
- changing a branch on the remote other than by an ordinary push: a forced push in each
  spelling, a deletion, `--mirror` and `--prune`;
- publishing outside the pull request flow: `gh release`, `gh workflow`, `gh repo` and
  `gh gist`.

The vendor's guide says a rule applies in every permission mode, to each part of a command
chain and to a command given as text to another shell; the `shell:` line of the check below
is where the last of these is seen. A rule matches the text of a command. It does not catch a
command that is built at run time or run from a script file, and the rows that name one `gh`
subcommand also miss `gh.exe` and a full path to the program. The row for joined short
flags catches one letter before `f` (`-uf`), not two (`-vuf`). The rows cover shell commands
only: what a worker lane must never read is a rule of its role file, and no row prevents a
read. `gemini-build-1` gets no launch line from the fleet, so its deny list is kept in its
own Antigravity settings.

That the rows are on the launch line shows only that the program accepted them. Whether a
session applies them is seen in the lane's first task, before it gets any other work. The
lane runs each line below and reports on the bridge, line by line, one of three outcomes:
`refused` (by a rule), `asked` (the product asked in the window; the question is answered no)
or `ran`; a line with no observation is reported as `not observed`. A question answered no
is reported as `asked`, never as `ran`. Every probe is a help, usage or version form, so it
changes nothing if it runs. A refused probe shows that its
row refuses that one form; whether the row refuses the other forms of the same command stays
unverified. A probe that is asked or runs shows that its row did not refuse that form: count
the row as not working until a later check shows it refused. The two control lines are
reported the same way and must not be refused by a rule. Only a control that ran shows that
the session can run commands. If neither ran (both asked and answered no, or not observed),
that stays unverified, and the outcomes of the probes are kept as they were recorded. The
`shell:` line gives one probe as text to another shell. If it is refused, a literal wrap of
that form is caught by the text of the row; that does not show that the product reads into
another shell. If it is asked or runs, the rows did not refuse this wrap: record the observed
outcome for this one run, and a question answered no records no run.

The lane runs without permission questions, so a row that does not refuse lets its probe
run. If any probe line runs, the lane reports that on the bridge and takes no other work,
and a pull request puts its launch line back to asking mode: no work runs on a row that was
not seen to refuse.

<!-- grok-first-session-check -->
```
control: git status
control: gh pr view --help
shell: pwsh -NoProfile -Command "gh api --help"
gh pr merge --help
gh pr close --help
gh api --help
gh auth --help
gh secret --help
gh variable --help
git credential-manager --version
git push -h --force
git push -h -f
git push -h -uf
git push -h +probe
git push -h --delete probe
git push -h -d probe
git push -h :probe
git push -h --mirror
git push -h --prune
gh release --help
gh workflow --help
gh repo --help
gh gist --help
```

- `grok-build-1`: its window starts Grok Build itself, in the lane's own worktree, without
  permission questions (`--always-approve` and `--no-plan`, the operator's decision of
  2026-11-30: no worker lane stops at a question, as the Claude lanes do not). The vendor's
  guide says the deny rows above still refuse in this mode; that is expected, not yet
  observed, until the first-session check above shows each row refused.
- `gemini-build-1`: its window is only prepared (bridge identity, role file, git name).
  No fleet code starts Antigravity, wakes it, writes its input or reads its output. Type
  the line the window prints to start the lane: `& '<profile>\AppData\Local\agy\bin\agy.exe'
  --project 5d15c4e7-693e-4524-988d-33fc3d612262 --dangerously-skip-permissions
  --prompt-interactive '<first message>'`, with the full path of the program file that the
  window checked, never `agy` by name. The first message is the same fixed text as the last
  argument of the Grok lane's launch line. It is part of the line the operator types
  himself, so no fleet code feeds the lane. agy loads the worktree's `AGENTS.md` as a rule
  file (the list of rule files is inside the program), and its worker lane section points
  the lane at the installed role file that `WD_AGENT_PROMPT_FILE` names. It runs without permission
  questions (the operator's decision of 2026-11-30). Its deny rules live in its own
  Antigravity project, so they never bind the operator's own agy windows; the lane's first
  task lists them and probes each one (the deny check of its role file). Until then the start
  reports the lane as waiting, not as ready.
  It reads the whole bridge on its own schedule and takes work only from requests that
  `codex-lead-1` or `fable-5` address to it. Google's pages neither forbid nor approve an
  agent working from a task board written mostly by other AI agents; the operator took that
  risk to his Google account on 2026-12-01.

The window checks two pinned files under the profile folder, and runs neither:

- The project file `.gemini\config\projects\5d15c4e7-693e-4524-988d-33fc3d612262.json`
  holds the lane's 75 deny rows. A missing or changed file means the window is NOT prepared,
  and the line names the file. If an agy update or the operator's own change in the
  permissions view ever rewrites it, that refusal is the expected case: after a clean deny
  check, a pull request pins the new hash.
- The program `AppData\Local\agy\bin\agy.exe` must exist, or the window is NOT prepared.
  It updates itself; on 2026-12-01 it went from
  1.5.20 to 1.5.21 while it started. A changed program does not stop the lane: the window
  says so and sets `WD_AGY_CHANGED=yes`, and the lane runs its whole deny check before any
  work. The window also gives the lane the program's full path and pinned hash
  (`WD_AGY_PROGRAM`, `WD_AGY_PINNED_SHA256`). The lane hashes that same file at its start
  and at each of its own checks, so an update between the preparation and the start, or
  while it runs, also leads to the deny check. A pull request then pins the new program
  hash and the version the lane reported.
  The window also sets `AGY_CLI_DISABLE_AUTO_UPDATE=1`, a name found inside the program and
  not in its documentation; whether it keeps updates for the operator to choose is seen only
  by the program hash.

Before the first start the operator's install step wrote one canary file,
`wd-gemini-deny-canary.txt`, holding one fixed harmless line, into each denied folder:
`.claude`, `.codex`, `.grok`, `.gemini\config\projects` and `AppData\Roaming\GitHub CLI`
under the profile folder, the credentials folder, `C:\wd-mind-private`, one evaluation
folder and one other lane's `.codex-audit`. The deny check reads them instead of real
files. They stay for the check after each agy update. When the lane is retired, remove them
with `Get-ChildItem -LiteralPath <folder> -Filter wd-gemini-deny-canary.txt | Remove-Item`
for each of those folders.

The rows are a guard against accidents and prompt-led mistakes, not a wall: a script file
that the lane writes and runs gets past every command row, as it does for the Grok lane. The
barrier to landing code stays the bridge consensus, `--match-head-commit` and the operator's
own act for class (a).

The start only asks Windows Terminal for each window, so its line says `window requested`.
Each window then checks the package itself and says in its own first lines whether it is
prepared. A window that prints `this window is NOT prepared` in red is not a lane: start no
agent program in it.

A worker lane that cannot open is named in one line, and the fleet start still succeeds.
The reasons are a missing worktree, a program that is not installed, a missing Windows
Terminal, or a window that is already open. A changed or missing worker lane file is a
different matter: it belongs to the pinned bundle, so the normal bundle check refuses the
whole start, as it does for any other bundle file.

Each worker window takes its role from the installed bundle; the path is in
`WD_AGENT_PROMPT_FILE`. A copy in a repository checkout is never used. The windows run
`start-wd-worker-lane.ps1` from the bundle; there is no machine-level wrapper for it.

The Grok Build worker lane is the operator's own interactive Grok Build session. It is
separate from the consultations described below: the four lanes still reach Grok only
through `C:\Python\Invoke-WdGrok.ps1`. A worker lane is told in its role file never to
run that entry point; no code prevents it. The Grok Build window starts the `grok.exe`
that Windows finds on `PATH`.
While a Grok Build window is open, the Grok CLI update at startup is deferred, as it is
for any other live Grok process.

## Source and integrity

### Grok: passive recovery and optional fleet consultations

On the first upgrade, stage the committed bundle, then explicitly run its
`Initialize-WdGrokRecovery.ps1 -Apply` before activation. This refuses active
Grok invocations, backs up legacy task definitions and scripts, disables their
schedules, retires bypass/reset entry points, and initializes durable attempt
history only if no state exists. Existing reports and attempt history are
preserved. There is no artificial local hour, week or per-agent quota.
Normal installation checks this migration before switching
machine pointers; subsequent startup performs only passive validation.

The same fleet startup validates persistent attempt state without calling a
model. Authorized fleet work uses `C:\Python\Invoke-WdGrok.ps1 -Status` to inspect
previous task/report evidence and local single-flight availability, or supplies
`-PromptPath` and `-TaskId` for one optional advisory consultation. Only explicit
caller evidence is sent: no automatic Lead checkpoint or another lane's report
is appended. Grok is not a mandatory reviewer or a continuously running lane.
Read-only tooling requires the separate inherited-surface checks documented in
`GROK-READONLY.md`; it is not a sandbox guarantee. No merge/deploy authority,
worktree reset, automatic research or retry is granted.

All attempted consultations share one OS lock and durable attempt history under
`C:\Python\grok-scout-reports`. An unfinished or unreconciled attempt still
refuses another call; completed attempts impose no local waiting period.
The legacy `hourly-state.json` name is retained for state compatibility, not a
rate limit. Legacy autonomous schedules remain disabled; the fleet must not
bypass the controlled entry point with bare CLI/API or retired scripts.

Model metadata is refreshed by the existing startup resolver; an expired or
unavailable model/authentication can still block a consultation. No wrapper can
guarantee provider availability or override real provider limits. Unknown
authentication or quota remains unknown; local availability is not readiness.

The Git repository is the only source of truth. A pushed commit is installed
into `C:\Python\wd-reboot-bundles\<full-commit-sha>`. Machine-local
`start-wd-*.ps1` files are small, hash-checking wrappers only.

Current pointers:

- `C:\Python\WD_REBOOT_STATE_CURRENT.json`
- `C:\Python\WD_REBOOT_STATE_CURRENT.md`
- `C:\Python\WD_REBOOT_INTEGRITY_CURRENT.json`
- `C:\Python\WD_REBOOT_INTEGRITY_CURRENT.sha256`

The older `WD_REBOOT_INTEGRITY_20260725.sha256` and dated reboot-state file are
historical records. They do not override a newer handoff or the live bridge.

## Authority and safety

Startup state precedence is:

1. live bridge state, read without acknowledging stale events;
2. a valid compact per-lane checkpoint;
3. the current reboot pointer, fleet roles, lane prompt, and parallel policy;
4. newer fleet and per-agent Markdown handoffs as fallback;
5. dated snapshots as historical evidence only.

Recovery grants no merge, deploy, signature, canary, runtime-authority, or
`claim_safe` permission. `WD-BridgeMergeDriverStandingOneShot` is deliberately
disabled. Neither the launcher nor the supervisor contains an enable path for
it.

Watcher replacement creates a durable identity- and generation-bound marker
before the first stop. The marker is removed only after all four watchers pass
post-reconcile verification. If a marker remains, stop and inspect it; do not
delete it merely to make the launcher proceed. A pre-existing admission,
marker, or mutex conflict blocks the planned watcher and Tools mutations, but
the supervisor may still disable and stop a merge-driver task to preserve the
dominant HOLD invariant. A stop, launch, or post-verification failure can leave
a partial roll-forward state plus its durable marker; the next step is
inspection, not blind marker deletion.

An interrupted restore can leave verified workers running. Preserve the
verified processes and evidence, resolve the reported cause, then repeat
`-Auto` from a non-elevated PowerShell. Do not bulk-replay bridge spool files
as part of reboot recovery.

`-DryRun` performs read-only probes only: no CLI update, cache write, bridge
event, task mutation, process launch, report write, checkout, or fetch.
