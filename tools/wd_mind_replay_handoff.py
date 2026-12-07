"""Offline handoff of admissible Mind references.

The copy names a recipient and at most three source ids. It does not carry
row text, a question, an answer, a query file, or a parent's allowed-author
list. Fable's ``index_prefix`` and ``check_citations`` and Tools' ``top_k`` /
``max_bytes`` budgets are used with their public signatures. The transport
ceilings are three references and 8192 serialized bytes; a caller's budget
can only be tighter. Duplicate ids are refused.

``ABSTAIN``, ``NO_ANSWER``, ``unknown``, ``unmeasured`` and ``refusal``
stay distinct. ``no_evidence`` is an evaluated scope, admissibility, or
budget mismatch, and also malformed caller input. One denied or stale
citation drops the whole copy. One unknown citation returns ``unknown``.
An upstream empty route whose budget or scope is missing is
``missing_route``, not that upstream outcome. ``checker_failed`` means a
bound checker raised or broke its result shape, and the result never
includes the error text. A missing module is ``missing_route``.

This module does not read a path, start a Mind owner, or call a provider.
Production use stays held.
"""

from __future__ import annotations

import json
import re

SCHEMA = "wd.mind-replay-handoff.v1"
REPLAY_SCHEMA = "wd.mind-paired-replay.v1"
BUDGET_UNIT = "utf8_evidence_context_bytes"
REFERENCE_CAP = 3
SERIALIZED_CAP = 8192
_LANE = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|\+00:00)\Z")
_EMPTY_ROUTES = {
    "ABSTAIN": "abstain",
    "abstain": "abstain",
    "NO_ANSWER": "no_answer",
    "no_answer": "no_answer",
    "UNMEASURED": "unmeasured",
    "unmeasured": "unmeasured",
    "REFUSED": "refusal",
    "refused": "refusal",
    "refusal": "refusal",
    "unknown": "unknown",
}
_CANDIDATE_ROUTES = frozenset(("CANDIDATES", "candidates"))


def _lane(value):
    if type(value) is str and _LANE.fullmatch(value) is not None:
        return value
    return None


def _budget_int(value):
    return value if type(value) is int else None


def _result(recipient, outcome, sources, top_k, max_bytes, copy_bytes):
    return {
        "schema": SCHEMA,
        "authority": "none",
        "recipient": _lane(recipient),
        "outcome": outcome,
        "source_event_sha256": list(sources),
        "budget": {
            "unit": BUDGET_UNIT,
            "top_k": _budget_int(top_k),
            "max_bytes": _budget_int(max_bytes),
            "copy_bytes": copy_bytes,
        },
    }


def _empty(recipient, outcome, top_k, max_bytes):
    return _result(recipient, outcome, [], top_k, max_bytes, 0)


def _authors(scope):
    authors = scope.get("allowed_authors")
    if type(authors) not in (list, tuple, set, frozenset):
        return None
    if not all(type(author) is str and author for author in authors):
        return None
    return list(authors)


def _ceiling(max_bytes):
    if type(max_bytes) is not int:
        return None
    return min(max_bytes, SERIALIZED_CAP)


def _within_budget(recipient, sources, top_k, max_bytes):
    """Return the candidate result when both the id array and the document fit."""
    array = json.dumps(list(sources), ensure_ascii=True, separators=(",", ":")).encode("ascii")
    ceiling = _ceiling(max_bytes)
    if ceiling is None or len(array) > ceiling:
        return None
    result = _result(recipient, "candidates", sources, top_k, max_bytes, len(array))
    document = json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(document) > ceiling or len(document) > SERIALIZED_CAP:
        return None
    return result


