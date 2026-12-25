# SPDX-License-Identifier: BUSL-1.1
"""Rule 9 preflight: refuse autonomous merge when a peer has blocked on bridge.

CLAUDE.md Rule 9 lists four conditions for autonomous merge:
  a) PR head SHA matches local EXPECTED_HEAD
  b) all required CI checks are green
  c) GitHub mergeable state is clean / mergeable
  d) no rule in CLAUDE.md is violated

GitHub-side gh pr view covers (a), (b), (c) and the charter-denylist part of
(d). But (d) also requires that no peer has emitted a blocking review on the
bridge for the same task_id. A peer's bridge-side decision changes_requested
event is NOT reflected in gh pr view at all, so the existing tooling can
race past it.

This tool fills that gap. It refuses if a peer has emitted a
``decision`` event with a blocking status (``changes_requested``,
``rco_block``, ``blocked``) for the given task_id AFTER the most recent
RCO pass / acknowledgement event from the SAME peer (so a fresh approval
overrides an older block). Build-consensus pass events also clear an older
block from the same peer; this keeps the peer-veto gate aligned with the
promotion-consensus vocabulary.

Designed to be called BEFORE ``gh pr merge --squash --match-head-commit`` and
ANDed with ``tools/check_rco_pass_present.py``. Absence of a peer block is not
an approval signal by itself.

    python tools/check_bridge_changes_requested.py \\
        --task-id <task_id> --head <reviewed_sha> --from-agent claude --bridge-root .agent-bridge

Exit codes:
  0  no peer block found, safe to merge
  3  peer block found (most recent peer-decision for this task_id was blocking)
  2  argument error / unreadable events file
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from waggledance.core.bridge_identity_registry import (  # noqa: E402
    bridge_identity_binding_status,
    load_bridge_identity_registry,
)
from waggledance.core.work_queue import resolve_bridge_root  # noqa: E402

# Cause-B fix (#1387 latch-bypass): authority for a TYPE-based veto comes from the
# single-source P2/D5 taxonomy, never a hardcoded copy (a divergent copy is the
# narrower-than-real-set trap that produced #1387). BLOCK_BY_TYPE = {finding,
# blocked}; RCO_GATED_TYPES = {finding} (a finding vetoes only from a recognized
# RCO). The recognized-RCO set is single-sourced from the RCO-pass verifier.
from waggledance.core.bridge_log_reader import _GenerationError, _read_generation  # noqa: E402
from tools.bridge_event_taxonomy import (  # noqa: E402
    BLOCK_BY_TYPE as _TAXONOMY_BLOCK_BY_TYPE,
    RCO_GATED_TYPES as _TAXONOMY_RCO_GATED_TYPES,
)
from tools.bridge_accepted_queue_preflight import (  # noqa: E402
    _canonical_history_identity,
    _open_bound_canonical_leaf,
    _stat_is_reparse,
    check_accepted_queue_complete,
)

# Recognized RCO set per CLAUDE.md Rule 9a / the bridge-consensus contract. Defined
# locally (NOT imported) because ``tools.check_rco_pass_present`` imports THIS module
# -> importing it back would be a circular import. The canonical source is
# ``check_rco_pass_present.DEFAULT_RCO_AGENTS``; a drift-guard test asserts the two
# stay equal (test-time import, no cycle).
_RECOGNIZED_RCOS = frozenset({"claude-rco-1", "claude-rco-2", "claude-rco-3"})

from tools.bridge_rco_enrollment import (  # noqa: E402
    load_rco_enrollment_context,
    rco_event_enrollment_matches,
)
INFORMATIONAL_FINDING_STATUSES = frozenset(
    {"info", "informational", "fyi", "note", "advisory"}
)


DEFAULT_BRIDGE_ROOT = Path(".agent-bridge")
BLOCKING_STATUSES = frozenset(
    {
        "changes_requested",
        "rco_block",
        "blocked",
        "rco_blocked",
        "block_requested",
    }
)
BLOCKING_EVENT_TYPES = frozenset(
    {"decision", "rco_review", "finding", "blocked", "test"}
)
CLEAR_EVENT_TYPES = frozenset({"decision", "rco_review", "finding", "done", "test"})
RCO_RETRACTION_EVENT_TYPES = frozenset({"decision", "rco_review"})
BLOCKING_CLEAR_TOKENS = frozenset({"clear", "cleared"})
BLOCKING_RESOLUTION_TOKENS = frozenset(
    {"clear", "cleared", "resolved", "retracted", "withdrawn"}
)
BLOCKING_RESOLUTION_NEGATION_TOKENS = frozenset(
    {
        "active",
        "arent",
        "cannot",
        "cant",
        "denied",
        "failed",
        "failing",
        "fails",
        "incomplete",
        "isnt",
        "never",
        "no",
        "not",
        "open",
        "ongoing",
        "outstanding",
        "persist",
        "persistent",
        "persisting",
        "persists",
        "refused",
        "rejected",
        "still",
        "uncleared",
        "unresolved",
        "unretracted",
        "unwithdrawn",
        "wont",
        "without",
        "yet",
    }
)
BLOCKING_CLEAR_COORDINATION_TOKENS = frozenset(
    {"needed", "required", "request", "requested", "supersede", "superseded"}
)
BLOCKING_WORD_TOKENS = frozenset({"block", "blocked", "blocks", "blocking"})
NON_BLOCKING_BLOCK_PHRASES = frozenset(
    {
        "not_blocked",
        "not_blocking",
        "not_a_blocker",
    }
)
NO_CHANGES_REQUESTED_CLEAR_STATUSES = frozenset(
    {
        "no_changes_requested",
        "no_changes_requested_approved",
    }
)
CHANGES_REQUESTED_EXACT_BLOCK_PREFIXES = (
    "changes_requested",
    "rco_changes_requested",
)
CHANGES_REQUESTED_NON_BLOCKING_SUFFIXES = frozenset(
    {
        "concurrence",
        "payload_corrected",
        "addressed_exact_head_ci_pending",
        "resolved",
        "resolved_ci_green",
        "resolved_ci_pending",
        "cleared",
        "cleared_ci_green",
        "cleared_ci_pending",
        "block_clear",
        "block_cleared",
        "block_resolved",
        "retracted",
        "withdrawn",
    }
)
NON_BLOCKING_CONTEXT_STATUS_PREFIXES = (
    "ack_",
    "acknowledged_",
    "answered_",
    "received_",
)
NON_BLOCKING_CONTEXT_STATUS_SEGMENTS = (
    "_advisory_",
    "_corrected_",
    "_correction_",
    "_forwarded_",
    "_no_remaining_issues_",
    "_open_followup_",
    "_resolves_",
    "_still_monitoring_",
)
NO_BLOCK_CLEAR_STATUSES = frozenset(
    {
        "approved_waiver_block_cleared",
        "lead_no_blocker_rco_pending",
        "producer_no_block_reemit_required",
    }
)
APPROVAL_STATUSES = frozenset(
    {
        "rco_pass",
        "rco_pass_pending_ci",
        # rco_pass_operator_merge_required is RETIRED (2026-06-20): RCO status is
        # pass/block ONLY; the merge PATH is set by charter (allowlist =
        # autonomous-ok; denylist/off-allowlist = operator-sign), never by an RCO
        # status variant. RCOs post plain rco_pass and convey operator-merge in
        # the message. Dropping it here is the retirement signal. A stray variant
        # never opens a merge: as a recognized RCO's decision/rco_review it is
        # that RCO's block (_is_rco_decision_block_status, Cause-B); from any
        # other peer, _is_approval_status's generic {rco,pass} token fallback
        # still reads it as a block-clearing approval; and check_rco_pass_present
        # intentionally does NOT recognize it as a qualifying pass, so the RCO
        # slot fails toward STUCK, never open.
        "build_consensus_pass",
        "approved",
        "approved_ci_green",
        "acknowledged",
    }
)
DONE_APPROVAL_STATUSES = frozenset({"approved_ci_green"})
# Cause-B C1/C2 (operator directive 2026-10-04). Approval detection falls back
# to tokens ({rco, pass} / approved / acknowledged), so a negated or withheld
# pass such as ``rco_pass_withheld``, ``not_approved`` or
# ``rco_pass_retracted_ci_failure_confirmed`` read as an APPROVAL and replaced a
# recognized RCO's own standing veto (C1). A recognized RCO's later decision
# that holds or vetoes (``hold``, ``veto_maintained_*``, ``do_not_merge``) has
# no block word and was ignored, so its earlier pass stood (C2).
#
# A recognized RCO's decision/rco_review is therefore read by an exact
# allowlist (``_is_rco_decision_block_status``): an exact approval or an exact
# clear keeps its meaning, an exact tooling record status stays a no-op, and
# anything else is that RCO's block. A token rule
# was tried first and rejected because word bags cannot see negation scope:
# ``veto_not_retracted`` read as resolved and ``rco_pass_not_withheld`` as
# withheld (Grok advisory review, 2026-10-04). For other peers, a non-exact
# approval that carries a negation or withholding token is no longer an
# approval. Fail closed: an unclear RCO status costs a hold that an exact
# ``rco_pass`` clears; it never opens a merge.
APPROVAL_DISQUALIFYING_TOKENS = frozenset(
    {
        "arent",
        "cannot",
        "cant",
        "declined",
        "denied",
        "disapproved",
        "dont",
        "fail",
        "failed",
        "failing",
        "fails",
        "held",
        "hold",
        "holding",
        "holds",
        "invalid",
        "invalidated",
        "isnt",
        "never",
        "no",
        "non",
        "not",
        "refused",
        "rejected",
        "rescinded",
        "retracted",
        "revoked",
        "superseded",
        "unapproved",
        "veto",
        "vetoed",
        "vetoes",
        "vetoing",
        "withdrawn",
        "withheld",
        "withhold",
        "withholding",
        "withholds",
        "without",
        "wont",
    }
)
# Exact record statuses that bridge tooling posts as ``decision`` events after
# a merge or an operator action (merge receipt, post-merge RCO close). They are
# not review verdicts, so they neither block nor clear (unchanged behaviour).
RCO_NEUTRAL_RECORD_STATUSES = frozenset(
    {
        "autonomous_merge_receipt",
        "merged_operator_authorized",
        "operator_authorized",
        "rco_closed_postmerge",
    }
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Refuse autonomous merge when a peer agent has blocked the PR "
            "via a bridge decision changes_requested event."
        ),
    )
    parser.add_argument(
        "--task-id",
        required=True,
        help="Bridge task_id under which the peer review was requested.",
    )
    parser.add_argument(
        "--from-agent",
        required=True,
        help="The agent attempting the merge (claude / codex / operator).",
    )
    parser.add_argument(
        "--author-agent",
        default="",
        help=(
            "Optional PR author agent. When provided, author approval signals "
            "are ignored as self-review, author clear/retraction signals can "
            "clear that author's prior block, and author blocking or "
            "changes-requested signals remain authoritative."
        ),
    )
    parser.add_argument(
        "--pr-number",
        type=int,
        default=None,
        help=(
            "Optional pull request number. When provided, peer blocks whose "
            "payload or task_id identifies this PR also block even if their "
            "bridge task_id differs from the implementation task."
        ),
    )
    parser.add_argument(
        "--bridge-root",
        type=Path,
        default=None,
        help=(
            "Path to the runtime .agent-bridge directory. Defaults to "
            "AGENT_BRIDGE_RUNTIME_ROOT / AGENT_BRIDGE_ROOT when set, then "
            "repo-local .agent-bridge."
        ),
    )
    parser.add_argument("--head", default="", help="Exact current reviewed commit for RCO repairs")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.head and not re.fullmatch("[0-9a-f]{40}", args.head):
        print("--head must be a full lowercase SHA", file=sys.stderr)
        return 2
    if not args.task_id or not args.task_id.strip():
        print("--task-id must not be empty", file=sys.stderr)
        return 2
    if not args.from_agent or not args.from_agent.strip():
        print("--from-agent must not be empty", file=sys.stderr)
        return 2

    bridge_root = resolve_bridge_root(args.bridge_root)
    events_path = bridge_root / "shared" / "events.jsonl"
    queue_preflight = check_accepted_queue_complete(
        bridge_root=bridge_root,
        events_path=events_path,
    )
    if not (
        queue_preflight.get("ok") is True
        and queue_preflight.get("complete") is True
    ):
        valid_but_incomplete = queue_preflight.get("ok") is True
        result = {
            "ok": valid_but_incomplete,
            "clear_to_merge": False,
            "decision": (
                "accepted_queue_incomplete"
                if valid_but_incomplete
                else "accepted_queue_preflight_failed"
            ),
            "error": "; ".join(
                str(error) for error in queue_preflight.get("errors", [])
            ),
            "latest_blocking_event": None,
            "accepted_queue_preflight": queue_preflight,
        }
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(
                "BLOCKED: accepted bridge queue is not fully visible in "
                "canonical history",
                file=sys.stderr,
            )
            for error in queue_preflight.get("errors", []):
                print(str(error), file=sys.stderr)
        return 3 if valid_but_incomplete else 2
    if not events_path.exists():
        result = {
            "ok": False,
            "decision": "missing_events_file",
            "error": f"bridge events file not found: {events_path}",
        }
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(result["error"], file=sys.stderr)
        return 2

    try:
        events = _read_events(events_path)
    except ValueError as exc:
        result = {
            "ok": False,
            "decision": "invalid_events_file",
            "error": str(exc),
        }
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(result["error"], file=sys.stderr)
        return 2
    result = check_bridge_clear_to_merge(
        events=events,
        task_id=args.task_id,
        merging_agent=args.from_agent,
        head=args.head,
        author_agent=args.author_agent,
        pr_number=args.pr_number,
    )
    result["accepted_queue_preflight"] = queue_preflight
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        if result["clear_to_merge"]:
            print("safe to merge: no peer block")
        else:
            if result.get("decision") == "invalid_identity_registry":
                print("BLOCKED: bridge identity registry is invalid", file=sys.stderr)
            else:
                print(
                    "BLOCKED: peer-decision changes_requested is the most recent peer signal",
                    file=sys.stderr,
                )
            if result.get("error"):
                print(result["error"], file=sys.stderr)
            last = result.get("latest_blocking_event") or {}
            print(
                f"  blocked by {last.get('agent')} at {last.get('ts_utc')} "
                f"status={last.get('status')}",
                file=sys.stderr,
            )
    return 0 if result["clear_to_merge"] else 3


def _vote_time(event: Mapping[str, Any]) -> datetime | None:
    raw = event.get("ts_utc")
    if not isinstance(raw, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,7})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", raw
    ):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _vote_heads(event: Mapping[str, Any]) -> set[str]:
    payload = event.get("payload")
    if isinstance(payload, Mapping):
        claims = {
            payload[key].strip().lower() if isinstance(payload[key], str) else ""
            for key in ("exact_head", "head") if key in payload
        }
        if claims:
            return claims
    # A prose-only exact SHA still scopes the veto. Ambiguous prose alone cannot prove a historical match.
    return set(re.findall(r"\b[0-9a-f]{40}\b", str(event.get("message", "")).lower()))


def _can_retract(block: Mapping[str, Any], positive: Mapping[str, Any], now: datetime,
                 current_head: str = "") -> bool:
    """An appended signal can only lift its own strictly older, compatible veto."""
    before, after = _vote_time(block), _vote_time(positive)
    if before is None or after is None or not before < after <= now:
        return False
    heads = _vote_heads(block)
    # Rule 12 permits a reviewer to approve a repair without approving
    # the defective version. Only a verified current RCO pass can do this.
    if (re.fullmatch("[0-9a-f]{40}", current_head)
            and _vote_heads(positive) == {current_head}
            and str(positive.get("status", "")).lower() == "rco_pass"):
        payload = block.get("payload")
        if isinstance(payload, Mapping) and ("exact_head" in payload or "head" in payload):
            if len(heads) != 1 or not re.fullmatch("[0-9a-f]{40}", next(iter(heads))):
                return False
        return block.get("agent") == positive.get("agent")
    if heads and (len(heads) != 1 or not re.fullmatch("[0-9a-f]{40}", next(iter(heads)))
                  or _vote_heads(positive) != heads):
        return False
    return block.get("agent") == positive.get("agent")


def _matches_review_base(event: Mapping[str, Any], base: str) -> bool:
    if not base:
        return True
    payload = event.get("payload")
    if not isinstance(payload, Mapping):
        return False
    bases = [payload[key] for key in ("base", "base_sha") if key in payload]
    return bool(bases) and all(value == base for value in bases)


def check_bridge_clear_to_merge(
    *,
    events: Sequence[Mapping[str, Any]],
    task_id: str,
    merging_agent: str,
    author_agent: str = "",
    pr_number: int | None = None,
    identity_registry: Mapping[str, str] | None = None,
    recognized_rco_agents: Sequence[str] | None = None,
    head: str = "",
    reviewed_base: str = "",
) -> dict[str, Any]:
    """Return the latest peer decision for task_id and whether it permits merge.

    We scan events for the task_id and optional PR number, then record the most
    recent authoritative signal. ``author_agent`` is asymmetric: author
    approval signals are ignored as self-review, author clear/retraction
    signals can clear that author's own prior block, and author-originated
    blocking or changes-requested signals still count. Every standing veto requires a later
    verified signal from its issuer in both append and timestamp order.
    """
    author_agent = (author_agent or "").strip()
    additional_rco_agents: Sequence[str] = ()
    if isinstance(recognized_rco_agents, str):
        additional_rco_agents = (recognized_rco_agents,)
    elif recognized_rco_agents is not None:
        additional_rco_agents = recognized_rco_agents
    # An explicit promotion-specific set may extend the standing RCO set, but
    # must never disable a veto identity that this peer gate already trusted.
    recognized_rco_agent_set = frozenset(
        (*_RECOGNIZED_RCOS, *additional_rco_agents)
    )
    try:
        registry = (
            load_bridge_identity_registry()
            if identity_registry is None
            else dict(identity_registry)
        )
    except ValueError as exc:
        return {
            "ok": False,
            "clear_to_merge": False,
            "task_id": task_id,
            "pr_number": pr_number,
            "merging_agent": merging_agent,
            "author_agent": author_agent,
            "latest_blocking_event": None,
            "latest_approval_event": None,
            "ignored_identity_mismatch_events": [],
            "unverified_rco_block_events": [],
            "ignored_author_events": [],
            "decision": "invalid_identity_registry",
            "error": str(exc),
        }
    now = datetime.now(timezone.utc)
    outstanding: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}

    def record_block(agent, index, event):
        outstanding.setdefault(agent, []).append((index, event))
        peer_signals[agent] = (index, "block", event)

    def retract(agent, event):
        remaining = [(idx, veto) for idx, veto in outstanding.get(agent, ())
                     if not _can_retract(veto, event, now,
                                         head if agent in recognized_rco_agent_set else "")]
        outstanding[agent] = remaining
        if remaining:
            idx, veto = remaining[-1]
            peer_signals[agent] = (idx, "block", veto)
            return False
        return True

    peer_signals: dict[str, tuple[int, str, Mapping[str, Any]]] = {}
    enrollment_context = load_rco_enrollment_context()
    ignored_identity_mismatch_events: list[dict[str, Any]] = []
    unverified_rco_block_events: list[dict[str, Any]] = []
    ignored_author_events: list[dict[str, Any]] = []

    for index, event in enumerate(events):
        if not _event_matches_scope(
            event,
            task_id=task_id,
            pr_number=pr_number,
            author_agent=author_agent,
        ):
            continue
        agent = str(event.get("agent", ""))
        # The merge executor cannot supply its own ordinary peer signal, but
        # a configured RCO's veto remains authoritative even when that RCO is
        # also the executor.  Dropping the event here would let another RCO's
        # later pass hide an absolute veto from the configured set.
        if agent == merging_agent and agent not in recognized_rco_agent_set:
            continue
        author_event = bool(author_agent and agent == author_agent)
        binding_status = bridge_identity_binding_status(
            event,
            registry=registry,
        )
        if binding_status in {"missing_uuid", "mismatch_uuid"}:
            status = str(event.get("status", "")).lower()
            event_type = str(event.get("type", "")).lower()
            # Fail-closed veto asymmetry: identity binding exists to stop
            # FORGED approvals/clears, so those stay ignored when the uuid
            # does not verify. But silently dropping an unverified VETO from
            # a recognized-RCO NAME inverts the contract ("veto outranks a
            # pass"): registry drift on one RCO would disable its absolute
            # veto while the other RCO's verified pass still enables merges.
            # A block-shaped event from a recognized RCO name therefore
            # latches as a blocker even when unverified - the worst case of
            # honoring a forged veto is a spurious hold (safe), while the
            # worst case of dropping a real one is a merge past a live veto
            # (unsafe). Only a later VERIFIED signal from the same identity
            # can clear it (latest-signal-wins below never admits unverified
            # clears).
            block_shaped = (
                event_type in _TAXONOMY_BLOCK_BY_TYPE
                and (
                    event_type not in _TAXONOMY_RCO_GATED_TYPES
                    or agent in _RECOGNIZED_RCOS
                    or (
                        agent in recognized_rco_agent_set
                        and not _is_informational_finding_status(status)
                    )
                )
            ) or _is_blocking_status(status, event_type=event_type) or (
                event_type in RCO_RETRACTION_EVENT_TYPES
                and _is_rco_decision_block_status(status)
            )
            if agent in recognized_rco_agent_set and block_shaped:
                summary = _summarize_event(event)
                if summary is not None:
                    summary["identity_binding_status"] = binding_status
                    summary["unverified_veto_fail_closed"] = True
                    unverified_rco_block_events.append(summary)
                record_block(agent, index, event)
                continue
            summary = _summarize_event(event)
            if summary is not None:
                summary["identity_binding_status"] = binding_status
                ignored_identity_mismatch_events.append(summary)
            continue
        status = str(event.get("status", "")).lower()
        event_type = str(event.get("type", "")).lower()
        # Only authoritative review/finding event types can veto. Plain
        # bridge conversation often includes diagnostic status strings with
        # "block"/"clear" words and must not become a phantom merge stop.
        # Approvals stay type-restricted.
        #
        # Cause-B ordering invariant: classify authoritative veto TYPES before
        # interpreting any free-text clear/retraction vocabulary. Otherwise a
        # mistokened recognized-RCO finding such as
        # ``status=changes_requested_retracted`` clears itself before the
        # type-based latch below can see it. A recognized RCO retracts via a
        # later verified ``decision``/``rco_review`` signal, never by changing
        # the status text on the veto-typed finding itself.
        if event_type in _TAXONOMY_BLOCK_BY_TYPE and (
            event_type not in _TAXONOMY_RCO_GATED_TYPES
            or agent in _RECOGNIZED_RCOS
            or (
                agent in recognized_rco_agent_set
                and not _is_informational_finding_status(status)
            )
        ):
            record_block(agent, index, event)
            continue
        # Enrollment gates positive authority only. Never drop a veto because
        # the new role has not yet been provisioned, or let an unenrolled pass
        # or clear erase the same identity's existing block.
        if (
            agent == "claude-rco-3"
            and (_is_clear_status(status) or _is_approval_status(status))
            and not rco_event_enrollment_matches(event, context=enrollment_context)
        ):
            continue
        if _is_clear_status(status):
            if not _matches_review_base(event, reviewed_base):
                continue
            # ``recognized_rco_agent_set`` is the union of the canonical
            # ``_RECOGNIZED_RCOS`` and any caller-provided extensions (built
            # above); an empty or partial extension can never remove a
            # canonical RCO from this retraction restriction.
            clear_event_types = (
                RCO_RETRACTION_EVENT_TYPES
                if agent in recognized_rco_agent_set
                else CLEAR_EVENT_TYPES
            )
            if event_type in clear_event_types and retract(agent, event):
                if author_event:
                    peer_signals[agent] = (index, "clear", event)
                    continue
                existing = peer_signals.get(agent)
                if existing is None or existing[1] != "approval":
                    peer_signals[agent] = (index, "clear", event)
            continue
        if _is_blocking_status(status, event_type=event_type):
            record_block(agent, index, event)
            continue
        # Cause-B C1/C2: a recognized RCO's decision/review that is not an exact
        # approval or clear is that RCO's block. It must neither read as an
        # approval that replaces its own veto nor be ignored after its pass.
        if (
            agent in recognized_rco_agent_set
            and event_type in RCO_RETRACTION_EVENT_TYPES
            and _is_rco_decision_block_status(status)
        ):
            record_block(agent, index, event)
            continue
        # A recognized RCO's standing veto can be retracted only by a later
        # verified decision/review event. Operational ``done``/``test`` events
        # may still carry block-shaped statuses (handled above), but must never
        # overwrite an RCO block with clear/approval vocabulary.
        if (
            agent in recognized_rco_agent_set
            and event_type not in RCO_RETRACTION_EVENT_TYPES
        ):
            continue
        if event_type == "done" and status not in DONE_APPROVAL_STATUSES:
            continue
        if event_type not in {"decision", "rco_review", "finding", "done"}:
            continue
        if _is_clear_status(status):
            if author_event:
                summary = _summarize_event(event)
                if summary is not None:
                    ignored_author_events.append(summary)
                continue
            peer_signals.pop(agent, None)
            continue
        if _is_approval_status(status):
            if not _matches_review_base(event, reviewed_base):
                continue
            if author_event:
                summary = _summarize_event(event)
                if summary is not None:
                    ignored_author_events.append(summary)
                continue
            if retract(agent, event):
                peer_signals[agent] = (index, "approval", event)

    blocking_events = [
        (index, event)
        for index, kind, event in peer_signals.values()
        if kind == "block"
    ]
    approval_events = [
        (index, event)
        for index, kind, event in peer_signals.values()
        if kind == "approval"
    ]
    latest_block = max(blocking_events, default=None, key=lambda item: item[0])
    latest_approval = max(approval_events, default=None, key=lambda item: item[0])
    clear = latest_block is None
    return {
        "ok": True,
        "clear_to_merge": clear,
        "task_id": task_id,
        "pr_number": pr_number,
        "merging_agent": merging_agent,
        "author_agent": author_agent,
        "latest_blocking_event": _summarize_event(
            latest_block[1] if latest_block is not None else None
        ),
        "latest_approval_event": _summarize_event(
            latest_approval[1] if latest_approval is not None else None
        ),
        "ignored_identity_mismatch_events": ignored_identity_mismatch_events,
        "unverified_rco_block_events": unverified_rco_block_events,
        "ignored_author_events": ignored_author_events,
        "decision": "clear" if clear else "blocked",
    }


def _event_matches_scope(
    event: Mapping[str, Any],
    *,
    task_id: str,
    pr_number: int | None,
    author_agent: str = "",
) -> bool:
    event_task_id = str(event.get("task_id", ""))
    task_id_scope = frozenset(
        (task_id, *_author_task_id_aliases(task_id, author_agent))
    )
    if event_task_id in task_id_scope:
        return True
    if pr_number is None:
        return False
    return _event_mentions_pr(event, pr_number)


def _author_task_id_aliases(task_id: str, author_agent: str) -> tuple[str, ...]:
    """Return only the deterministic slash/hyphen alias in the author namespace.

    Bridge producers have historically used both ``agent/rest`` and
    ``agent-rest`` for the first namespace separator.  The author prefix keeps
    this compatibility bounded: an unrelated same-head task never enters the
    peer-veto scope.
    """

    aliases: list[str] = []
    slash_prefix = f"{author_agent}/"
    hyphen_prefix = f"{author_agent}-"
    if author_agent and task_id.startswith(slash_prefix):
        rest = task_id[len(slash_prefix):]
        if rest:
            aliases.append(f"{author_agent}-{rest}")
    elif author_agent and task_id.startswith(hyphen_prefix):
        rest = task_id[len(hyphen_prefix):]
        if rest:
            aliases.append(f"{author_agent}/{rest}")
    return tuple(aliases)


def _event_mentions_pr(event: Mapping[str, Any], pr_number: int) -> bool:
    payload = event.get("payload")
    if isinstance(payload, Mapping):
        for key in ("pr", "pr_number", "pull_request", "pull_request_number"):
            value = payload.get(key)
            if value == pr_number:
                return True
            if isinstance(value, str) and value.strip() == str(pr_number):
                return True

    pattern = re.compile(rf"(?i)(?:\bpr\s*#?\s*|#){pr_number}\b")
    return pattern.search(str(event.get("task_id", ""))) is not None


def _status_tokens(status: str) -> set[str]:
    return {
        token
        for token in re.split(r"[^a-z0-9]+", status.lower())
        if token
    }


def _is_no_changes_requested_status(status: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", status.lower()).strip("_")
    return normalized in NO_CHANGES_REQUESTED_CLEAR_STATUSES


def _is_no_block_status(status: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", status.lower()).strip("_")
    return normalized in NO_BLOCK_CLEAR_STATUSES


def _has_non_blocking_block_phrase(status: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", status.lower()).strip("_")
    if (
        normalized.startswith(("block_", "blocked_", "rco_block"))
        or "block_requested" in normalized
        or "changes_requested" in normalized
    ):
        return False
    bounded = f"_{normalized}_"
    return any(f"_{phrase}_" in bounded for phrase in NON_BLOCKING_BLOCK_PHRASES)


def _is_clear_status(status: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", status.lower()).strip("_")
    if normalized in NO_CHANGES_REQUESTED_CLEAR_STATUSES:
        return True
    if normalized in NO_BLOCK_CLEAR_STATUSES:
        return True
    for prefix in CHANGES_REQUESTED_EXACT_BLOCK_PREFIXES:
        if not normalized.startswith(prefix + "_"):
            continue
        suffix = normalized[len(prefix) + 1 :]
        return suffix in CHANGES_REQUESTED_NON_BLOCKING_SUFFIXES
    return False


def _is_blocking_status(status: str, *, event_type: str = "") -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", status.lower()).strip("_")
    normalized_event_type = re.sub(r"[^a-z0-9]+", "_", event_type.lower()).strip("_")
    if normalized_event_type and normalized_event_type not in BLOCKING_EVENT_TYPES:
        return False
    if normalized in BLOCKING_STATUSES:
        return True
    for prefix in CHANGES_REQUESTED_EXACT_BLOCK_PREFIXES:
        if normalized == prefix:
            return True
        if not normalized.startswith(prefix + "_"):
            continue
        suffix = normalized[len(prefix) + 1 :]
        if not suffix:
            return True
        if suffix in CHANGES_REQUESTED_NON_BLOCKING_SUFFIXES:
            return False
        return True
    if _is_clear_status(status):
        return False
    if _has_non_blocking_context_status(status):
        return False
    if _has_non_blocking_block_phrase(status):
        return False
    tokens = _status_tokens(status)
    if {"changes", "requested"}.issubset(tokens):
        return True
    if not tokens.intersection(BLOCKING_WORD_TOKENS):
        return False
    if "rco" in tokens:
        return True
    if tokens.intersection(BLOCKING_RESOLUTION_TOKENS):
        if tokens.intersection(BLOCKING_RESOLUTION_NEGATION_TOKENS):
            return True
        return False
    if "preflight" in tokens and tokens.intersection(BLOCKING_CLEAR_TOKENS):
        return False
    if tokens.intersection(BLOCKING_CLEAR_TOKENS) and tokens.intersection(
        BLOCKING_CLEAR_COORDINATION_TOKENS
    ):
        return False
    if (
        {"classifier", "artifact"}.issubset(tokens)
        and "veto" in tokens
        and tokens.intersection({"no", "false"})
    ):
        return False
    return True


def _is_informational_finding_status(status: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", status.lower()).strip("_")
    return normalized in INFORMATIONAL_FINDING_STATUSES


def _has_non_blocking_context_status(status: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", status.lower()).strip("_")
    if normalized.startswith(NON_BLOCKING_CONTEXT_STATUS_PREFIXES):
        return True
    bounded = f"_{normalized}_"
    return any(segment in bounded for segment in NON_BLOCKING_CONTEXT_STATUS_SEGMENTS)


def _is_approval_status(status: str) -> bool:
    if status in APPROVAL_STATUSES:
        return True
    tokens = _status_tokens(status)
    if tokens & APPROVAL_DISQUALIFYING_TOKENS:
        return False
    return (
        {"rco", "pass"}.issubset(tokens)
        or "approved" in tokens
        or "acknowledged" in tokens
    )


def _is_rco_decision_block_status(status: str) -> bool:
    """Exact allowlist for a recognized RCO's decision/rco_review status.

    Only an exact approval status and an exact clear/retraction status keep
    their meaning, and the exact record statuses that tooling posts after a
    merge stay no-ops. Every other status (a negated or withheld pass, a hold,
    a veto, free text, an empty status) is that RCO's block.

    This only classifies; each caller keeps its own reset rule. In this peer
    gate a later verified exact clear or exact approval from the same RCO
    lifts the block, and a clear records no approval.
    ``verify_bridge_consensus`` also drops the block on that clear. The
    exact-head RCO slot (``check_rco_pass_present``) is stricter: a clear
    never re-issues approval there, so after the block the same RCO needs a
    fresh exact-head ``rco_pass``.
    """
    normalized = re.sub(r"[^a-z0-9]+", "_", status.lower()).strip("_")
    if normalized in APPROVAL_STATUSES:
        return False
    if normalized in RCO_NEUTRAL_RECORD_STATUSES:
        return False
    return not _is_clear_status(normalized)


def _summarize_event(event: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if event is None:
        return None
    return {
        "ts_utc": str(event.get("ts_utc", "")),
        "agent": str(event.get("agent", "")),
        "agent_uuid": str(event.get("agent_uuid", "")),
        "type": str(event.get("type", "")),
        "status": str(event.get("status", "")),
    }


# One cold cut. The launcher must independently pin the complete original
# byte sequence, including the part retained in events.jsonl. Never infer
# trust from an archive directory or a generation document by itself.
_HISTORY_TOKEN = re.compile(r"wd-history-v1-([1-9][0-9]*)-([1-9][0-9]*)-([0-9a-f]{64})")


def _generation(marker: Path) -> str:
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(info.st_mode) or _stat_is_reparse(info) or info.st_nlink != 1:
        raise ValueError("invalid bridge history marker")
    try:
        return _read_generation(marker)
    except _GenerationError as exc:
        raise ValueError("unreadable bridge history marker") from exc


def _history_part(path: Path, expected_size: int | None = None) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _stat_is_reparse(info) or info.st_nlink != 1:
        raise ValueError("invalid bridge history part")
    if expected_size is not None and info.st_size != expected_size:
        raise ValueError("wrong bridge archive size")
    identity = _canonical_history_identity(path)
    # Only the sealed archive may deny writers. For the live file take a
    # finite snapshot and check the original bytes again if it grew.
    archive = expected_size is not None
    if archive:
        descriptor = _open_bound_canonical_leaf(path, identity)
    else:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        start = os.fstat(descriptor)
        if not start.st_ino or not os.path.samestat(info, start) or start.st_nlink != 1:
            raise ValueError("bridge history moved before read")
        data = stream.read(start.st_size)
        end = os.fstat(descriptor)
        if not archive and end.st_size > start.st_size:
            stream.seek(0)
            if stream.read(start.st_size) != data:
                raise ValueError("bridge history rewritten during append")
        final = path.lstat()
        if (
            not os.path.samestat(start, final)
            or _stat_is_reparse(final)
            or len(data) != start.st_size
            or end.st_size < start.st_size
            or final.st_size < end.st_size
            or (end.st_size == start.st_size and start.st_mtime_ns != end.st_mtime_ns)
            or (archive and (final.st_size != expected_size or info.st_mtime_ns != final.st_mtime_ns))
            or final.st_nlink != 1
            or _canonical_history_identity(path) != identity
        ):
            raise ValueError("bridge history changed during read")
    if not data.endswith(b"\n"):
        raise ValueError("incomplete bridge history row")
    return data


def _reject_orphaned_history(events_path: Path) -> None:
    """An archive can disprove a plain log, never authenticate a split."""
    archive = events_path.parent / "archive"
    try:
        info = archive.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or _stat_is_reparse(info):
        raise ValueError("invalid bridge archive directory")
    with os.scandir(archive) as entries:
        if any(re.fullmatch(r"[0-9a-f]{64}\.jsonl", e.name.lower()) for e in entries):
            raise ValueError("unbound bridge history archive")


def _chain_lines(events_path: Path, pin: str, encoding: str):
    """Private iterator. Consume to EOF before returning any result or decision.

    The active file is mandatory. POSIX identities support offline fixtures,
    while the Windows launcher only emits Windows identities.
    """
    from tools import bridge_chain_source as source

    match = re.fullmatch(
        r"(wd-history-chain-v1-[1-9][0-9]{0,8}-[0-9a-f]{64})\|"
        r"(windows-v1:[0-9a-f]{8}:[0-9a-f]{16}|posix-v1:[0-9a-f]+:[0-9a-f]+)\|"
        r"([1-9][0-9]{0,8})\|([0-9a-f]{64})", pin)
    if not match or events_path.name != "events.jsonl":
        raise ValueError("invalid bridge chain pin")
    generation, identity, size, digest = match.groups()
    sealed, head = source.parse_chain_generation_token(generation)
    offset = int(size)
    if not sealed <= offset <= 640 * 1024**2:
        raise ValueError("invalid bridge chain bounds")
    # Never infer the next active identity from mutable files. This V1
    # manifest lacks the successor identity, so rotation requires re-binding.
    with source._opened_verified_chain(
        events_path.absolute(), pinned_chain_digest=head, expected_active_file_identity=identity,
        expected_manifest_sha256=None, legacy_generation_token=None, end_offset=None,
        expected_prefix_sha256=None, source_budget=None, allow_rotation_extension=False,
    ) as (meta, stream):
        if (meta["sealed_bytes"] != sealed or meta["head_chain_digest"] != head
                or meta["end_offset"] < offset):
            raise ValueError("bridge chain differs from launch binding")
        observed = hashlib.sha256()
        verified = False
        while stream.tell() < meta["end_offset"]:
            raw = stream.readline()
            if not raw.endswith(b"\n"):
                raise ValueError("incomplete bridge chain row")
            observed.update(raw)
            if not verified and stream.tell() >= offset:
                if stream.tell() != offset or observed.hexdigest() != digest:
                    raise ValueError("bridge chain prefix differs")
                verified = True
            yield raw.decode(encoding)
            encoding = "utf-8"
        if not verified or observed.hexdigest() != meta["prefix_sha256"]:
            raise ValueError("bridge chain changed during scan")


def _reject_unbound_chain(events_path: Path) -> None:
    """Plain and split histories cannot establish a rolling chain or pending seal."""
    for name in ("events.chain.json", "events.seal-intent.json"):
        try:
            events_path.with_name(name).lstat()
        except FileNotFoundError:
            continue
        raise ValueError("unbound bridge chain artifact")


def _history_text(
    events_path: Path, *, strip_bom: bool = True, missing_legacy_ok: bool = False,
) -> str:
    """Verify history once, leaving each caller's strict JSON policy intact."""
    return _history_snapshot(
        events_path, strip_bom=strip_bom, missing_legacy_ok=missing_legacy_ok,
    ) or ""


