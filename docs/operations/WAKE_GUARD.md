# Wake guard

`tools/wd_wake_guard.ps1` answers one question per lane for the operator's monitor window:
**can this lane be woken right now, and if not, why?** It is step 4 of the wake watch
("heratysvahti") plan, final v4 of 2026-12-03.

Status: a library with tests, and one caller. The monitor window
(`ops/windows/reboot/Show-WdBridgeConversation.ps1`) shows its row **only when it is started with
`-WakeFleetPath`**; without that parameter the window loads no guard and reads none of the files
below. Passing the parameter is the coordinating launcher's part of the wake integration, and so
are the waiter that writes the two files and the bundling of this file with the window.

## What it does and does not do

- It reads two small files per lane that the lane's own waiter writes, and takes the lane's
  open work and turn records as an input.
- It runs no model, makes no network call, reads no Mind data, writes no bridge event, and
  never starts, ends, opens or closes anything. It only reports.
- The caller can supply an external work record. With the current launcher, open work
  and turn completion are unknown because the launcher supplies no work record.
- Anything it cannot read is shown as "cannot tell". It never turns a failed read into
  "no waiter" or into "listening".

## The two files

Both are in one folder per lane, passed in by the caller. For the pilot that is `.codex-audit`
in the lane's worktree.

| File | Written by | Content |
| --- | --- | --- |
| `wake-waiter.lock` | the lane's waiter | A persistent file of 31 bytes. The waiter opens it with read and write sharing, takes a byte range lock on byte 0, makes sure byte 0 is there, writes its **owner record** into bytes 1 to 30 and keeps the lock for its whole life. Nobody truncates, replaces or deletes it. Windows frees the lock when the process ends, however it ends. |
| `wake-waiter-lease.json` | the lane's waiter | UTF-8, replaced atomically, schema `wd.wake-waiter-lease.v1`. |

Lease fields the guard uses: `schema`, `agent`, `pid`, `process_start_utc`, `fleet_run_id`,
`waiter_started_utc`, `state` (`waiting`, `printing`, `quota_wait`, `ended`),
`quota_hold_until_utc`, `last_turn_error` (`null` or `{utc, reason}`). `cursor` and `printed`
belong to the waiter and are not read. A lease that fails any check is unreadable as a whole.

The guard probes the lock by opening the existing file read-only with read and write sharing
and reading byte 0. It takes no lock and never asks for exclusive access, so a waiter that
starts at the same moment is not disturbed (tested).

| Probe result | Meaning |
| --- | --- |
| lock violation (Win32 error 33) | `held`: a live process has the lock |
| one byte read | `free`: nobody had the lock at that moment |
| the folder is there, no lock file in it | `absent` |
| no such folder, empty file, access denied, any other error | `unknown` |

`New-WdWakeWaiterLock` in the same file is the reference for the waiter side of the lock.

The byte probe cannot see **who** has the lock, and a live process named in a lease proves
nothing about the lock either: at a hand-over the old waiter can give the lock away and stay
alive while a new waiter takes it. The link between the two files is the owner record:

```
byte 0        the locked byte
bytes 1-30    pid as 10 digits, one blank, process start time as 19 digits of UTC ticks
```

A waiter writes the record right after it took the lock, and nobody else writes it, so with
a taken lock it names the process that has the lock. The lease the waiter writes next
carries the same `pid` and `process_start_utc`. Beside a taken lock the guard reads the
record (`Read-WdWakeWaiterLockOwner`, beside the locked byte, no lock taken) and compares
it with the lease (`Test-WdWakeLockOwnerIsLease`, same pid, start time within 2 s). A lease
that says `ended`, that the record does not name, or a lock file without a readable record
is not shown to belong to the lock's owner: for 30 s that is `between_waiters`, after that
"cannot tell", never `listening`. The guard opens no process and asks the system nothing.

What stays unproven: a process that took the lock and stalled before it wrote its record is
read as the previous owner until it writes.

`never_came_up` needs something to stand on: a lock file that is there and free, with no
lease of this fleet run. A lane folder with no waiter files at all may be a first start or
a wrong folder, so after the first 5 min it is "cannot tell", not an alert.

## Inputs from the caller

| Input | Source | When it is missing |
| --- | --- | --- |
| `FleetRunId`, `BootStartedUtc` | the coordinating launcher, passed explicitly | every row is "cannot tell" |
| lanes (`agent`, `folder`) | the verified rosters, resolved by the caller | an entry with a bad name or no folder gets a "cannot tell" row; with no lanes at all the row says "cannot tell, no lanes given" |
| `WorkByAgent`: `open_count`, `oldest_open_utc`, `turn_begun_utc`, `turn_completed_utc`, `turn_records_complete` | optional external work record supplied with `-WakeWorkPath` | the row says "open work not known", and a missing waiter is a warning instead of an alert |
| `ClosedOnPurpose` | the operator's own record that a lane is away | the lane is judged like any other |

