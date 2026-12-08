# Capacity observation and guarded recovery

The capacity tools have three separate boundaries:

1. `bridge_capacity_advisor.py` proposes decisions from an explicitly supplied
   policy and snapshot. It never grants execution authority.
2. `bridge_capacity_collector.py` reads Codex subscription metadata through a
   private stdio App Server. It does not start or resume a thread, generate tokens,
   change login, consume reset credits or change a model. Claude statusline JSON
   can be ingested on stdin. Missing or stale information remains unknown.
3. `bridge_capacity_recovery.py` implements a durable transition journal and
   conservative shared-quota admission for a **trusted owning-session adapter**.
   No production adapter or command to control live peer terminals is supplied.

## Observe without changing models

Use an absolute native Codex executable, not a shell wrapper. The SQLite parent
directory must already exist and be writable only by the operator/service user.

```powershell
python tools/bridge_capacity_collector.py --provider codex --codex-executable C:/path/to/codex.exe --store C:/path/to/observations.sqlite --scheduled
python tools/bridge_capacity_collector.py --store C:/path/to/observations.sqlite --status
```

`--scheduled` reserves one attempt per five minutes atomically across callers;
failed attempts count. The whole metadata call has a 45-second deadline, and only
the private child process can be stopped. A backwards clock suppresses new polls.
No model retry layer is added. Observation history is bounded to 2048 records.
Status reads the database in read-only mode. A newer collection failure invalidates
older positive observations. An old successful row is never silently called current.
Status errors return exit 2 and `status_unavailable` without creating a database,
table, observation, poll reservation or SQLite sidecar. WAL databases are refused
because SQLite read-only WAL connections can still create shared-memory files.

All lanes use the same installed discovery command:

```powershell
powershell -NoProfile -NonInteractive -File C:\Python\Get-WdCapacityStatus.ps1
```

For the shared lane view, append `-View Lanes -Json`. Each lane reads its own
row and its shared pool by adding `-Agent <lane-name>` at the start or resumption
of a task. Codex Lead and Tools share one declared pool. Fable and both RCOs
share the Claude pool. Gemini and Grok each have a separate declared pool.
Use the window's freshness, remaining percentage and UTC reset together.
An observed profile carries its own timestamp, independent of the quota sample.
When the provider supplies no session model or effort, the corresponding value is null.

For the operator's quota table, use the same installed command with a different view.

```powershell
powershell -NoProfile -NonInteractive -File C:\Python\Get-WdCapacityStatus.ps1 -View FillReset
```

Add `-Agent <lane-name>` for one lane or `-Json` for the structured summary.
The table uses the verified lane snapshot and shows observed usage, reset times
and freshness. The view requires a release that includes the pinned table
reader. On older releases the forwarding command returns unknown with exit
code 2 for `FillReset`.

It verifies the current observer pointer, manifest, source files, reader and native
Python before reading the shared store. It never invokes a provider. Invalid or
missing installation evidence produces unknown, not fabricated empty capacity.
The result separates observation age, quota window length, last collection attempt,
last successful observation and next eligible poll. Codex freshness remains 300
seconds; minute admission checks and provider latency can leave stale intervals.
The next eligible time is a budget boundary, not a promise of collection completion.
An interrupted first poll still exposes its persisted reservation and next eligible
time as `pending_or_interrupted`, even if no observation has been committed yet.
Claude callback time is not the provider quota sample time. No quota-to-lane
association is inferred from sharing a machine, process, model or subscription label.

Windows installation uses `ops/windows/reboot/Install-WdCapacityObserver.ps1`.
The default prints a plan; `-Apply` copies a clean committed version into a
commit-addressed directory and registers `WD-CapacityObserver` with a Limited
interactive user principal, logon trigger and one-minute admission checks. The
collector still admits at most one provider attempt per five minutes; intervening
checks exit without starting an App Server. This avoids a small scheduling jitter
turning a five-minute budget into a ten-minute collection gap. Its hidden
runner verifies the manifest, source and executable hashes on every invocation.
The installed release includes a private Python runtime and verified copies of the
configured provider CLIs. Scheduled collection uses those copies while a vendor
updates its own installation. To adopt a newer CLI, verify it and run the installer
with `-Apply -Update`. The update stages a separate release and keeps the existing
observation database and polling budgets. An active invocation can finish. The
public reader switches versions through an atomic pointer and an interrupted
registration can be retried with the same package. WD-Supervisor and worker
sessions continue independently.