def handoff(citations, index, *, recipient, scope, as_of, top_k, max_bytes, check_citations,
            route=None):
    """Copy admissible source ids, or return one explicit empty outcome.

    ``route`` accepts the ranker spellings ``CANDIDATES``, ``ABSTAIN``,
    ``NO_ANSWER``, ``UNMEASURED`` and ``REFUSED``. ``CANDIDATES`` uses
    ``check_citations``. The other spellings keep that meaning and carry no
    ids. Omitting ``route`` still evaluates the citations.
    """
    if top_k is None or max_bytes is None or scope is None:
        return _empty(recipient, "missing_route", top_k, max_bytes)
    if (type(top_k) is not int or top_k < 1 or type(max_bytes) is not int or max_bytes < 1
            or _lane(recipient) is None or type(scope) is not dict
            or scope.get("recipient_id") != recipient or _authors(scope) is None):
        return _empty(recipient, "no_evidence", top_k, max_bytes)
    if route is not None and route not in _CANDIDATE_ROUTES:
        mapped = _EMPTY_ROUTES.get(route) if type(route) is str else None
        if mapped is None or citations is None or type(citations) not in (list, tuple) or len(citations) != 0:
            return _empty(recipient, "no_evidence", top_k, max_bytes)
        return _empty(recipient, mapped, top_k, max_bytes)
    if (check_citations is None or not callable(check_citations) or index is None
            or citations is None or as_of is None):
        return _empty(recipient, "missing_route", top_k, max_bytes)
    if (type(index) is not dict or type(as_of) is not str or _UTC.fullmatch(as_of) is None
            or type(citations) not in (list, tuple)):
        return _empty(recipient, "no_evidence", top_k, max_bytes)
    if (not citations or type(citations) not in (list, tuple)
            or any(type(cited) is not str or _HASH.fullmatch(cited) is None for cited in citations)
            or len(citations) > min(top_k, REFERENCE_CAP)
            or len(set(citations)) != len(citations)):
        return _empty(recipient, "no_evidence", top_k, max_bytes)
    try:
        verdicts = check_citations(list(citations), index, as_of=as_of,
                                   allowed_authors=_authors(scope))
    except Exception:
        return _empty(recipient, "checker_failed", top_k, max_bytes)
    if type(verdicts) is not list or len(verdicts) != len(citations):
        return _empty(recipient, "checker_failed", top_k, max_bytes)
    kept = []
    saw_unknown = False
    for cited, verdict in zip(citations, verdicts):
        if type(verdict) is not dict or verdict.get("source_event_sha256") != cited:
            return _empty(recipient, "checker_failed", top_k, max_bytes)
        status = verdict.get("verdict")
        if status == "admissible":
            kept.append(cited)
        elif status == "unknown":
            saw_unknown = True
        elif status in ("denied", "stale"):
            return _empty(recipient, "no_evidence", top_k, max_bytes)
        else:
            return _empty(recipient, "checker_failed", top_k, max_bytes)
    if saw_unknown or len(kept) != len(citations):
        return _empty(recipient, "unknown", top_k, max_bytes)
    result = _within_budget(recipient, kept, top_k, max_bytes)
    if result is None:
        return _empty(recipient, "no_evidence", top_k, max_bytes)
    return result


def bind_fleet():
    """Return Fable's two callables when both public modules import and the replay schema matches.

    Import failure is the missing route. This does not call ``score`` or read a manifest.
    """
    try:
        from tools.wd_mind_answer_provenance import check_citations, index_prefix
        from tools.wd_mind_paired_replay import SCHEMA as replay_schema
    except ImportError:
        return None
    if replay_schema != REPLAY_SCHEMA:
        return None
    return index_prefix, check_citations


def integrate(prefix, citations, *, recipient, scope, as_of, top_k, max_bytes,
              index_prefix=None, check_citations=None, route=None):
    """Lead's one offline entry. Prefix bytes stay in the index call and never enter the result.

    Pass the two callables in tests. Omit them to bind the fleet modules. A missing
    module stays ``missing_route``. A bound ``index_prefix`` that raises is
    ``checker_failed`` and its message is discarded.
    """
    if route is not None and route not in _CANDIDATE_ROUTES:
        return handoff(citations, index=None, recipient=recipient, scope=scope, as_of=as_of,
                       top_k=top_k, max_bytes=max_bytes, check_citations=None, route=route)
    if index_prefix is None or check_citations is None:
        bound = bind_fleet()
        if bound is None:
            return _empty(recipient, "missing_route", top_k, max_bytes)
        index_prefix, check_citations = bound
    if not callable(index_prefix):
        return _empty(recipient, "missing_route", top_k, max_bytes)
    if type(prefix) is not bytes:
        return _empty(recipient, "no_evidence", top_k, max_bytes)
    try:
        index = index_prefix(prefix)
    except Exception:
        return _empty(recipient, "checker_failed", top_k, max_bytes)
    return handoff(citations, index, recipient=recipient, scope=scope, as_of=as_of,
                   top_k=top_k, max_bytes=max_bytes, check_citations=check_citations)
