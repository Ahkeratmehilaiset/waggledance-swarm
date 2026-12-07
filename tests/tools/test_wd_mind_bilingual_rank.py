# SPDX-License-Identifier: BUSL-1.1
"""Deterministic offline tests for tools/wd_mind_bilingual_rank.py."""
from __future__ import annotations

import json
import math
import pytest

from tools import wd_mind_bilingual_rank as mod
from tools import wd_mind_content_query_readonly as screen_mod


_SYNTHETIC_POLICY = screen_mod.IdentifierPolicy(("synthetic-blocked-id",))


def _screen_synthetic(raw_text: str) -> str:
    """Pass a synthetic passage through the unchanged production Mind screen."""
    decision, encoded = screen_mod._classify_with_policy(
        raw_text,
        screen_mod.MAX_MESSAGE_CHARS,
        _SYNTHETIC_POLICY,
    )
    assert decision == "KEEP", f"synthetic passage dropped by screen: {encoded}"
    return screen_mod.decode_text(encoded)


def _base_corpus() -> list[dict]:
    return [
        {
            "doc_id": "p_en_quota",
            "text": _screen_synthetic("quota reset lane plan for capacity monitor"),
            "score": 0.82,
        },
        {
            "doc_id": "p_fi_quota",
            "text": _screen_synthetic("käyttöraja nollaus suunnitelmat kaistoille"),
            "score": 0.82,
        },
        {
            "doc_id": "p_fi_review",
            "text": _screen_synthetic("tarkistuksessa hyväksyminen tila"),
            "score": 0.82,
        },
        {
            "doc_id": "p_en_cache",
            "text": _screen_synthetic("cache checksum corruption recovery"),
            "score": 0.81,
        },
        {
            "doc_id": "p_fi_capacity",
            "text": _screen_synthetic("kapasiteetissa valmistuminen seurannan tila"),
            "score": 0.81,
        },
    ]


def test_en_exact_fi_inflected_and_bidirectional_xling_positives() -> None:
    corpus = _base_corpus()

    # POS_EN: exact English match
    res_en = mod.rank_bilingual_candidates("quota reset lane plan", corpus)
    assert res_en["schema"] == mod.SCHEMA
    assert res_en["arm"] == mod.ARM_NAME
    assert res_en["outcome"] == "CANDIDATES"
    assert res_en["reason"] is None
    assert res_en["execution_allowed"] is False
    assert res_en["authority"] == "none"
    assert res_en["ranked_doc_ids"][0] == "p_en_quota"

    # POS_FI_MORPH: Finnish inflected query -> Finnish morphological match
    res_fi = mod.rank_bilingual_candidates("käyttörajan nollauksen suunnitelma", corpus)
    assert res_fi["outcome"] == "CANDIDATES"
    assert res_fi["ranked_doc_ids"][0] == "p_fi_quota"
    assert "p_en_quota" in res_fi["ranked_doc_ids"]

    # POS_XLING (FI -> EN): Finnish query matching English-only subset
    en_only = [c for c in corpus if c["doc_id"].startswith("p_en_")]
    res_fi_en = mod.rank_bilingual_candidates("käyttörajan nollaus kaistoille", en_only)
    assert res_fi_en["outcome"] == "CANDIDATES"
    assert res_fi_en["ranked_doc_ids"] == ["p_en_quota"]
    assert res_fi_en["diagnostics"][0]["glossary_hits"] >= 3

    # POS_XLING (EN -> FI): English query matching Finnish-only subset
    fi_only = [c for c in corpus if c["doc_id"].startswith("p_fi_")]
    res_en_fi = mod.rank_bilingual_candidates("quota reset plan", fi_only)
    assert res_en_fi["outcome"] == "CANDIDATES"
    assert res_en_fi["ranked_doc_ids"] == ["p_fi_quota"]
    assert res_en_fi["diagnostics"][0]["glossary_hits"] >= 3

    # Non-glossary Finnish morphological match via prefix-biased char 4-grams
    morph_only = [
        {
            "doc_id": "p_fi_morph_target",
            "text": _screen_synthetic("kääntäjä asetus käynnistys"),
            "score": 0.75,
        },
        {
            "doc_id": "p_fi_morph_noise",
            "text": _screen_synthetic("varastoinnissa kieltäyminen"),
            "score": 0.76,
        },
    ]
    res_morph = mod.rank_bilingual_candidates("kääntäjän asetukset", morph_only)
    assert res_morph["outcome"] == "CANDIDATES"
    assert res_morph["ranked_doc_ids"] == ["p_fi_morph_target"]
    assert res_morph["diagnostics"][0]["exact_hits"] == 0
    assert res_morph["diagnostics"][0]["glossary_hits"] == 0
    assert res_morph["diagnostics"][0]["char4_tokens_matched"] == 2

    # Finnish consonant gradation stems extract expected EN terms
    terms = mod.extract_bilingual_terms("katselmoinnin seurannan valvonnan aikakatkaisu")
    assert {"review", "monitor", "timeout"}.issubset(terms["glossary_en"])