def _history_snapshot(
    events_path: Path, *, strip_bom: bool = True, missing_legacy_ok: bool = False,
) -> str | None:
    """Only an allowed, absent legacy log yields None after all layout checks."""
    encoding = "utf-8-sig" if strip_bom else "utf-8"
    marker = events_path.with_name("events.generation.json")
    generation = _generation(marker)
    pin = os.environ.get("WD_BRIDGE_EXPECTED_HISTORY")
    if pin and pin.startswith("wd-history-chain-"):
        return "".join(_chain_lines(events_path, pin, encoding))
    _reject_unbound_chain(events_path)
    legacy = pin is None and not generation.startswith("wd-history-")
    if legacy:
        _reject_orphaned_history(events_path)
        try:
            text = events_path.read_text(encoding=encoding)
        except FileNotFoundError:
            if not missing_legacy_ok or generation:
                raise
            text = None
    else:
        match = _HISTORY_TOKEN.fullmatch(generation)
        if not match or pin != generation or events_path.name != "events.jsonl":
            raise ValueError("missing or inconsistent bridge history pin")
        cut, size = int(match[1]), int(match[2])
        digest = match[3]
        if cut >= size:
            raise ValueError("bridge history requires a retained suffix")
        active = events_path.absolute()
        prefix = _history_part(active.parent / "archive" / f"{digest}.jsonl", cut)
        tail = _history_part(active)
        retained = size - cut
        if retained > len(tail) or tail[retained - 1] != 10:
            raise ValueError("incomplete retained bridge history")
        observed = hashlib.sha256(prefix)
        observed.update(memoryview(tail)[:retained])
        if observed.hexdigest() != digest:
            raise ValueError("bridge history digest mismatch")
        text = prefix.decode(encoding) + tail.decode("utf-8")
    if legacy:
        _reject_orphaned_history(events_path)
    if _generation(marker) != generation:
        raise ValueError("bridge generation changed during read")
    _reject_unbound_chain(events_path)
    return text