### Optional Grok and Gemini worker quota

For an observer release that includes worker collection, the installer accepts
`-GrokExecutable` and `-AgyExecutable` as absolute native executable paths.
Supply a path only after confirming that the Limited task user and that CLI's
sign-in use the account pool declared for the corresponding worker. Each
option pins the binary hash. Omitting a path disables that provider's poll.

The existing scheduled observer runs `grok.exe usage --json` and
`agy.exe usage --json` for the configured providers. Each has a separate
five-minute budget, a 20-second deadline and a 256 KiB output limit. The
read-only lane view uses the saved observations. The timestamp is when the
observer received the command output. A failed read or loss of both verified executable copies
leaves prior evidence dated and stale. A worker with no successful sample has
unknown remaining quota and reset time.

Worker plan output describes the CLI account used by the task. Its association
with a lane comes from the operator's pool declaration. Model, effort, session
identity, and authenticated pool identity require separate evidence. Gemini's
`Gemini Models` windows exclude other product groups. Grok windows carry an
ordinal when the plan supplies no duration or label. A failed Grok plan read
reports `plan_read_failed`.

The Codex account API currently exposes an account type and plan/email, but not
an authoritative quota-pool-to-lane mapping. The collector stores only a digest of
the auth context/account shape; it does not store emails or credentials. An auth
context is **not** a verified account pool. Profiles must not become eligible for
automatic switching until operator-owned mapping evidence binds the actual lanes,
provider, account pool, limit IDs and every applicable window. Two model names
with the same quota do not provide independent capacity. Session token counts
remain separate from subscription quota percentages.

Claude ingestion uses the documented `session_id`, `model.id`, `effort.level`,
`rate_limits`, and token counters. It does not read transcripts or credentials.
Statusline quota fields may be absent until an API response; ingestion cannot
refresh an idle subscription without provider support. Never fabricate freshness
by polling the same cached statusline payload and replacing its observation time.
The collector explicitly labels the timestamp as a callback observation and marks
provider quota freshness unknown, even if a new UI update supplied the callback.
`--provider claude --statusline --store <path>` saves the input and renders a short
plain status row. It can be configured in lane-local Claude settings without
replacing a pre-existing statusline or changing global/outside sessions. Settings
integration must preserve and back up the exact previous settings bytes.

`Install-WdClaudeCapacityHooks.ps1` installs lane-local `UserPromptSubmit`, `Stop`
and `StopFailure` command hooks plus the pinned statusline wrapper. Supply the
explicit Git worktree, observer manifest/hash and the exact inspected settings
SHA-256 (or `missing`). Default is a plan; `-Apply` backs up existing settings,
preserves foreign hooks/permissions and records the commands it owns. Updating
requires a fresh settings hash and refuses an independently modified statusline.
The installer does not change global settings or existing session permissions.
Both installers and the runner reject reparse points in path ancestors before
reading or writing pinned files. Their small bootstrap guards are intentionally
local so no unverified helper must execute before manifest validation.

Hooks ingest only session ID, lifecycle event and documented error enum. Prompt,
transcript and error-detail text are discarded. Authentication, access/billing,
quota and transport failures remain separate. Repeated same-state failures retain
one alert ID. Statusline callbacks and requested work cannot clear the auth latch;
a normal successful Stop records past success and clears it. Neither proves the
next turn will succeed. Hook errors always exit zero without blocking Stop or
prompting another model turn. There is no automatic model switch or retry loop.
Verify an actual native callback after installing; file installation alone is not
evidence that a running session has loaded its hooks.