def test_negative_controls_return_abstain_under_high_background_cosines() -> None:
    # Tightly packed 0.81-0.83 scores simulate multilingual encoder anisotropy.
    corpus = _base_corpus()

    # NEG_EN_OOC: out-of-corpus English query
    res_ooc = mod.rank_bilingual_candidates("quarterly payroll tax filing", corpus)
    assert res_ooc["outcome"] == "ABSTAIN"
    assert res_ooc["reason"] == "no_evidence_match"
    assert res_ooc["ranked_doc_ids"] == []
    assert res_ooc["diagnostics"] == []

    # NEG_FI_STOPWORDS: only high-frequency function words
    res_stop = mod.rank_bilingual_candidates("mikä on se ja kun ei ole", corpus)
    assert res_stop["outcome"] == "ABSTAIN"
    assert res_stop["reason"] == "no_evidence_match"
    assert res_stop["ranked_doc_ids"] == []

    # NEG_FI_SUFFIX_ADV: shared Finnish inflectional suffixes (-ssa, -minen)
    # must NOT trigger false positives on p_fi_review / p_fi_capacity.
    res_suffix = mod.rank_bilingual_candidates("varastoinnissa kieltäyminen", corpus)
    assert res_suffix["outcome"] == "ABSTAIN"
    assert res_suffix["reason"] == "no_evidence_match"
    assert res_suffix["ranked_doc_ids"] == []


def test_fail_oov_xling_abstain_without_false_positive_prefix_collision() -> None:
    """Known OOV FI->EN query must honestly ABSTAIN instead of colliding on 'tarkistu*'."""
    corpus = _base_corpus()
    res = mod.rank_bilingual_candidates("välimuisti tarkistussumma vaurio", corpus)
    assert res["outcome"] == "ABSTAIN"
    assert res["reason"] == "no_evidence_match"
    assert res["ranked_doc_ids"] == []
    assert "p_fi_review" not in res["ranked_doc_ids"]


def test_unmeasured_strictly_separated_from_abstain() -> None:
    # All vector scores unavailable -> UNMEASURED (never ABSTAIN)
    all_none = [
        {"doc_id": "d1", "text": "quota reset plan", "score": None},
        {"doc_id": "d2", "text": "bridge lane monitor", "score": None},
    ]
    res_all = mod.rank_bilingual_candidates("quota reset", all_none)
    assert res_all["outcome"] == "UNMEASURED"
    assert res_all["reason"] == "vector_scores_unavailable"
    assert res_all["ranked_doc_ids"] == []

    # Partial vector scores unavailable -> UNMEASURED
    partial_none = [
        {"doc_id": "d1", "text": "quota reset plan", "score": 0.90},
        {"doc_id": "d2", "text": "bridge lane monitor", "score": None},
    ]
    res_partial = mod.rank_bilingual_candidates("quota reset", partial_none)
    assert res_partial["outcome"] == "UNMEASURED"
    assert res_partial["reason"] == "partial_vector_scores_unavailable"
    assert res_partial["ranked_doc_ids"] == []

    # Empty candidate list -> ABSTAIN (no_eligible_candidates)
    res_empty = mod.rank_bilingual_candidates("quota reset", [])
    assert res_empty["outcome"] == "ABSTAIN"
    assert res_empty["reason"] == "no_eligible_candidates"

    # All superseded (even with score=None) -> ABSTAIN (no_eligible_candidates)
    res_sup = mod.rank_bilingual_candidates(
        "quota reset",
        [{"doc_id": "old1", "text": "quota reset", "score": None, "superseded": True}],
    )
    assert res_sup["outcome"] == "ABSTAIN"
    assert res_sup["reason"] == "no_eligible_candidates"


