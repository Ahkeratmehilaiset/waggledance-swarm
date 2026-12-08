"""Offline provenance check for the source rows a replayed answer cites.

For each cited source ID the checker answers one question: may this row be counted as current
evidence for this recipient at this cut-off? It does not judge whether the answer is right
(that is the grader's job) and it never reads anything but the bytes it is given.

Source IDs are SHA-256 of one JSONL row of the frozen prefix without its LF, the same identity
tools/wd_mind_paired_replay.py uses. A row is visible when it parses as a JSON object, its
`agent` is in the scope's allowed authors and its `ts_utc` is not later than the cut-off.

Verdicts, in this order:
  denied      the row is not in the prefix, is after the cut-off, is outside the scope, or its
              visibility cannot be decided. One reason token ("not_visible") for all of them, so
              the verdict says nothing about rows the recipient may not see.
  unknown     the row is visible but a field the supersession rules need is malformed.
  stale       a later visible row replaces it through an explicit link (rules below).
  admissible  visible and no explicit replacement exists.

Explicit replacement links (a newer row in the same task is NOT one: two independent
decisions in one task both stay admissible):
  re_answer       the same agent answers the same request again: a later row with status
                  "answered" and the same in_reply_to_request_id (progress, acknowledgement and
                  closeout rows are not answers and replace nothing).
  closeout        the requester closes its own request: status "superseded" with
                  in_reply_to_request_id equal to the cited row's request_id.
  retraction      the same agent posts a clearing status from a closed list (exact match, so
                  negated forms such as changes_requested_not_resolved never count; the list is
                  the CLEAR set of tools/bridge_event_taxonomy.py plus changes_requested_retracted)
                  on the same task and the same PR (both rows name no PR also counts as the same);
                  it replaces only that agent's earlier OBJECTIONS (type finding or blocked, or a
                  blocking status), never a pass.
  newer_head      the same agent posts a decision on the same PR at a different head.
A decision's PR is payload.pr or payload.pr_number and its head payload.head or payload.exact_head;
when both spellings are present and differ, or a value is malformed, the row is unknown. A row
that would be unknown can never replace another row.
Only visible rows can replace, and superseded_by lists only visible row IDs. A stale row is
still the right evidence for a question about the earlier state; that use is the scorer's call.

Use check_citations() from Python, or write verdict rows for a paired replay manifest:
  python -m tools.wd_mind_answer_provenance verdicts --manifest M --runs R --out O
The library function performs no file, network or process access.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys


SCHEMA = "wd.mind-answer-provenance.v1"
REPLAY_SCHEMA = "wd.mind-paired-replay.v1"
VERDICTS = ("admissible", "stale", "denied", "unknown")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_HEAD = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_UTC = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(?:Z|\+00:00)\Z")
# Exact sets, no pattern matching, so a negated status can never read as a retraction.
_CLEARING = frozenset({"changes_requested_retracted", "changes_requested_resolved",
                       "changes_requested_cleared", "block_retracted"})
_OBJECTIONS = frozenset({"changes_requested", "finding", "veto", "hold", "rco_fail", "rco_reject",
                         "review_failed"})
_OBJECTION_TYPES = frozenset({"finding", "blocked"})


class ProvenanceError(ValueError):
    """Invalid input to the checker (never raised for a row that is merely not visible)."""


def _require(condition, reason):
    if not condition:
        raise ProvenanceError(reason)


def parse_utc(value):
    """Integer nanoseconds since the epoch for a UTC timestamp (Z or +00:00, up to nine fraction
    digits, compared at full precision); None if invalid."""
    if type(value) is not str:
        return None
    match = _UTC.fullmatch(value)
    if match is None:
        return None
    try:
        moment = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    whole = int((moment - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds())
    return whole * 1_000_000_000 + int((match.group(2) or "").ljust(9, "0"))


def source_id(line):
    return hashlib.sha256(line).hexdigest()


def index_prefix(prefix):
    """Map source ID to (position, parsed object or None) for a frozen JSONL prefix (bytes)."""
    _require(type(prefix) is bytes, "prefix must be bytes")
    _require(not prefix or prefix.endswith(b"\n"), "prefix must end at a row boundary")
    index = {}
    for position, line in enumerate(prefix[:-1].split(b"\n") if prefix else ()):
        try:
            row = json.loads(line.decode("utf-8"))
        except ValueError:
            row = None
        index.setdefault(source_id(line), (position, row if type(row) is dict else None))
    return index


def _text(row, key):
    value = row.get(key)
    return value if type(value) is str and value else None


def _payload(row):
    payload = row.get("payload")
    return payload if type(payload) is dict else {}


def _binding(row):
    """(pr, head, ok) of a decision row; ok is False when a present field is malformed."""
    payload = row.get("payload")
    if payload is None:
        return None, None, True
    if type(payload) is not dict:
        return None, None, False
    pr = _one(payload, "pr", "pr_number", lambda v: type(v) is int and v > 0)
    head = _one(payload, "head", "exact_head", lambda v: type(v) is str and _HEAD.fullmatch(v) is not None)
    if pr is _BAD or head is _BAD:
        return None, None, False
    return pr, head, True


_BAD = object()


def _one(payload, first, second, valid):
    """The value under either spelling; _BAD when malformed or when both are present and differ."""
    values = [payload[key] for key in (first, second) if payload.get(key) is not None]
    if not values:
        return None
    if any(not valid(value) for value in values) or any(value != values[0] for value in values):
        return _BAD
    return values[0]


def _visible_rows(index, cutoff, allowed):
    rows = []
    for ident, (position, row) in index.items():
        if row is None:
            continue
        agent, moment = _text(row, "agent"), parse_utc(row.get("ts_utc"))
        if agent is not None and agent in allowed and moment is not None and moment <= cutoff:
            rows.append((position, ident, row))
    rows.sort(key=lambda item: item[0])
    return rows


def _links(visible):
    """Lookup tables of the later rows that can carry an explicit replacement link."""
    answers, closeouts, retractions, decisions = {}, {}, {}, {}  # keyed for later-row lookups
    for position, ident, row in visible:
        if _malformed(row) is not None:
            continue  # a row the checker cannot read never replaces anything
        agent, status, task = row["agent"], _text(row, "status"), _text(row, "task_id")
        reply_to = _text(row, "in_reply_to_request_id")
        if reply_to is not None and status == "superseded":
            closeouts.setdefault((agent, reply_to), []).append((position, ident))
        elif reply_to is not None and status == "answered":
            answers.setdefault((agent, reply_to), []).append((position, ident))
        pr, head, ok = _binding(row)
        if task is not None and status in _CLEARING:
            retractions.setdefault((agent, task), []).append((position, ident, pr))
        if row.get("type") == "decision" and pr is not None and head is not None:
            decisions.setdefault((agent, pr), []).append((position, ident, head))
    return answers, closeouts, retractions, decisions


def _malformed(row):
    """The reason token when a link field the rules read is malformed, else None."""
    for key in ("in_reply_to_request_id", "request_id", "task_id", "status", "type"):
        if key in row and row[key] is not None and _text(row, key) is None:
            return "link_field_malformed"
    if not _binding(row)[2]:
        return "decision_binding_malformed"
    return None


def _verdict(position, row, links):
    answers, closeouts, retractions, decisions = links
    agent, status, task = row["agent"], row.get("status"), row.get("task_id")
    reason = _malformed(row)
    if reason is not None:
        return "unknown", reason, []
    pr, head, _ = _binding(row)
    later = set()
    reply_to = _text(row, "in_reply_to_request_id")
    if reply_to is not None and status != "superseded":
        later.update((p, i) for p, i in answers.get((agent, reply_to), ()) if p > position)
    request = _text(row, "request_id")
    if request is not None:
        later.update((p, i) for p, i in closeouts.get((agent, request), ()) if p > position)
    if task is not None and (row.get("type") in _OBJECTION_TYPES or status in _OBJECTIONS):
        later.update((p, i) for p, i, other in retractions.get((agent, task), ()) if p > position and other == pr)
    if row.get("type") == "decision" and pr is not None and head is not None:
        later.update((p, i) for p, i, other in decisions.get((agent, pr), ()) if p > position and other != head)
    if later:
        return "stale", "explicit_supersession", [i for _, i in sorted(later)]
    return "admissible", "no_explicit_supersession", []


def check_citations(citations, index, *, as_of, allowed_authors):
    """Return one verdict dict per cited source ID, in input order (duplicates kept).

    citations: list of 64-hex source IDs. index: result of index_prefix(). as_of: UTC cut-off.
    allowed_authors: the agents the recipient may see. Pure: no I/O.
    """
    cutoff = parse_utc(as_of)
    _require(cutoff is not None, "as_of must be a UTC timestamp")
    _require(type(citations) in (list, tuple), "citations must be a list")
    _require(type(allowed_authors) in (list, tuple, set, frozenset)
             and all(type(a) is str and a for a in allowed_authors), "allowed_authors must be names")
    _require(type(index) is dict, "index must come from index_prefix")
    for cited in citations:
        _require(type(cited) is str and _HASH.fullmatch(cited) is not None, "citation must be a 64-hex source ID")
    visible = _visible_rows(index, cutoff, frozenset(allowed_authors))
    by_id = {ident: (position, row) for position, ident, row in visible}
    links = _links(visible)
    out = []
    for cited in citations:
        if cited not in by_id:
            verdict, reason, replaced = "denied", "not_visible", []
        else:
            verdict, reason, replaced = _verdict(*by_id[cited], links)
        out.append({"source_event_sha256": cited, "verdict": verdict, "reason": reason, "superseded_by": replaced})
    return out


# ---- CLI: verdict rows for a wd.mind-paired-replay.v1 manifest -------------------------------------

def _read_pinned(root, name, digest):
    _require(type(name) is str and name and Path(name).name == name and name not in (".", ".."),
             "pinned file must be a plain file name")
    _require(type(digest) is str and _HASH.fullmatch(digest) is not None, "pinned digest missing")
    raw = (root / name).read_bytes()
    _require(hashlib.sha256(raw).hexdigest() == digest, "pinned file digest mismatch")
    return raw


def _object(raw):
    value = json.loads(raw.decode("utf-8"))
    _require(type(value) is dict, "expected a JSON object")
    return value


def verdict_rows(manifest_path, runs_path):
    """Provenance rows (one per case, recipient and cited source) for a paired replay manifest."""
    manifest_path = Path(manifest_path)
    manifest = _object(manifest_path.read_bytes())
    _require(manifest.get("schema") == REPLAY_SCHEMA, "unsupported manifest schema")
    _require(parse_utc(manifest.get("as_of")) is not None, "manifest as_of invalid")
    root = manifest_path.parent
    prefix = _read_pinned(root, manifest.get("source_file"), manifest.get("prefix_sha256"))
    scope = _object(_read_pinned(root, manifest.get("scope_file"), manifest.get("scope_sha256")))
    recipient, authors = scope.get("recipient_id"), scope.get("allowed_authors")
    _require(type(recipient) is str and recipient and type(authors) is list, "invalid scope")
    cases = manifest.get("cases")
    _require(type(cases) is list and cases, "manifest must have cases")
    case_ids = set()
    for case in cases:
        _require(type(case) is dict and type(case.get("case_id")) is str, "invalid case")
        _require(case.get("recipient_id") == recipient, "case outside supplied scope")
        case_ids.add(case["case_id"])
    index = index_prefix(prefix)
    wanted = []
    raw = Path(runs_path).read_bytes()
    for line in raw.removesuffix(b"\n").split(b"\n") if raw else ():
        run = _object(line)
        _require(run.get("case_id") in case_ids, "run for unknown case")
        cited = run.get("source_event_sha256")
        _require(type(cited) is list, "run citations must be a list")
        wanted.extend((run["case_id"], ident) for ident in cited)
    seen, rows = set(), []
    pairs = [pair for pair in wanted if not (pair in seen or seen.add(pair))]
    checked = check_citations([ident for _, ident in pairs], index, as_of=manifest["as_of"], allowed_authors=authors)
    for (case_id, _), result in zip(pairs, checked):
        rows.append({"schema": SCHEMA, "case_id": case_id, "recipient_id": recipient,
                     "prefix_sha256": manifest["prefix_sha256"], "scope_sha256": manifest["scope_sha256"],
                     "as_of": manifest["as_of"], **result})
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("verdicts", help="write provenance rows for a paired replay manifest")
    command.add_argument("--manifest", required=True)
    command.add_argument("--runs", required=True)
    command.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        rows = verdict_rows(args.manifest, args.runs)
    except (ProvenanceError, OSError, ValueError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    body = b"".join((json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n").encode() for row in rows)
    try:
        with open(args.out, "xb") as handle:
            handle.write(body)
    except OSError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"rows": len(rows), "out_sha256": hashlib.sha256(body).hexdigest()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