Native execution evidence first uses CIM; when denied, Windows can query process
identity with `PROCESS_QUERY_LIMITED_INFORMATION`. The fallback verifies creation
time and parent ancestry and retains the CIM error for diagnosis. It requests no
elevation, VM read or debug privilege. Unsupported command-line queries stay unknown.
The inherited manifest and observed launcher generation must still match; copying a
new helper beside an old session does not constitute a production identity check.

Watchers preserve bounded request/reply correlation in wake snapshots. A queued
native wake records each observed request binding, including late replies. Legacy,
malformed or truncated hints remain incomplete observations and cannot authorize
work or replay a queue submission. `model_turn_started` remains agent-reported;
the native inference start is unknown unless the owning engine supplies evidence.
Correct routing and valid result structure still require Lead to verify source
references and substantive claims. Report measured continuity with its time range;
never turn successful probes into a guarantee of uninterrupted future work.

## Recovery semantics

`recovery_advice` separates a bounded retry on the same profile, waiting for quota,
operator-required errors and a fresh safe-boundary check. A newer matching quota
error invalidates prior headroom. For simultaneous exhausted windows, the latest
reset is the earliest possible recheck. A reset time is not permission to resume.
Spend/workspace limits, invalid times and missing observations do not grant use.

Transition intent binds the exact task/request revision, HEAD, claim, scope,
native conversation, permissions, policy and qualified model/effort profiles.
SQLite admission reserves all `(provider, verified account pool, limit ID, window)`
keys together. Only one transition may use an overlapping window. This is a
conservative transition-admission bound, **not** a token reservation or a fleet task
scheduler. Reservations remain held after ambiguous outcomes, without lease expiry
that could authorize another uncertain operation.
The trusted mapping layer must supply byte-identical canonical opaque account,
limit and window IDs for the same resource. Provider names must be exactly `codex`
or `claude`, and surrounding whitespace is rejected. Opaque provider IDs are not
case-folded: their issuer may assign significance to case. Friendly aliases must
be resolved by the verified mapping layer before admission, not used as pool keys.

The journal proceeds through `planned → quiesced → checkpointed → apply_pending
→ verified → resume_pending → resumed`. A lost acknowledgement leaves durable
intent. The next step observes the actual profile and operation ID; it never
repeats apply/resume blindly. Changes to HOLD, cancellation, HEAD, scope, reviewer
requirements, quota, identity or permission policy stop progress. Inspection must
be fresh and must verify actual model and effort. Unknown stays blocked.

Adapter requirements: own the exact session; enforce guards atomically at side
effects; make checkpoint creation idempotent by transition ID; keep profile apply
separate from task execution; expose durable applied/resumed transition IDs; preserve
the existing queue and all release gates. An in-process fake tests this contract.
It is not proof that an arbitrary terminal can support the contract. Production
observations and policy must be authenticated by the caller, never copied from a
peer's claimed approval fields. The library does not verify qualification artifacts.

## Activation gates still required

- Verified real lane/kiintiö mapping and per-role model+effort quality evidence.
- Owning-session adapter with actual model/identity acknowledgement and safe-point
  guarantees; no keystroke injection or automatic restart of another terminal.
- Independent review and exact-head CI, then a bounded low-risk canary.
- At least one real reset cycle and a separate 24-hour observation period.

Until these are proven, production is observation-only. Lead retains its strong
profile, RCO requirements are unchanged, Grok retains its existing hourly helper,
and no cross-account/provider or paid API fallback is allowed. All approved quota
being exhausted means durable waiting, not a promise of continuous inference.

Protocol references checked 2026-09-19:
[OpenAI App Server](https://learn.chatgpt.com/docs/app-server) and
[Claude statusline](https://code.claude.com/docs/en/statusline) and
[Claude lifecycle hooks](https://code.claude.com/docs/en/hooks).
Allowed Codex limit enums are pinned from codex-cli 0.154.0's generated
`v2/GetAccountRateLimitsResponse.json`; new unknown enum values remain unknown.