`turn_records_complete` is the producer's word that a missing turn time means "no turn was
observed", not "the turn feed was unavailable". Only `true` counts. Without it the open
count is still shown and a given turn time is still used, but a missing waiter and a missing
turn are warnings with "turn records not complete" in the text, never alerts.

The guard never guesses the fleet run or the boot time from a file name, a process or a
worker session. A lease counts only when its `fleet_run_id` equals the one passed in.

`fleet_run_id` is the **coordinating launcher's** id for this fleet start, the same value
for every lane. It is not a lane's own session or run id. A waiter that copies its lane's
own run id into the lease would be read as `never_came_up`; the launcher has to hand the
fleet's id to every waiter, including the Tools, Grok and Gemini lanes whose sessions carry
run ids of their own.

Turn records from before `BootStartedUtc` are ignored: a turn that a shutdown cut has no
recorded end and must not pass for a running turn after the restart. Open work from before
the boot still counts, and the row shows its real age, but the time limits for it count from
the boot start, so the first minutes after a restart do not raise an alarm for work that
waited over the shutdown.

## States

A waiter ends when it wakes its lane. A lane may start its next waiter first thing in the
turn (plan v4) or only when the turn ends; both read correctly. With a lock the lane is
listening or working; without one, a running turn is `working`, and only a lane with no lock
and no running turn is `no_waiter`. A turn is taken as running when one began and no later
end is recorded; a turn with no recorded end is believed for one hour.

| State | Grade | When |
| --- | --- | --- |
| `listening` | ok | lock held, no open work |
| `waking` | info | lock held, open work younger than 5 min, no turn yet |
| `working` | info | a turn is running, or a turn that took the request ended less than 5 min ago |
| `between_waiters` | info | no lock and no turn for less than 2 min |
| `starting` | info | less than 5 min since the fleet start and no lease of this run yet |
| `quota_wait` | info / warn | the waiter says it waits for quota (warn when it gives no end time, or the end time passed 2 min ago) |
| `closed_on_purpose` | info | the caller says the lane is away on purpose |
| `turn_begun_no_answer` | warn | open work for 15 min while a turn runs, or a turn that took the request ended 5 min ago with the request still open |
| `request_unanswered` | warn | a request has been open for 45 min, whatever the turns do (a lane that keeps taking other turns must not look calm) |
| `cannot_tell` | warn | the lock or the lease cannot be read, they do not add up (for example a taken lock beside a lease that says `ended` or that the owner record does not name, for 30 s), the lane folder holds no waiter files, or the fleet run is not given |
| `waiter_alive_no_turn` | alert (warn when turn records are not complete) | lock held, open work for 5 min, no turn began |
| `no_waiter` | alert (warn when turn records are not complete) | no lock and no turn for 2 min; the lane cannot be woken |
| `turn_failed` | alert | no lock, and the waiter recorded a failed turn that no later turn followed |
| `never_came_up` | alert | 5 min after the fleet start the lock file is there and free, and there is still no lease of this run |

All limits are parameters of `Get-WdWakeGuardState`. The defaults are the working values for
the shadow run and can be changed there.

`Get-WdWakeGuardSnapshot` does one pass over the lanes and marks each row with `changed` when
its state or its grade differs from the previous pass, so a caller can report changes only
and still sees a row that goes from info to warn within one state. `Get-WdWakeGuardLine` builds the one row, for example:

```
WAKE 4/6 listening, 1 need attention | lane-c: NO WAITER for 5 min, 2 waiting, oldest 9 min | lane-b: waits for quota until 15:16Z
```

The head counts the lanes with a warning or an alert, so a row that is cut at the window
width cannot hide how many there are.

Lanes that need the operator come first, in full words; lanes that are fine are only counted.
Text that comes from a lease is shown as printable ASCII with a length cap, and only at that
point: the stored values stay as they were read.

## The row in the monitor window

`Show-WdBridgeConversation.ps1 -WakeFleetPath <file> [-WakeWorkPath <file>] [-WakeGuardPath <file>]`
shows the row below the FOR YOU strip, in red when a lane has an alert, yellow for a warning.
A plain stream prints the row when a lane's state or grade changes, not when only the ages move.
The window makes one pass over the lanes at most every five seconds.