def test_superseded_excluded_and_generic_reply_never_hijacks() -> None:
    candidates = [
        {
            "doc_id": "old_exact",
            "text": "quota reset lane plan",
            "score": 0.99,
            "superseded": True,
        },
        {
            "doc_id": "generic_text",
            "text": mod.GENERIC_REPLY_TEXT,
            "score": 0.98,
        },
        {
            "doc_id": "generic_flagged",
            "text": "quota reset lane plan",
            "score": 0.97,
            "is_generic_reply": True,
        },
        {
            "doc_id": "active_row",
            "text": "quota reset plan for lane",
            "score": 0.78,
            "time_utc": "2026-12-07T20:00:00Z",
        },
    ]
    res = mod.rank_bilingual_candidates("quota reset lane", candidates)
    assert res["outcome"] == "CANDIDATES"
    assert res["ranked_doc_ids"] == ["active_row"]

    # Generic reply alone abstains cleanly
    only_generic = [
        {"doc_id": "g1", "text": mod.GENERIC_REPLY_TEXT, "score": 0.95},
    ]
    res_gen = mod.rank_bilingual_candidates("validation scope evidence", only_generic)
    assert res_gen["outcome"] == "ABSTAIN"
    assert res_gen["reason"] == "no_eligible_candidates"


def test_dense_margin_override_requires_three_doc_background() -> None:
    # With >= 3 eligible candidates, a true dense outlier clears dense_margin
    three_docs = [
        {"doc_id": "outlier", "text": "alpha beta gamma", "score": 0.91},
        {"doc_id": "bg1", "text": "delta epsilon zeta", "score": 0.80},
        {"doc_id": "bg2", "text": "eta theta iota", "score": 0.81},
    ]
    res_three = mod.rank_bilingual_candidates("unrelated oov query", three_docs)
    assert res_three["outcome"] == "CANDIDATES"
    assert res_three["ranked_doc_ids"] == ["outlier"]
    assert res_three["diagnostics"][0]["gate"] == "dense_margin"

    # With only 2 eligible candidates, dense_margin must NOT fire without lexical support
    two_docs = three_docs[:2]
    res_two = mod.rank_bilingual_candidates("unrelated oov query", two_docs)
    assert res_two["outcome"] == "ABSTAIN"
    assert res_two["reason"] == "no_evidence_match"


def test_deterministic_tie_break_and_no_raw_text_in_diagnostics() -> None:
    sentinel_doc = "SENTINELPASSAGEMARKER"
    sentinel_query = "SENTINELQUERYMARKER"
    docs = [
        {"doc_id": "doc_b", "text": f"quota reset {sentinel_doc}", "score": 0.85},
        {"doc_id": "doc_a", "text": f"quota reset {sentinel_doc}", "score": 0.85},
    ]
    res1 = mod.rank_bilingual_candidates(f"quota reset {sentinel_query}", docs)
    res2 = mod.rank_bilingual_candidates(f"quota reset {sentinel_query}", list(reversed(docs)))

    assert res1 == res2
    assert res1["outcome"] == "CANDIDATES"
    assert res1["ranked_doc_ids"] == ["doc_a", "doc_b"]
    serialized = json.dumps(res1)
    assert sentinel_doc not in serialized
    assert sentinel_query not in serialized
    assert res1["execution_allowed"] is False
    assert res1["authority"] == "none"


