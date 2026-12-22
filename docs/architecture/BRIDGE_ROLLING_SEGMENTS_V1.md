# Bridge rolling sealed segments V1 (design note)

This design includes implemented components and proposed rollout steps.
This note changes no code and grants no authority. Every step below that
touches a reader, the writer, a launcher or a gate is class (a) work: it lands
by pull request with an explicit operator signature.

## Why

The bridge log is one append-only file that every reader parses from the
start. On 2026-12-19 the first history cut went live (pull requests 2315 to
2320). It works, and it showed three limits of the single-cut form.

| Limit | Where it comes from (main `9961be3d`) |
|---|---|
| A full snapshot stops at 256 MiB and 100 000 rows | `.agent-bridge/bin/Read-AgentBridge.ps1:125-129`, `.agent-bridge/bin/BridgeIncrementalReader.ps1:230-232` |
| The reply index has its own bounds, 1 GiB of history and a 128 MiB cache | `.agent-bridge/bin/BridgeReplyIndex.ps1:15,21` |
| A cut needs a cold restart of every lane | the pin `WD_BRIDGE_EXPECTED_HISTORY` is set once, at launch, from the bundle descriptor: `ops/windows/reboot/BridgeCodeContext.ps1:818-844` |
| Only one cut can exist | the token names one cut and one size: `wd-history-v1-<cut>-<size>-<sha256>` |
| A cut can go no deeper than the oldest saved cursor | cursors are byte offsets into the one file |

The first cut removed about 7.2 MiB and left about 17 MiB of room, because two
old cursors sat near the start of the file. Raising the 256 MiB figure does not
help: it is not one setting, and the cost of every whole-file read grows with
the file. Measured on a synthetic log of about 250 MiB, building the request
index without a cache took about 44 s on PowerShell 7 and about 119 s on
Windows PowerShell 5.1 (fable-5, 2026-12-19, own measurement).

The aim is that rotation becomes a routine, automatic act of the writer, that
no lane restarts for it, and that the active file stays small.

## What stays as it is

- JSON lines, append only. No database.
- A sealed part is named by the SHA-256 of its bytes and is never changed.
- A marker beside the log is never by itself proof of anything. Trust comes
  from a pin that the lane got from an anchored source.
- Every reader refuses on doubt. A missing, extra or changed part is a refusal,
  never a shorter history.

## Design

### 1. Chain of segments

History becomes an ordered list of sealed segments plus one active file.

```
shared/archive/<sha256>.jsonl      sealed segment, exact bytes, read only
shared/events.chain.json           chain manifest
shared/events.seal-intent.json     present only while a sealing is unfinished
shared/events.jsonl                active file
```

The manifest lists the segments in order. Each entry holds the segment digest,
its byte length, its row count, its first and last event time, and the **chain
digest**: SHA-256 over the previous chain digest and this segment digest. The
chain digest of the newest entry names the whole sealed history in one value.
The manifest also names the active file it belongs to (section 2). Moving
today's single cut into this form is **not** a rewrite of the marker; it is
described in section 7.

The rule, with every digest as 64 lower-case hex characters and LF as the
single byte 0x0A:

```
chain_0 = sha256("wd-chain-v1" LF segment_0)
chain_i = sha256(chain_(i-1) LF segment_i)
```

A lane pinned to a chain digest accepts a manifest when every link recomputes
and its pin equals one of the entries. Nine cases for this rule (same chain,
extension after launch, shortening, dropped, reordered and changed entries,
foreign chain, empty manifest) are tests of the unwired library
`tools/bridge_segment_chain.py` (pull request 2323).

### 2. Sealing

Only the writer seals, and only while it holds the append lock it already takes
for every event. When the active file passes the bound (proposed: 64 MiB) at a
row end, the writer:

1. writes the **seal intent** `events.seal-intent.json` (temporary name, flush,
   rename): the chain head it starts from, and the digest and length of the
   segment it is about to seal;
2. copies the active bytes to `archive/<sha256>.jsonl.part`, flushes, verifies
   the digest by a fresh read, and renames it into place;
3. creates the next active file, empty, under a temporary name, and reads its
   file identity (the same volume and file id notion the present readers and
   cursors already use);
4. writes the new manifest to a temporary name, flushes, and renames it over
   the old one. The manifest carries the new entry **and the identity of the
   active file it belongs to**, which is the file made in step 3;
5. renames the file of step 3 over `events.jsonl`;
6. removes the seal intent.

**What a reader accepts.** Readers do not take the append lock, so they can
arrive at any point of this sequence, crash or no crash. A reader accepts the
history only when both hold, each a constant-time check:

- no seal intent exists, and
- the identity of `events.jsonl` equals the active identity in the manifest.

Otherwise it refuses, or waits a short bounded time and checks again; it never
reads. A gate that still can not accept refuses. The same two checks are
repeated after the read, so a sealing that began during the read is seen.

**Every interruption, and its one recovery.** The writer recovers under the
append lock, before its next append, by comparing the manifest head with the
head recorded in the intent:

| Stopped after | What is on disk | Readers | Recovery |
|---|---|---|---|
| step 1 | intent only | refuse (intent) | manifest head equals the intent's start: roll back, remove the intent |
| step 2 | intent, unlisted segment or `.part` | refuse (intent) | roll back: remove that file only if its bytes equal the start of the active file, then the intent |
| step 3 | as above, plus an empty temporary file | refuse (intent) | roll back as above and remove the empty temporary file |
| step 4 | manifest lists the segment, `events.jsonl` still holds the same rows | refuse (intent, **and** active identity differs from the manifest) | manifest head is the new one: roll **forward**, do steps 5 and 6 |
| step 5 | new active in place, intent still present | refuse (intent) | roll forward: remove the intent |

The state after step 4 is the dangerous one: segment digest and chain both
verify and nothing is orphaned, yet segment plus active file would give the
sealed rows twice. It is refused twice over, by the intent and by the identity
binding, so it stays refused even if the intent file were lost. Recovery never
guesses: rolling back removes only a file proven to be a copy of the active
file's start, and rolling forward only completes a manifest already published.
If the intent names a head that is neither the manifest's head nor its
predecessor, or any file fails its check, the writer refuses and stops writing;
that is an operator matter.

The unwired library `tools/bridge_segment_chain.py` (pull request 2323)
classifies the states of steps 2 and 4 from the bytes alone, as an offline
check that needs neither the intent nor the identity. It does not yet know the
intent file or the active identity field; both are added with the step that
first writes them.

**Cost under the lock is not measured.** Writers wait only about 10 s for the
publication fence today, and that fence is already seen blocked for minutes.
Copy, flush, re-read and hash of 64 MiB inside the lock must stay well under
the writers' wait on both PowerShell versions, or the bound must be smaller,
or sealing must hash first and then rename the active file (which needs a
check of the sharing modes every reader opens it with). This must be measured
before the last step of the order of work (the writer that seals) is written.

### 3. A pin that survives rotation

Today the pin is the full token, so any rotation changes it and every lane
must be relaunched. Proposal: the launcher pins the **chain digest at launch**.
A running lane accepts a manifest when its pinned digest is an entry of the
manifest's chain and every later entry links correctly to it. A lane can then
verify a rotation that happened after its launch without trusting the marker:
the marker can only extend the chain the lane already trusts, never replace
or shorten it.

What this does not give: proof that the *content* of a segment sealed after
launch was honestly written. That is the same trust the lane already places in
the active file. It must be written down as such, not presented as more.

### 4. Readers

- **Default read**: the active file only. Monitors, next-action and tail reads
  never open a sealed segment.
- **History read**: by segment. The manifest's time range and row count are a
  description for people and for display. **No reader may use event time to
  decide which segments to skip** (see the gate rule below for why).
- **V1 has no trusted index.** The V1 chain rule (section 1) covers the
  segment digests and nothing else, and a V1 manifest entry has no field for
  an index: a reader of V1 refuses an entry with an unknown key. So nothing in
  V1 can bind an index to the chain, and a V1 reader that needs a sealed
  segment **reads that whole segment, verified against its manifest entry, or
  refuses**. A file that calls itself an index is never read for a decision.
  This holds for the replay de-duplication of `Restore-BridgeSpool` as well: it
  re-reads every segment it needs.
- **What that costs.** V1 keeps default reads small, because they open only
  the active file. It does **not** remove the whole-history parse measured
  above for a reader that needs history: that reader parses every sealed
  segment. V1 bounds the active file; it does not make history reads cheap.
- **A trusted index is a separate, later contract.** It needs its own
  versioned and reviewed specification, with a new manifest schema version
  whose chain rule covers the index digest, and with **verified
  completeness**: a proof, checkable by the reader, that the index names every
  row of the segment it describes. A digest alone is not enough, because a
  well-formed index that leaves a task out has a valid digest and would hide a
  veto. Until that contract exists and is reviewed, no index is trusted.