The guard runs inside the operator's window, so the window loads it only from a place it can
vouch for, and an explicit `-WakeGuardPath` is held to the same rule:

* **Installed bundle** (a `deployment-manifest.json` beside the window's script): the manifest's
  own bytes must have the SHA-256 that the launcher handed down in
  `WD_REBOOT_EXPECTED_MANIFEST_HASH`; the file must lie inside the bundle folder, by default at
  `tools-bootstrap/tools/wd_wake_guard.ps1`; and its SHA-256 must be the one that manifest lists
  for the path. Manifest (at most 4 MiB) and guard (at most 1 MiB) are each read once, with the
  size checked first, and the bytes that were hashed are the bytes that are loaded. A guard
  that is missing, changed or not listed is not loaded, and neither is any guard when the
  anchor is absent or does not match: a window started by hand from a bundle folder shows
  `wake guard not loaded`.
* **Source tree** (the script at `ops/windows/reboot` of a git checkout): the file must lie
  inside that checkout, by default at `tools/wd_wake_guard.ps1`.
* Anywhere else nothing is loaded. In particular an installed window never looks three folders
  above its bundle, where a source tree would have its root; the same now holds for the
  window's reader fallback.

So the bundle definition must carry `tools/wd_wake_guard.ps1` as a hashed component, or the row
will say `wake guard not loaded`.

The window reads two records and writes nothing:

| Record | Written by | Content |
| --- | --- | --- |
| fleet record, `wd.wake-fleet.v1`, at most 64 KiB | the coordinating launcher, once per fleet start | `fleet_run_id` (1 to 128 printable characters without blanks), `boot_started_utc`, `lanes` (1 to 32 entries of `agent` and `folder`), optionally `closed_on_purpose` (agent names) and `index_publication` (see the index part below) |
| work record, `wd.wake-work.v1`, at most 256 KiB | optional external source; the launcher currently supplies no producer or path | `written_utc` and `by_agent`: agent name to `open_count`, `oldest_open_utc`, `turn_begun_utc`, `turn_completed_utc`, `turn_records_complete` |

A fleet record that is missing, too large, malformed or of another schema gives the one row
`WAKE cannot tell, <reason>`. A lane entry with a bad name or folder is passed on and gets the
guard's own "cannot tell" row. A work record that is not given, not readable, older than 120 s
or dated more than 60 s ahead counts as not given: every row then says "open work not known",
and a missing waiter is a warning instead of an alert. A guard file that is not found, or a
guard that throws, is shown as `WAKE cannot tell, wake guard not loaded` or `... wake guard
failed`; the conversation below the row goes on.

Tested in `tests/tools/test_wd_bridge_conversation_wake_row.py` on both PowerShell versions: no
parameter means no row and no guard; the row from a real lock and lease; fifteen fleet records
that cannot be used; work records that are fresh, stale, from the future, of another schema or
broken; a missing and a failing guard; outside text in a lane name; the whole window as a plain
stream with writes and process starts turned into errors; the row's place in the frame; and the
lookup of the guard: an installed layout with decoy files where a walk above the bundle would
look, a guard that is missing, changed by one byte, replaced, not listed or listed without a
hash, an anchor that is absent, malformed or of another manifest, a manifest rewritten to list
a replaced guard, a guard and a manifest over their size caps, explicit paths inside and outside
the bundle, and a source tree with and without a git checkout.

## The index part of the row

Status: on the wake integration branch, exercised with staged bundles and private fixtures
only. Nothing here says that a fleet runs with it, that a lane was woken through it, or that
a reply was written through it.

A lane's waiter verifies a request through the wake index, and the index covers the log only
up to a published point. So the row first says whether that point exists for this fleet
start. The index state is shown when the fleet record carries
`"index_publication": "wd.wake-index-state.v1"`; a fleet record without the member gives the
ordinary guard row. A verified run-local canonical route takes precedence over index state.

**Run and generation.** The launcher's private folder for one fleet start is named with the
`fleet_run_id` and holds the following records for the window:

| File | Written by | Content |
| --- | --- | --- |
| `wake-fleet.json` | the launcher | the fleet record above |
| `wake-log-generation.json` | the launcher, new for every fleet start | `generation`, 32 hex characters. It lives here and not beside the canonical log, where a generation file would make the Mind reads refuse. |
| `wake-index/state.json` | the publisher (`tools/wd_wake_first_publication.py`), replaced atomically | schema `wd.wake-index-state.v1`: `fleet_run_id`, `generation`, `publisher_pid`, `state`, and with `ready` a `boundary` |
| `wake-routing.json` | the Limited restore parent, once on canonical selection or fallback | schema `wd.wake-routing.v1`, `fleet_run_id`, `log_generation`, `route` (`canonical` or `mixed`) and the reason |

A state record counts only when its schema, its `fleet_run_id` and its `generation` are those
of this folder. A record of another run or generation, a record that is missing, too large
(64 KiB) or not readable, or an advertised schema the window does not know is shown as not
known, never as ready.

**The committed boundary.** `boundary` is `snapshot_id` plus `log`: `file_identity`,
`generation`, `offset` and `prefix_sha256`. It says: the rows in the first `offset` bytes of
that log file, whose bytes have that hash, are in the index as one committed snapshot. A read
at that boundary answers for requests whose rows lie before `offset`; a request written after
it reads as coverage unknown until a later boundary covers it. The boundary says nothing
about rows after it and nothing about whether a publisher is running.

| Row starts with | Colour | When |
| --- | --- | --- |
| `first index published` | none | `state` is `ready` and the boundary carries this run's generation. A snapshot: it does not say that later rows are indexed. |
| `index building, wake not ready yet` | yellow | `state` is `building` and a process with the recorded `publisher_pid` is alive and did not start later than the record was written (2 s allowed). An observation, not proof that this process is the publisher. |
| `last row incomplete, index coverage pending` | yellow | `state` is `awaiting_append`, the record omits the boundary, and the named process is alive and started by the record's write time. The follow publisher retries when the log changes. |
| `INDEX FAILED, lanes cannot be woken through it` | red | `state` is `failed` |
| `index state not known` | yellow | everything else, including `building` with no such process, a state word the window does not know (the publisher's `stopped` is one), and any identity that does not match |

The index part can only make the row's colour graver; the lanes' own alerts stay. A plain
stream prints the row again when the index state changes. The window draws no conclusion from
the age of a record or from a publisher that has ended.

**Publication during paired restore.** The Limited parent starts a publisher in `--follow`
mode after checking the preceding publisher's ownership and retirement. It acknowledges
readiness only when the publisher has committed a boundary for the selected generation.
Cold builds on private copies of the roughly 230 MB log took up to 150 seconds.
The parent allows 300 seconds for first publication. The child starts its acknowledgement
timer after flushing the context and allows the publication budget plus the context handshake
budget and 30 seconds for handoff. The ordinary lane handshake still defaults to 90 seconds.
A verified parent can also acknowledge canonical routing over the same authenticated channel.
The child compares the exact fleet, context and generation records before continuing.
A broken channel, invalid run evidence, an unverified publisher exit or a fleet stop aborts the affected startup.

**Canonical routing and rollback.** For a paired restore, pass `-Auto -CanonicalWake` to
the fleet wrapper to select the canonical bridge readers without starting or retiring an
index publisher. A direct elevated restore also uses canonical readers. It does not create
optional wake records or start a publisher. The Limited parent owns optional publication.
With indexed mode selected, a busy owner or an unresolved retirement can select canonical
routing for the new run. The same applies when an owned publisher is still building
at its deadline, reports a verified coverage failure, or exits after a verified start.
The parent rechecks the bundle, authenticated context digest, fleet record, generation and stop
marker before downgrading. The run record gives the reason as `operator_selected`,
`publisher_busy`, `retirement_pending`, `publication_timeout`, `coverage_failed` or `publisher_exited`.
For example, if the private SQLite index runs out of space, the publisher rechecks
the fleet generation and canonical log before reporting `index_store_unavailable`.
The parent can then select the canonical reader if its own run and stop checks pass.
An unrelated or unverifiable publisher is never adopted or killed to obtain a fallback.

After an indexed native launch, ordinary rebuilding or an incomplete tail on the same
verified live publisher keeps supervised watchers on the indexed route. If that publication
disappears (`readiness_lost`), its coverage fails, or the publisher exits, the run record
reports `mixed`. The native launch selected indexed routing and the supervised bootstrap
selected canonical routing. The label describes those selections; each retained lane's
actual consumer requires separate observation. A malformed complete row can prevent the
publisher from indexing a log. The canonical reader still validates rows and requests.

Before releasing native lanes, the Limited parent ensures each registered worktree has
its regular `.codex-audit/wake-waiter.lock`, creating only a missing file. The native
recovery reader holds that file exclusively using a read-only handle. A held or
unverifiable lock prevents a second reader from starting. The paired lane validates
its run, registered worktree and fleet stop marker independently of the optional index.
The per-lane cursor and diagnostics record a switch to canonical reading. The fleet
routing record describes the parent's selection at startup.
The separate per-lane startup attestation written by `start-wd-agent.ps1` predates
this integration. The paired wake records are written by the Limited parent.

Both reader routes verify the installed bridge files against the bundle manifest. If a
required file fails that check, restore the verified bundle before starting the lane.
A filesystem or access error that escapes the waiter's request read ends that watcher.
Inspect its error and the recorded lane owner before restarting it.

An indexed watcher that loses optional coverage continues from the same verified cursor
and retains its lane lease and fleet stop marker. The reader retries an oversized first
complete row once from that cursor, up to 8 MiB. A row above that limit leaves the cursor
in place and reports the error. A watcher can issue a canonical hint before the first
index publication. Request and reply validation still use the pinned bridge procedures.

Switching readers does not cancel the fleet. If a valid slow publisher remains owned,
the next indexed restore uses the usual retirement protocol. For an authorized bundle
rollback, request orderly stop with `Request-WdWakeWaiterStop` for the verified original
run directory and fleet ID, then verify the matching publisher has stopped or the
retirement protocol has established prior-boot proof before restoring the previous
bundle. An unresolved owner stays pending. Reverting a Git commit alone cannot stop a
running publisher.
The installer only stages the bundle. Its rollback does not stop a previously launched
follow process. A verified coverage failure ends the publisher through its own error
path. For a timeout with a still-live publisher the owner remains recorded and the
publisher can run until its fleet is stopped or it undergoes verified retirement.

**Recovery after a Windows restart.** The publisher owner record stores the machine GUID
and kernel boot identifier. On a fresh restore the parent checks the previous run's generation
and state identity and requests its scoped stop when the records are present. A matching host and a different boot
identifier establish `previous_boot`: processes from the earlier boot have ended.
Elapsed time and PID reuse alone cannot establish this. For the same boot, a foreign host,
or unavailable boot identity, the parent still needs the ordinary retirement evidence.
When an older ownership record lacks boot identity and retirement cannot be proved, the
parent records its first boot observation under the owner lock and reports `retirement_pending`.
A subsequent restore can use a later observed boot change on that host to clear the record.
If cleanup removed the prior run directory or its generation file, an unchanged, timestamped
owner record from that earlier boot can still establish retirement. A contradictory surviving
record or an unverifiable path still blocks the handoff.
Windows Fast Startup can resume the saved kernel session after shutdown. The retirement
check requires an observed change of boot identifier on the same host. [Windows system
power states](https://learn.microsoft.com/en-us/windows/win32/power/system-power-states).

The publisher checks the log for changes and publishes a new boundary when it grows or
changes identity. During publication the state is `building`. A partial final row yields
`awaiting_append` until the next change. Both states omit the boundary. The monitor text
`first index published` means the state record carries a committed boundary, which can
advance while this publisher runs. The run's stop marker, written by
`Request-WdWakeWaiterStop` in `tools/wd_wake_waiter_lease.ps1`, ends the follow loop.
On orderly shutdown the publisher records `stopped`.

Tested in the same file on both PowerShell versions: 28 state records (each state; a boundary
of another generation or none; no such process, an ended publisher, a process number given to
a later process, a number as text or absent; an unknown state word; another run, generation
or schema; not JSON, a list, oversized, absent; a local generation that differs, is malformed
or absent; a lane alert together with `ready` and with `building`), the row without the
member, and the row printed again on a plain stream when the state changes.

## What is tested

Linux CI skips the Windows-only native session and fleet launcher cases. Private
Windows fixtures exercise the reader and publisher paths. The authenticated outer
restore also needs a Windows run from an ordinary user session with a Limited token.

`tests/tools/test_wd_wake_guard.py`, on Windows PowerShell 5.1 and PowerShell 7, in strict
mode, with files only under the test's temporary folder:

- the decision table (66 cases);
- the lock with a real holder in a second process: held, free after a clean end, free after
  the holder is ended from outside, a second waiter refused, a waiter starting beside an open
  probe, an empty file, a missing folder, a file the guard may not read; the owner record
  of this process and of the holder, a one-byte file and a garbled record; and a hand-over
  where the old waiter gives the lock away and stays alive while a new waiter takes it and
  writes no lease (two live processes: `between_waiters`, then "cannot tell");
- the lease reader with 20 files, including oversized, cut-off, wrong lane and wrong types;
- one pass over several lanes, the change marks and the row text, including a taken lock
  beside a lease that the owner record does not name, and a lane with no folder;
- a lock held by an elevated process, probed with an ordinary user token (runs only when the
  test run is elevated).

Not measured here: the real waiter (plan step 2 is another lane's work), a real fleet start,
and how often a real lane shows `between_waiters` for longer than the 2 min limit.
