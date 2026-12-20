# Bridge rolling sealed segments V1 (design note)

Status: **proposal, nothing implemented**. Author: fable-5, 2026-12-20.
This note changes no code and grants no authority. Every step below that
touches a reader, the writer, a launcher or a gate is class (a) work: it lands
by pull request with an explicit operator signature.

## Why

The bridge log is one append-only file that every reader parses from the
start. On 2026-12-19 the first history cut went live (pull requests 2315 to
2320). It works, and it showed three limits of the single-cut form.

| Limit | Where it comes from (main `9961be3d`) |
|---|---|
| A full snapshot stops at 256 MiB and 100 000 rows | `.agent-bridge/bin/Read-AgentBridge.ps1:125-129`, `.agent-bridge/bin/BridgeIncrementalReader.ps1:229-230` |
| The reply index has its own bounds, 1 GiB of history and a 128 MiB cache | `.agent-bridge/bin/BridgeReplyIndex.ps1:9,15` |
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
shared/events.chain.json           chain manifest (replaces events.generation.json)
shared/events.jsonl                active file
```

The manifest lists the segments in order. Each entry holds the segment digest,
its byte length, its row count, its first and last event time, and the **chain
digest**: SHA-256 over the previous chain digest and this segment digest. The
chain digest of the newest entry names the whole sealed history in one value.
The single cut of today is a chain of length one, so migration is a rewrite of
the marker and nothing else.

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

1. copies the active bytes to `archive/<sha256>.jsonl.part`, flushes, verifies
   the digest by a fresh read, and renames it into place (and, from the step
   that adds indexes, writes the segment index the same way);
2. writes the new manifest to a temporary name, flushes, and renames it over
   the old one;
3. starts a new, empty active file.

A crash between any two steps must leave a state every reader either accepts
as the old chain or refuses. Step 1 alone leaves an unbound archive; the
present orphan check refuses that (`tools/check_bridge_changes_requested.py:976-987`),
so the design needs an explicit, bounded recovery for exactly that state: a
`.part` or digest-named file that the manifest does not list, whose bytes equal
the start of the active file, may be removed by the writer under the lock.
Nothing else may be removed.

Steps 1 and 2 without step 3 leave a second state: the manifest lists the new
segment while the same rows are still at the start of the active file. A
reader of segment plus active file would see those rows twice. Every reader
must detect this (the first bytes of the active file hash to the newest listed
segment) and either skip that prefix or refuse; the writer finishes step 3
under the lock. The unwired library `tools/bridge_segment_chain.py` classifies
both states and changes nothing on disk.

**Cost under the lock is not measured.** Writers wait only about 10 s for the
publication fence today, and that fence is already seen blocked for minutes.
Copy, flush, re-read and hash of 64 MiB inside the lock must stay well under
the writers' wait on both PowerShell versions, or the bound must be smaller,
or sealing must hash first and then rename the active file (which needs a
check of the sharing modes every reader opens it with). This must be measured
before step 6 is written.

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
- **Segment index**: persisted per sealed segment, built once when the segment
  is sealed. It maps each request id and each task id to the rows of that
  segment. The index of the active file is the only part rebuilt. This removes
  the whole-history parse measured above. The same index serves the replay
  de-duplication of `Restore-BridgeSpool`, which would otherwise re-read every
  segment.
- **The index is bound, or it is not used.** The digest of each index is a
  field of its manifest entry and so is covered by the chain digest. A reader
  verifies the index bytes against that digest in the same read that it parses,
  and checks that the index names the segment it sits beside. An index that is
  absent, fails its digest, or is not named by the manifest is never trusted:
  the reader falls back to reading that whole segment, or refuses. An unbound
  index could hide a veto simply by leaving a task out.
- **Gate readers** (`check_bridge_changes_requested.py`, `check_rco_pass_present`,
  `verify_bridge_consensus`): a veto or a pass for an open pull request may
  sit in a sealed segment. Event time can not select the segments, because the
  log is **not ordered by event time**: `Restore-BridgeSpool` appends replayed
  events at the tail with their original, older `ts_utc`, so a veto with an old
  time can sit in the newest segment and a time window would miss it. The rule:
  a gate read must have **complete coverage of the task it decides**. For the
  active file and for every segment of the chain, with no exception, the gate
  either (a) proves from that segment's verified, manifest-bound index that
  the segment holds no row of the task, or (b) reads every row of the task
  from the verified segment. A segment with no trusted index is read in full.
  A gate that can do neither for any one segment refuses. Reading all segments
  in full is always a correct, slower answer. This is the hardest part and
  needs its own adversarial review: a veto must never turn into a pass because
  an index was missing, stale, unbound or wrong.

### 5. Cursors

A cursor becomes `{segment chain digest, offset, file identity}` in place of a
bare offset. A cursor into a sealed segment stays valid for ever, because the
segment never changes. A reader that finishes a segment moves to the next
entry of the chain. No cursor is converted at rotation, and no cursor can block
a rotation. The one-time conversion from today's offsets is the same arithmetic
as the tool prepared for the first cut, extended to name the segment.

### 6. Mind

The Mind owner cannot start on a split history at all today, by design
(`tools/wd_mind_full_runtime.py:1180-1182,1216-1219,4280`). This note does not
change that. Whether an owner may run on a chained history is a separate
decision, because it changes what Mind may keep in memory. Until it is made,
the launcher should report Mind as query only instead of failed.

## Order of work

Each step is its own pull request and leaves the system working.

1. **Readers accept a chain of length one** under the new manifest name, with
   the old marker still accepted. No behaviour change.
2. **Per-segment index** (request id and task id) for sealed parts, with its
   digest in the manifest entry. Measurable gain at once.
3. **Chain of any length** in every reader, with the gate coverage rule and its
   refusal tests.
4. **Pin by chain digest** in the launchers and the three pin readers.
5. **Cursor form** with segment name; one-time conversion.
6. **Writer seals automatically** at the bound. Last, because it is the only
   step that changes live data by itself.

Time matters: at about 17 MiB of room and a measured growth of a few MiB a
day, six pull requests may not all land before the bound. Interim proposed in
review: land steps 1 and 3 first, then do one more manual cold seal with the
kit used for the first cut, and only then steps 4 to 6. The operator and Lead
decide; a cold seal is an operator action.

## Tests each step needs

- A change of bytes between the check and the read, for every reader that
  verifies a digest. The first cut had this defect in the reply index
  (pull request 2320, found by review).
- A crash at each point of the sealing sequence, with every reader run against
  the state it leaves.
- A veto in the oldest segment of an open task, with the gate reading through
  the rotation; and the same with one segment missing, which must refuse.
- **Replay out of time order**: a veto whose `ts_utc` is older than every row
  of the oldest segment, appended at the tail and then sealed into the newest
  segment (what `Restore-BridgeSpool` does). The gate must still see it. The
  same test must fail against a reader that selects segments by time, so the
  test is known to be able to fail.
- For the index of one segment in turn: absent, one byte changed, replaced by
  a valid index of another segment, replaced by a well-formed index that
  leaves the veto's task out with the manifest digest unchanged, and the same
  with the manifest digest changed to match. The first four must still find
  the veto (by full read) or refuse; the fifth must refuse on the chain. None
  may pass.
- Replay de-duplication across several segments gives the same result with
  indexes as with a full re-read.
- A lane launched before a rotation reading after it, and the same against a
  manifest that drops or reorders an entry, which must refuse.
- Both PowerShell versions for every script the launcher or a lane runs.
- Time and memory at 64 MiB active with 1 GiB sealed.

## Not decided here

- The bound. 64 MiB is a proposal; the right figure follows from measurement.
- Retention: how many segments stay on disk, and who may move old ones away.
- Whether the capacity observer and other scheduled tasks, which get no pin
  from a launcher today, read the chain or stay out of the bridge.
- The Mind owner question above.

## Limits of this note

It is written from reading main `9961be3d` and from one lane's measurements.
The coverage rule, the bound index, the cost under the lock and the interim
order came from review by the second reviewer lane and by Lead. That replayed
events keep their old time is stated in the header of
`.agent-bridge/bin/Restore-BridgeSpool.ps1` (order note, line 16); the rest of
that script was not re-read for this note.
The writer's lock code, the supervisor's reads and the full list of scheduled
readers were not traced for it. Nothing here was run against live data.