- **Gate readers** (`check_bridge_changes_requested.py`, `check_rco_pass_present`,
  `verify_bridge_consensus`): a veto or a pass for an open pull request may
  sit in a sealed segment. Event time can not select the segments, because the
  log is **not ordered by event time**: `Restore-BridgeSpool` appends replayed
  events at the tail with their original, older `ts_utc`, so a veto with an old
  time can sit in the newest segment and a time window would miss it. The rule:
  a gate read must have **complete coverage of the task it decides**. In V1
  that means one thing: the gate reads the active file and **every** segment of
  the chain in full, each verified against its manifest entry, and takes every
  row of the task from those bytes. A gate that cannot read and verify any one
  segment refuses. There is no shorter path in V1. A veto must never turn into
  a pass because a segment was skipped.

### 5. Cursors

A cursor becomes `{segment chain digest, offset, file identity}` in place of a
bare offset. A cursor into a sealed segment stays valid for ever, because the
segment never changes. A reader that finishes a segment moves to the next
entry of the chain. No cursor is converted at rotation, and no cursor can block
a rotation. The one-time conversion from today's offsets is the same arithmetic
as the tool prepared for the first cut, extended to name the segment.

### 6. Mind

On split and chained histories, `assemble_full_runtime` provides a
`_HistoryQueryBinding` for queries. Starting a writing owner requires the
separate `_assemble_history_owner` path and an explicit package grant.
The history descriptor alone is insufficient.

`_history_owner_anchor` in `tools/wd_mind_full_runtime.py` checks the pinned
`wd-mind-owner-history.json` against the identifier policy, the digest of
`wd-mind-history-prefix.json` and the `same_generation_append_only` rule.
A Bridge reader can follow a chain from an ancestor pin. A writing owner
requires the newest head. Appends can continue within that generation.
A new seal invalidates the grant even if the active file regains its old size.

After a seal, a query that checks the old grant before delivering an owner
candidate can put the owner on HOLD immediately. It clears the retained
candidate and refuses delivery. The refusal alone does not identify the
cause. Idle checks skip an owner already on HOLD.

If the idle check detects the stale grant while the owner is still READY,
the child can report OWNER_REBIND_REQUIRED. Until then the display can
still show a running owner. The child starts a 300-second timer when it
first sees the service ready, idle and holding a grant. Later checks start
at least 300 seconds after the last check finished and at least ten times
that check's duration later. A busy service delays the check. A seal does
not reset the timer.

When the child records `OWNER_REBIND_REQUIRED`, verify the new history head
and prepare a fresh package with a matching descriptor and grant before
restarting. Restarting with the old grant cannot restore service. An early
startup failure may occur before the launcher can show the rebind message.
This describes source behavior tested against synthetic histories. Deployment
requires a separate operator decision.

### 7. Moving today's single cut into a chain

The first cut (2026-12-19) is **not** in the layout of section 1. Its token is
`wd-history-v1-<cut>-<size>-<D>`, where `D` is the SHA-256 of the *whole*
history at the cut: archived prefix plus retained part. The archive file is
named `archive/<D>.jsonl` but holds only the prefix, so its name is not the
digest of its own bytes (`tools/check_bridge_changes_requested.py:1016-1025`;
`tests/tools/test_bridge_gate_history.py:29-40`). A chain entry needs the
digest `S` of the segment's own bytes. Renaming the file would break every
reader pinned to the token, so migration copies and never renames.

**Migration** (a cold, operator-run action, like the first cut; nothing here
is done by a lane):

1. Verify the present split the present way: prefix plus retained part hash
   to `D`, lengths match the token.
2. Compute `S`, the SHA-256 of the prefix alone. Copy `archive/<D>.jsonl` to
   `archive/<S>.jsonl.part`, verify `S` by a fresh read, rename into place.
3. Write `events.chain.json` with one entry for `S`, the identity of the
   present active file, and a `legacy` field holding the token, so a reader
   can check that entry 0 and the token describe the same cut (same length;
   `archive/<D>.jsonl` and `archive/<S>.jsonl` byte-equal).

`archive/<D>.jsonl`, `events.generation.json` and `events.jsonl` are not
touched. The manifest names `<D>.jsonl` as the legacy copy, so it is not taken
for an unlisted segment.

**Reads through the migration.** Two kinds of reader exist side by side:

- a reader pinned to the token reads exactly the files it reads today, by the
  code it runs today. Nothing it reads has changed;
- a reader pinned to a chain digest reads the manifest and `archive/<S>.jsonl`.

Both see the same bytes. While the `legacy` field is present, **no sealing is
allowed**: the writer refuses to seal, because a second segment would reset
the active file and the token would then describe files that no longer exist.

**Pin transition.** The launcher gives a lane the chain digest only when the
lane's code can read a chain; otherwise the token, as today. When every lane
and every scheduled reader has been relaunched on a chain pin, the operator
removes the `legacy` field, the old marker and `archive/<D>.jsonl` in one cold
step. From then on a reader that still holds a token refuses with the pin
error it has today; it can not silently read less. Sealing is allowed only
after this step.

