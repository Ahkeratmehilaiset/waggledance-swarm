"""Offline handoff: admissible source ids, or an explicit empty outcome."""

import json

from tools.wd_mind_replay_handoff import handoff, integrate

DIGEST = "ab" * 32
OTHER = "cd" * 32
AS_OF = "2026-12-07T22:00:00Z"
TOKEN = "ZZROWTOKENZZ"
RECIPIENT = "grok-build-1"
SCOPE = {"recipient_id": RECIPIENT, "allowed_authors": ["lane-child"]}


def _admissible(citations, _index, *, as_of, allowed_authors):
    assert as_of == AS_OF
    assert allowed_authors == ["lane-child"]
    assert TOKEN not in allowed_authors
    return [{"source_event_sha256": cited, "verdict": "admissible",
             "reason": "no_explicit_supersession", "superseded_by": []}
            for cited in citations]


def _call(**overrides):
    seen = {}

    def check(citations, index, *, as_of, allowed_authors):
        seen["authors"] = list(allowed_authors)
        seen["index_token"] = TOKEN in json.dumps(index)
        return _admissible(citations, index, as_of=as_of, allowed_authors=allowed_authors)

    index = {"source": {"row": TOKEN}}
    args = dict(citations=[DIGEST], index=index, recipient=RECIPIENT, scope=dict(SCOPE),
                as_of=AS_OF, top_k=3, max_bytes=8192, check_citations=check)
    args.update(overrides)
    result = handoff(**args)
    return result, seen


def _dump(result):
    return json.dumps(result, ensure_ascii=True, sort_keys=True)


def test_admissible_copy_keeps_ids_only():
    result, seen = _call(citations=[DIGEST, OTHER])
    assert result["schema"] == "wd.mind-replay-handoff.v1"
    assert result["authority"] == "none"
    assert result["outcome"] == "candidates"
    assert result["recipient"] == RECIPIENT
    assert result["source_event_sha256"] == [DIGEST, OTHER]
    assert result["budget"] == {"unit": "utf8_evidence_context_bytes", "top_k": 3,
                                "max_bytes": 8192, "copy_bytes": len(json.dumps(
                                    [DIGEST, OTHER], separators=(",", ":")).encode("ascii"))}
    assert seen["authors"] == ["lane-child"]
    assert TOKEN not in _dump(result)
    assert "lane-child" not in _dump(result)
    assert "reason" not in result


def test_denied_verdict_is_no_evidence_and_drops_ids():
    def check(citations, index, *, as_of, allowed_authors):
        return [{"source_event_sha256": citations[0], "verdict": "denied",
                 "reason": "not_visible", "superseded_by": []}]

    result, _seen = _call(check_citations=check)
    assert result["outcome"] == "no_evidence"
    assert result["source_event_sha256"] == []
    assert result["budget"]["copy_bytes"] == 0
    assert "not_visible" not in _dump(result)


def test_stale_verdict_is_no_evidence():
    def check(citations, index, *, as_of, allowed_authors):
        return [{"source_event_sha256": citations[0], "verdict": "stale",
                 "reason": "explicit_supersession", "superseded_by": [OTHER]}]

    result, _seen = _call(check_citations=check)
    assert result["outcome"] == "no_evidence"
    assert OTHER not in _dump(result)


def test_recipient_mismatch_does_not_call_or_inherit():
    calls = {"n": 0}

    def check(*_args, **_kwargs):
        calls["n"] += 1
        return []

    result, _seen = _call(recipient="codex-lead-1", check_citations=check)
    assert result["outcome"] == "no_evidence"
    assert result["recipient"] == "codex-lead-1"
    assert calls["n"] == 0


def test_text_citation_is_no_evidence_and_is_not_copied():
    result, seen = _call(citations=[{"text": TOKEN}])
    assert result["outcome"] == "no_evidence"
    assert seen == {}
    assert TOKEN not in _dump(result)


def test_over_top_k_and_over_budget_are_no_evidence():
    over_cap, _seen = _call(citations=[DIGEST, OTHER], top_k=1)
    assert over_cap["outcome"] == "no_evidence"
    assert over_cap["source_event_sha256"] == []
    tiny, _seen = _call(max_bytes=4)
    assert tiny["outcome"] == "no_evidence"
    assert tiny["budget"]["copy_bytes"] == 0


def test_absent_route_is_missing_route_not_a_score():
    for overrides in (
        {"check_citations": None},
        {"index": None},
        {"scope": None},
        {"citations": None},
        {"as_of": None},
        {"top_k": None},
        {"max_bytes": None},
    ):
        result, seen = _call(**overrides)
        assert result["outcome"] == "missing_route"
        assert result["source_event_sha256"] == []
        assert seen == {}
        assert result["authority"] == "none"


def test_invalid_budget_is_mismatch_not_missing_route():
    result, _seen = _call(top_k=True, max_bytes=0)
    assert result["outcome"] == "no_evidence"


def test_empty_citations_are_no_evidence():
    result, seen = _call(citations=[])
    assert result["outcome"] == "no_evidence"
    assert seen == {}


def test_list_and_object_routes_return_no_evidence():
    for route in ([], {}):
        result, seen = _call(citations=[], route=route)
        assert result["outcome"] == "no_evidence"
        assert result["source_event_sha256"] == []
        assert seen == {}
        joined = integrate(
            b"", [], recipient=RECIPIENT, scope=SCOPE, as_of=AS_OF,
            top_k=3, max_bytes=8192, route=route,
        )
        assert joined == result