@pytest.mark.parametrize(
    ("query", "candidates", "config", "expected_reason"),
    [
        ("quota", [], "bad-config", "invalid_config"),
        ("quota", [], {"unknown_key": 1}, "invalid_config"),
        ("quota", [], {"top_k": 0}, "invalid_config"),
        ("quota", [], {"top_k": True}, "invalid_config"),
        ("quota", [], {"min_cosine": float("nan")}, "invalid_config"),
        ("quota", [], {"dense_abs_floor": 1.5}, "invalid_config"),
        ("quota", [], {"min_char4_coverage": 10**400}, "invalid_config"),
        (None, [], None, "invalid_query"),
        ("quota\x00reset", [], None, "invalid_query"),
        ("   ", [], None, "empty_query"),
        ("a" * (mod.MAX_QUERY_CHARS + 1), [], None, "query_too_long"),
        ("quota", "not-a-list", None, "invalid_candidates"),
        ("quota", ["not-a-dict"], None, "invalid_candidate_object"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 0.5, "extra": 1}], None, "unknown_candidate_field"),
        ("quota", [{"doc_id": "  ", "text": "ok", "score": 0.5}], None, "invalid_doc_id"),
        ("quota", [{"doc_id": "d\x001", "text": "ok", "score": 0.5}], None, "invalid_doc_id"),
        (
            "quota",
            [
                {"doc_id": "dup", "text": "ok", "score": 0.5},
                {"doc_id": "dup", "text": "ok2", "score": 0.6},
            ],
            None,
            "duplicate_doc_id",
        ),
        ("quota", [{"doc_id": "d1", "text": "bad\x00text", "score": 0.5}], None, "invalid_candidate_text"),
        ("quota", [{"doc_id": "d1", "text": "x" * (mod.MAX_TEXT_CHARS + 1), "score": 0.5}], None, "invalid_candidate_text"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 0.5, "superseded": "yes"}], None, "invalid_superseded_flag"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 0.5, "is_generic_reply": 1}], None, "invalid_generic_flag"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 0.5, "time_utc": 123}], None, "invalid_time_utc"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": True}], None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": math.nan}], None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": math.inf}], None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 10**400}], None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 1.01}], None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": -1.01}], None, "invalid_score"),
    ],
)
def test_refused_fail_closed_on_malformed_inputs(query, candidates, config, expected_reason) -> None:
    res = mod.rank_bilingual_candidates(query, candidates, config=config)
    assert res["outcome"] == "REFUSED"
    assert res["reason"] == expected_reason
    assert res["ranked_doc_ids"] == []
    assert res["diagnostics"] == []
    assert res["execution_allowed"] is False
    assert res["authority"] == "none"


def test_extract_bilingual_terms_rejects_invalid_text() -> None:
    with pytest.raises(ValueError):
        mod.extract_bilingual_terms(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        mod.extract_bilingual_terms("bad\x00input")


def test_empty_and_whitespace_passages_excluded_before_median() -> None:
    """Regression: empty/whitespace-only passages must never win dense_margin or skew median."""
    for blank_text in ("", "   ", "\t\n\r ", "\u00a0\u2003"):
        res = mod.rank_bilingual_candidates(
            "harbour inspection",
            [
                {"doc_id": "blank", "text": blank_text, "score": 0.97},
                {"doc_id": "d2", "text": "budget", "score": 0.65},
                {"doc_id": "d3", "text": "maintenance", "score": 0.66},
            ],
        )
        assert res["outcome"] == "ABSTAIN"
        assert res["reason"] == "no_evidence_match"
        assert res["ranked_doc_ids"] == []

    # Blank high-score rows must also be excluded BEFORE median calculation so
    # they neither shift background median upward nor win dense_margin.
    res_median = mod.rank_bilingual_candidates(
        "harbour inspection",
        [
            {"doc_id": "blank1", "text": "", "score": 0.97},
            {"doc_id": "blank2", "text": "   \n\t ", "score": 0.96},
            {"doc_id": "outlier", "text": "alpha beta gamma", "score": 0.85},
            {"doc_id": "bg1", "text": "budget", "score": 0.80},
            {"doc_id": "bg2", "text": "maintenance", "score": 0.80},
        ],
    )
    assert res_median["outcome"] == "CANDIDATES"
    assert res_median["ranked_doc_ids"] == ["outlier"]
    assert res_median["diagnostics"][0]["gate"] == "dense_margin"

    # All blank/whitespace-only candidates -> ABSTAIN (no_eligible_candidates)
    res_all_blank = mod.rank_bilingual_candidates(
        "harbour inspection",
        [
            {"doc_id": "b1", "text": "", "score": 0.97},
            {"doc_id": "b2", "text": "   \t\n ", "score": 0.95},
        ],
    )
    assert res_all_blank["outcome"] == "ABSTAIN"
    assert res_all_blank["reason"] == "no_eligible_candidates"
    assert res_all_blank["ranked_doc_ids"] == []


def test_long_finnish_compound_remains_redacted_by_unchanged_screen() -> None:
    """Confirm unchanged production screen still redacts >=16-char runs and ranker handles it."""
    screened = _screen_synthetic("käyttörajanollaukset kaistoille")
    assert "token-redacted" in screened
    res = mod.rank_bilingual_candidates(
        "käyttörajan nollaus",
        [{"doc_id": "d_redacted", "text": screened, "score": 0.80}],
    )
    # Without weakening the screen, the redacted compound alone yields honest ABSTAIN.
    assert res["outcome"] == "ABSTAIN"
    assert res["reason"] == "no_evidence_match"