def _read_events(events_path: Path) -> list[dict[str, Any]]:
    try:
        pin = os.environ.get("WD_BRIDGE_EXPECTED_HISTORY")
        if pin and pin.startswith("wd-history-chain-"):
            # Do not expose parsed rows until the generator has completed
            # the post-read source fence and verified the consumed bytes.
            rows = _chain_lines(events_path, pin, "utf-8-sig")
            return _parse_review_rows(rows)
        return _parse_review_rows(_history_text(events_path).split("\n"))
    except OSError as exc:
        raise ValueError("unreadable bridge history") from exc


def _review_records(lines):
    """Match universal newlines without splitting Unicode inside JSON strings."""
    for line in lines:
        # The historical pair documented in bridge_next_action has a bare
        # CR between objects. A CR inside a valid JSON string is escaped.
        # Strip just one terminator. Earlier CRs may be blank records
        # that still count towards line-numbered idle waivers.
        line = line.removesuffix("\n").removesuffix("\r")
        if "\r" in line:
            yield from line.split("\r")
        else:
            yield line


def _parse_review_rows(lines):
    events: list[dict[str, Any]] = []
    for line_number, line in enumerate(_review_records(lines), start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"invalid JSON in bridge events at line {line_number}: {exc.msg}"
            ) from exc
        if event is None:
            continue
        if not isinstance(event, dict):
            raise ValueError(
                f"invalid bridge event at line {line_number}: event must be a JSON object"
            )
        events.append(event)
    return events


if __name__ == "__main__":
    raise SystemExit(main())