**Rollback.** Until that cold step, rollback is to remove `events.chain.json`
and `archive/<S>.jsonl`; the old files were never changed, so the old state is
byte-for-byte what it was. After the first sealing in the new form there is no
rollback to the token form short of rebuilding one file from all segments;
that point must be named to the operator before it is crossed, with a verified
copy of the whole shared folder taken first.

## Order of work

Each step is its own pull request and leaves the system working.

1. **Readers accept a chain of length one** under the new manifest name, with
   the old marker and its token still accepted (section 7). No behaviour
   change for a reader pinned to the token.
2. **Chain of any length** in every reader, with the gate coverage rule (full
   verified read of every segment) and its refusal tests.
3. **Pin by chain digest** in the launchers and the three pin readers.
4. **Cursor form** with segment name; one-time conversion.
5. **Writer seals automatically** at the bound. Last, because it is the only
   step that changes live data by itself.

A per-segment index is **not** a step of V1. It is the separate contract
described in section 4 and starts only after that contract is reviewed.

Time matters: at about 17 MiB of room and a measured growth of a few MiB a
day, five pull requests may not all land before the bound. Interim proposed in
review: land steps 1 and 2 first, then do one more manual cold seal with the
kit used for the first cut, and only then steps 3 to 5. The operator and Lead
decide; a cold seal is an operator action.

## Tests each step needs

- A change of bytes between the check and the read, for every reader that
  verifies a digest. The first cut had this defect in the reply index
  (pull request 2320, found by review).
- A crash at each point of the sealing sequence, with every reader run against
  the state it leaves, and the writer's recovery run from it. For the state
  after manifest publication and before the active file is replaced: readers
  must refuse with the intent present and also with the intent removed by
  hand; recovery must roll forward and leave no row twice and no row lost.
- A reader that starts before a sealing and finishes after it must refuse or
  retry, never return a mix.
- Migration of a split made the present way: token readers and chain readers
  return the same bytes before, during and after; sealing is refused while the
  legacy field is present; rollback restores the old files byte for byte; a
  token reader after the cold step refuses.
- A veto in the oldest segment of an open task, with the gate reading through
  the rotation; and the same with one segment missing, which must refuse.
- **Replay out of time order**: a veto whose `ts_utc` is older than every row
  of the oldest segment, appended at the tail and then sealed into the newest
  segment (what `Restore-BridgeSpool` does). The gate must still see it. The
  same test must fail against a reader that selects segments by time, so the
  test is known to be able to fail.
- **No index is read in V1**: with a file beside a segment that claims to be
  its index and leaves the veto's task out, the gate must still find the veto,
  because it reads the segment in full. A manifest entry that carries an index
  field must be refused as an unknown key.
- Replay de-duplication across several segments gives the same result as one
  full read of the same rows in a single file.
- The tests of a trusted index (absent, changed, swapped, well-formed but
  incomplete, and incomplete with a matching digest) belong to the separate
  index contract, not to V1.
- A lane launched before a rotation reading after it, and the same against a
  manifest that drops or reorders an entry, which must refuse.
- Both PowerShell versions for every script the launcher or a lane runs.
- Time and memory at 64 MiB active with 1 GiB sealed.

## Not decided here

- Whether replacing `events.jsonl` by rename works while other processes have
  it open, on both PowerShell versions and in the Python readers. If it does
  not, steps 3 to 5 of sealing need another way to give the next active file
  a new identity; the reader rule stays the same.

- The bound. 64 MiB is a proposal; the right figure follows from measurement.
- Retention: how many segments stay on disk, and who may move old ones away.
- Whether the capacity observer and other scheduled tasks, which get no pin
  from a launcher today, read the chain or stay out of the bridge.
- When to deploy owner support and whether to shorten the status delay after a seal.

## Limits of this note

It is written from reading main `9961be3d` and from one lane's measurements.
The coverage rule, the cost under the lock and the interim order came from
review by the second reviewer lane and by Lead. An earlier head of this note
said that an index digest in the manifest entry was covered by the chain
digest. That was wrong: the V1 chain rule covers segment digests only. Lead
found it, and the index is now deferred to its own contract (section 4). That
replayed events keep their old time is stated in the header of
`.agent-bridge/bin/Restore-BridgeSpool.ps1` (order note, line 16); the rest of
that script was not re-read for this note.
The writer's lock code, the supervisor's reads and the full list of scheduled
readers were not traced for it. Nothing here was run against live data.