def test_absolute_reference_cap_beats_a_looser_top_k():
    third = "ef" * 32
    fourth = "12" * 32
    calls = {"n": 0}

    def check(*_args, **_kwargs):
        calls["n"] += 1
        return []

    over, _seen = _call(citations=[DIGEST, OTHER, third, fourth], top_k=10, check_citations=check)
    assert over["outcome"] == "no_evidence"
    assert over["source_event_sha256"] == []
    assert calls["n"] == 0
    within, _seen = _call(citations=[DIGEST, OTHER, third], top_k=10)
    assert within["outcome"] == "candidates"
    assert within["source_event_sha256"] == [DIGEST, OTHER, third]
    raw = json.dumps(within, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    assert len(raw) <= 8192


def test_duplicate_ids_are_refused():
    result, seen = _call(citations=[DIGEST, DIGEST])
    assert result["outcome"] == "no_evidence"
    assert result["source_event_sha256"] == []
    assert seen == {}


def test_upstream_empty_outcomes_stay_distinct():
    for route, outcome in (("ABSTAIN", "abstain"), ("NO_ANSWER", "no_answer"),
                           ("UNMEASURED", "unmeasured"), ("REFUSED", "refusal"),
                           ("unknown", "unknown"), ("unmeasured", "unmeasured")):
        result, seen = _call(citations=[], route=route)
        assert result["outcome"] == outcome
        assert result["source_event_sha256"] == []
        assert seen == {}
    carried, _seen = _call(citations=[DIGEST], route="ABSTAIN")
    assert carried["outcome"] == "no_evidence"
    assert carried["source_event_sha256"] == []
    bogus, _seen = _call(citations=[], route="MAYBE")
    assert bogus["outcome"] == "no_evidence"


def test_unknown_verdict_is_not_no_evidence():
    def check(citations, index, *, as_of, allowed_authors):
        return [{"source_event_sha256": citations[0], "verdict": "unknown",
                 "reason": TOKEN, "superseded_by": []}]

    result, _seen = _call(check_citations=check)
    assert result["outcome"] == "unknown"
    assert result["source_event_sha256"] == []
    assert TOKEN not in _dump(result)


def test_checker_failure_is_not_a_scope_mismatch():
    def check(*_args, **_kwargs):
        raise RuntimeError(TOKEN)

    result, _seen = _call(check_citations=check)
    assert result["outcome"] == "checker_failed"
    assert result["source_event_sha256"] == []
    assert TOKEN not in _dump(result)


def test_integrate_without_fleet_modules_is_missing_route(monkeypatch):
    monkeypatch.setattr("tools.wd_mind_replay_handoff.bind_fleet", lambda: None)
    result = integrate(b"", [DIGEST], recipient=RECIPIENT, scope=dict(SCOPE), as_of=AS_OF,
                       top_k=3, max_bytes=8192)
    assert result["outcome"] == "missing_route"
    assert result["source_event_sha256"] == []
    assert TOKEN not in _dump(result)


def test_integrate_uses_injected_prefix_and_drops_row_text():
    prefix = (json.dumps({"agent": "lane-child", "body": TOKEN}) + "\n").encode("utf-8")
    seen = {}

    def index_prefix(raw):
        seen["prefix"] = raw
        return {"row": TOKEN}

    result = integrate(prefix, [DIGEST], recipient=RECIPIENT, scope=dict(SCOPE), as_of=AS_OF,
                       top_k=3, max_bytes=8192, index_prefix=index_prefix,
                       check_citations=_admissible)
    assert seen["prefix"] == prefix
    assert result["outcome"] == "candidates"
    assert result["source_event_sha256"] == [DIGEST]
    assert TOKEN not in _dump(result)


def test_explicit_candidates_route_uses_the_checker():
    calls = {"n": 0}

    def check(citations, index, *, as_of, allowed_authors):
        calls["n"] += 1
        return _admissible(citations, index, as_of=as_of, allowed_authors=allowed_authors)

    prefix = b"{}\n"
    result = integrate(prefix, [DIGEST], recipient=RECIPIENT, scope=dict(SCOPE), as_of=AS_OF,
                       top_k=3, max_bytes=8192, route="CANDIDATES",
                       index_prefix=lambda raw: {"prefix": raw}, check_citations=check)
    assert calls["n"] == 1
    assert result["outcome"] == "candidates"
    assert result["source_event_sha256"] == [DIGEST]
    empty = integrate(prefix, [], recipient=RECIPIENT, scope=dict(SCOPE), as_of=AS_OF,
                      top_k=3, max_bytes=8192, route="CANDIDATES",
                      index_prefix=lambda raw: {}, check_citations=check)
    assert empty["outcome"] == "no_evidence"
    assert empty["source_event_sha256"] == []


def test_integrate_abstain_does_not_need_the_fleet():
    result = integrate(b"", [], recipient=RECIPIENT, scope=dict(SCOPE), as_of=AS_OF,
                       top_k=3, max_bytes=8192, route="ABSTAIN")
    assert result["outcome"] == "abstain"
    assert result["source_event_sha256"] == []


def test_bound_index_failure_is_checker_failed():
    def index_prefix(_raw):
        raise RuntimeError(TOKEN)

    result = integrate(b"\n", [DIGEST], recipient=RECIPIENT, scope=dict(SCOPE), as_of=AS_OF,
                       top_k=3, max_bytes=8192, index_prefix=index_prefix,
                       check_citations=_admissible)
    assert result["outcome"] == "checker_failed"
    assert TOKEN not in _dump(result)


def test_prefix_that_is_not_bytes_is_no_evidence():
    result = integrate(TOKEN, [DIGEST], recipient=RECIPIENT, scope=dict(SCOPE), as_of=AS_OF,
                       top_k=3, max_bytes=8192, index_prefix=lambda raw: {},
                       check_citations=_admissible)
    assert result["outcome"] == "no_evidence"
    assert TOKEN not in _dump(result)
