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
    assert res_en["calibration_status"] == mod.CALIBRATION_STATUS
    assert len(res_en["tuning_sha256"]) == 64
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

    # Finnish consonant gradation stems extract expected EN terms;
    # polysemous "tilaa" ("to order" / "space") is excluded while "tilan" stays mapped.
    terms = mod.extract_bilingual_terms("katselmoinnin seurannan valvonnan aikakatkaisu")
    assert {"review", "monitor", "timeout"}.issubset(terms["glossary_en"])
    assert "status" not in mod.extract_bilingual_terms("tilaa uudet levyt")["glossary_en"]
    assert "status" in mod.extract_bilingual_terms("tilan muutos")["glossary_en"]


def test_negative_controls_return_abstain_under_high_background_cosines() -> None:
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


def test_rco2_counterexamples_new_head_vs_cluster_and_common_pass_vocabulary() -> None:
    """RCO2 counterexamples: common EN/FI words and generic bridge glossary hits abstain."""
    # Counterexample A: "new cluster" must NOT match "new head" rows
    new_head_rows = [
        {"doc_id": "h1", "text": "new head pushed for capacity check", "score": 0.81},
        {"doc_id": "h2", "text": "new head verified on branch", "score": 0.80},
        {"doc_id": "h3", "text": "new head noted in bridge log", "score": 0.80},
    ]
    res_new_head = mod.rank_bilingual_candidates(
        "when was the database migrated to the new cluster",
        new_head_rows,
    )
    assert res_new_head["outcome"] == "ABSTAIN"
    assert res_new_head["reason"] == "no_evidence_match"
    assert res_new_head["ranked_doc_ids"] == []

    # Counterexample B: FI "kuka hyväksyi uuden varmenteen" -> glossary "pass" must NOT match
    # routine bridge "pass" rows (both in batch mode and with frozen corpus DF).
    pass_rows = [
        {"doc_id": "r1", "text": "rco pass at head for slice", "score": 0.81},
        {"doc_id": "r2", "text": "second reviewer pass recorded", "score": 0.80},
        {"doc_id": "r3", "text": "bridge pass status update", "score": 0.80},
    ]
    res_pass_batch = mod.rank_bilingual_candidates(
        "kuka hyväksyi uuden varmenteen",
        pass_rows,
    )
    assert res_pass_batch["outcome"] == "ABSTAIN"
    assert res_pass_batch["reason"] == "no_evidence_match"

    frozen_df = {"pass": 650, "head": 400, "bridge": 800, "status": 700, "varmenteen": 0}
    res_pass_df = mod.rank_bilingual_candidates(
        "kuka hyväksyi uuden varmenteen",
        pass_rows,
        corpus_term_df=frozen_df,
        corpus_doc_count=1000,
    )
    assert res_pass_df["outcome"] == "ABSTAIN"
    assert res_pass_df["reason"] == "no_evidence_match"

    # RCO2 fix (d): common words appearing in EVERY row of a corpus; never-happened EN
    # and FI glossary-stem queries sharing only those ubiquitous words both ABSTAIN.
    ubiquitous_corpus = [
        {"doc_id": f"u{i}", "text": f"bridge pass status routine row{i}", "score": 0.81}
        for i in range(6)
    ]
    res_en_ubiq = mod.rank_bilingual_candidates(
        "when was the bridge glacier audited",
        ubiquitous_corpus,
        corpus_term_df={"bridge": 1000, "pass": 1000, "status": 1000, "glacier": 0, "audited": 0},
        corpus_doc_count=1000,
    )
    assert res_en_ubiq["outcome"] == "ABSTAIN"
    assert res_en_ubiq["reason"] == "no_evidence_match"

    res_fi_ubiq = mod.rank_bilingual_candidates(
        "kuka hyväksyi jäätikön varmenteen",
        ubiquitous_corpus,
        corpus_term_df={"bridge": 1000, "pass": 1000, "status": 1000},
        corpus_doc_count=1000,
    )
    assert res_fi_ubiq["outcome"] == "ABSTAIN"
    assert res_fi_ubiq["reason"] == "no_evidence_match"

    # Batch-only fallback (no corpus_term_df): even a non-generic word appearing
    # in every row must NOT trigger single-hit admission on an out-of-corpus query.
    every_row_non_generic = [
        {"doc_id": f"e{i}", "text": f"projectalpha maintenance note{i}", "score": 0.81}
        for i in range(6)
    ]
    res_every_row = mod.rank_bilingual_candidates(
        "when was projectalpha glacier audited",
        every_row_non_generic,
    )
    assert res_every_row["outcome"] == "ABSTAIN"
    assert res_every_row["reason"] == "no_evidence_match"


@pytest.mark.parametrize(("query", "decision_df", "review_df", "expected"), [
    ("bridge decision review glacier", 1000, 1000, "ABSTAIN"),
    ("bridge decisions reviews glacier", 1000, 1000, "ABSTAIN"),
    ("decisions decisioning glacier", 25, 1000, "ABSTAIN"),
    ("bridge decisions reviews glacier", 25, 25, "CANDIDATES"),
])
def test_inflected_gram_matches_require_distinct_non_ubiquitous_document_terms(
    query, decision_df, review_df, expected,
):
    corpus = [
        {"doc_id": f"doc-{i}", "text": "bridge decision review status", "score": 0.81}
        for i in range(6)
    ]
    result = mod.rank_bilingual_candidates(
        query, corpus, corpus_doc_count=1000,
        corpus_term_df={"bridge": 1000, "status": 1000, "decision": decision_df, "review": review_df},
    )
    assert result["outcome"] == expected


def test_idf_weighting_favors_rare_decisive_match_over_multiple_common_terms() -> None:
    """A short row matching one rare decisive term must outrank a long row matching common terms."""
    candidates = [
        {
            "doc_id": "common_long",
            "text": "bridge lane status routine review heartbeat",
            "score": 0.82,
        },
        {
            "doc_id": "rare_short",
            "text": "shardlock recovery protocol",
            "score": 0.82,
        },
        {
            "doc_id": "bg",
            "text": "unrelated archive entry",
            "score": 0.80,
        },
    ]

    # Mode 1: Frozen corpus DF supplied (3 moderately common words vs 1 rare <=1% word)
    res_df = mod.rank_bilingual_candidates(
        "bridge lane status shardlock",
        candidates,
        corpus_term_df={"bridge": 220, "lane": 210, "status": 230, "shardlock": 2},
        corpus_doc_count=1000,
    )
    assert res_df["outcome"] == "CANDIDATES"
    assert res_df["ranked_doc_ids"][0] == "rare_short"
    assert res_df["diagnostics"][0]["rare_exact_hits"] == 1
    if len(res_df["diagnostics"]) > 1:
        assert res_df["diagnostics"][0]["exact_idf"] > res_df["diagnostics"][1]["exact_idf"]

    # Mode 2: Batch-only fallback (no corpus_term_df) still puts rare_short first
    res_batch = mod.rank_bilingual_candidates("bridge lane status shardlock", candidates)
    assert res_batch["outcome"] == "CANDIDATES"
    assert res_batch["ranked_doc_ids"][0] == "rare_short"


def test_outcome_separation_no_answer_unmeasured_abstain() -> None:
    """RCO1 #1 & #2 + RCO2 #4: separate NO_ANSWER, UNMEASURED (checked before filter), ABSTAIN."""
    # Empty upstream candidate list -> NO_ANSWER (never ABSTAIN)
    res_empty = mod.rank_bilingual_candidates("quota reset", [])
    assert res_empty["outcome"] == "NO_ANSWER"
    assert res_empty["reason"] == "no_upstream_candidates"
    assert res_empty["ranked_doc_ids"] == []

    # All vector scores unavailable -> UNMEASURED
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

    # RCO1 #2: missing score checked BEFORE filtering superseded/blank/generic rows
    res_sup_none = mod.rank_bilingual_candidates(
        "quota reset",
        [{"doc_id": "old1", "text": "quota reset", "score": None, "superseded": True}],
        config={"preserve_superseded": False},
    )
    assert res_sup_none["outcome"] == "UNMEASURED"
    assert res_sup_none["reason"] == "vector_scores_unavailable"

    res_blank_none = mod.rank_bilingual_candidates(
        "quota reset",
        [{"doc_id": "b1", "text": "   ", "score": None}],
    )
    assert res_blank_none["outcome"] == "UNMEASURED"
    assert res_blank_none["reason"] == "vector_scores_unavailable"

    # Non-empty scored input where all rows are generic/blank -> ABSTAIN (no_eligible_candidates)
    res_only_generic = mod.rank_bilingual_candidates(
        "validation scope evidence",
        [{"doc_id": "g1", "text": mod.GENERIC_REPLY_TEXT, "score": 0.95}],
    )
    assert res_only_generic["outcome"] == "ABSTAIN"
    assert res_only_generic["reason"] == "no_eligible_candidates"


def test_superseded_preserved_by_default_for_prior_state_and_generic_excluded() -> None:
    """RCO2 #3: preserve superseded rows as prior-state evidence and pass flag through."""
    # Prior-state question: superseded row carries the earlier fact and stays eligible
    prior_candidates = [
        {
            "doc_id": "prior_reserve",
            "text": "reserve percentage was ten",
            "score": 0.85,
            "superseded": True,
        },
        {
            "doc_id": "generic_text",
            "text": mod.GENERIC_REPLY_TEXT,
            "score": 0.98,
        },
        {
            "doc_id": "generic_flagged",
            "text": "reserve percentage was ten",
            "score": 0.97,
            "is_generic_reply": True,
        },
        {
            "doc_id": "unrelated_active",
            "text": "harbour maintenance docket",
            "score": 0.78,
            "superseded": False,
        },
    ]
    res_prior = mod.rank_bilingual_candidates("earlier reserve percentage", prior_candidates)
    assert res_prior["outcome"] == "CANDIDATES"
    assert res_prior["ranked_doc_ids"] == ["prior_reserve"]
    assert res_prior["diagnostics"][0]["superseded"] is True

    # On an exact score tie, non-superseded breaks ahead of superseded deterministically
    tie_candidates = [
        {"doc_id": "a_old", "text": "quota reset schedule", "score": 0.85, "superseded": True},
        {"doc_id": "z_new", "text": "quota reset schedule", "score": 0.85, "superseded": False},
    ]
    res_tie = mod.rank_bilingual_candidates("quota reset", tie_candidates)
    assert res_tie["outcome"] == "CANDIDATES"
    assert res_tie["ranked_doc_ids"] == ["z_new", "a_old"]
    assert [d["superseded"] for d in res_tie["diagnostics"]] == [False, True]

    # Explicit caller opt-out via config["preserve_superseded"] = False excludes superseded rows
    res_filtered = mod.rank_bilingual_candidates(
        "earlier reserve percentage",
        prior_candidates,
        config={"preserve_superseded": False},
    )
    assert res_filtered["outcome"] == "ABSTAIN"
    assert res_filtered["reason"] == "no_evidence_match"


def test_dense_margin_override_requires_three_doc_background() -> None:
    three_docs = [
        {"doc_id": "outlier", "text": "alpha beta gamma", "score": 0.91},
        {"doc_id": "bg1", "text": "delta epsilon zeta", "score": 0.80},
        {"doc_id": "bg2", "text": "eta theta iota", "score": 0.81},
    ]
    res_three = mod.rank_bilingual_candidates("unrelated oov query", three_docs)
    assert res_three["outcome"] == "CANDIDATES"
    assert res_three["ranked_doc_ids"] == ["outlier"]
    assert res_three["diagnostics"][0]["gate"] == "dense_margin"

    two_docs = three_docs[:2]
    res_two = mod.rank_bilingual_candidates("unrelated oov query", two_docs)
    assert res_two["outcome"] == "ABSTAIN"
    assert res_two["reason"] == "no_evidence_match"


def test_deterministic_tie_break_sha256_doc_id_mode_and_no_raw_text_leak() -> None:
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

    # Strict 64-hex source_event_sha256 doc_id mode
    h1 = "a" * 64
    h2 = "b" * 64
    res_sha = mod.rank_bilingual_candidates(
        "quota reset",
        [
            {"doc_id": h1, "text": "quota reset schedule", "score": 0.84},
            {"doc_id": h2, "text": "unrelated entry", "score": 0.70},
        ],
        config={"require_sha256_doc_id": True},
    )
    assert res_sha["outcome"] == "CANDIDATES"
    assert res_sha["ranked_doc_ids"] == [h1]

    res_sha_bad = mod.rank_bilingual_candidates(
        "quota reset",
        [{"doc_id": "not-a-64-hex-hash", "text": "quota reset schedule", "score": 0.84}],
        config={"require_sha256_doc_id": True},
    )
    assert res_sha_bad["outcome"] == "REFUSED"
    assert res_sha_bad["reason"] == "invalid_doc_id"


def test_frozen_tuning_fingerprint_determinism_and_change_sensitivity() -> None:
    fp1 = mod.frozen_tuning_fingerprint()
    fp2 = mod.frozen_tuning_fingerprint(dict(mod.DEFAULT_CONFIG))
    assert fp1 == fp2
    assert fp1["schema"] == mod.TUNING_SCHEMA
    assert fp1["calibration_status"] == mod.CALIBRATION_STATUS
    assert len(fp1["tuning_sha256"]) == 64

    res = mod.rank_bilingual_candidates("quota reset", [])
    assert res["tuning_sha256"] == fp1["tuning_sha256"]

    fp_changed = mod.frozen_tuning_fingerprint({"dense_abs_floor": 0.86})
    assert fp_changed["tuning_sha256"] != fp1["tuning_sha256"]

    with pytest.raises(ValueError, match="invalid_config"):
        mod.frozen_tuning_fingerprint({"unknown": 1})


@pytest.mark.parametrize(
    ("query", "candidates", "config", "corpus_df", "corpus_n", "expected_reason"),
    [
        ("quota", [], "bad-config", None, None, "invalid_config"),
        ("quota", [], {"unknown_key": 1}, None, None, "invalid_config"),
        ("quota", [], {"top_k": 0}, None, None, "invalid_config"),
        ("quota", [], {"top_k": True}, None, None, "invalid_config"),
        ("quota", [], {"min_cosine": float("nan")}, None, None, "invalid_config"),
        ("quota", [], {"dense_abs_floor": 1.5}, None, None, "invalid_config"),
        ("quota", [], {"min_char4_coverage": 10**400}, None, None, "invalid_config"),
        ("quota", [], {"preserve_superseded": "yes"}, None, None, "invalid_config"),
        ("quota", [], {"require_sha256_doc_id": 1}, None, None, "invalid_config"),
        ("quota", [], {"min_multi_hits": 1}, None, None, "invalid_config"),
        ("quota", [], {"weight_exact": -0.1}, None, None, "invalid_config"),
        (None, [], None, None, None, "invalid_query"),
        ("quota\x00reset", [], None, None, None, "invalid_query"),
        ("   ", [], None, None, None, "empty_query"),
        ("a" * (mod.MAX_QUERY_CHARS + 1), [], None, None, None, "query_too_long"),
        ("quota", [], None, {"quota": 1}, None, "invalid_corpus_stats"),
        ("quota", [], None, None, 100, "invalid_corpus_stats"),
        ("quota", [], None, {"quota": 101}, 100, "invalid_corpus_stats"),
        ("quota", [], None, {"quota": True}, 100, "invalid_corpus_stats"),
        ("quota", [], None, {"bad\x00term": 1}, 100, "invalid_corpus_stats"),
        ("quota", [], None, {"quota": 1}, True, "invalid_corpus_stats"),
        ("quota", "not-a-list", None, None, None, "invalid_candidates"),
        ("quota", ["not-a-dict"], None, None, None, "invalid_candidate_object"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 0.5, "extra": 1}], None, None, None, "unknown_candidate_field"),
        ("quota", [{"doc_id": "  ", "text": "ok", "score": 0.5}], None, None, None, "invalid_doc_id"),
        ("quota", [{"doc_id": "free text id", "text": "ok", "score": 0.5}], None, None, None, "invalid_doc_id"),
        ("quota", [{"doc_id": "d\x001", "text": "ok", "score": 0.5}], None, None, None, "invalid_doc_id"),
        (
            "quota",
            [
                {"doc_id": "dup", "text": "ok", "score": 0.5},
                {"doc_id": "dup", "text": "ok2", "score": 0.6},
            ],
            None,
            None,
            None,
            "duplicate_doc_id",
        ),
        ("quota", [{"doc_id": "d1", "text": "bad\x00text", "score": 0.5}], None, None, None, "invalid_candidate_text"),
        ("quota", [{"doc_id": "d1", "text": "x" * (mod.MAX_TEXT_CHARS + 1), "score": 0.5}], None, None, None, "invalid_candidate_text"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 0.5, "superseded": "yes"}], None, None, None, "invalid_superseded_flag"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 0.5, "is_generic_reply": 1}], None, None, None, "invalid_generic_flag"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 0.5, "time_utc": 123}], None, None, None, "invalid_time_utc"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": True}], None, None, None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": math.nan}], None, None, None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": math.inf}], None, None, None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 10**400}], None, None, None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": 1.01}], None, None, None, "invalid_score"),
        ("quota", [{"doc_id": "d1", "text": "ok", "score": -1.01}], None, None, None, "invalid_score"),
    ],
)
def test_refused_fail_closed_on_malformed_inputs(
    query,
    candidates,
    config,
    corpus_df,
    corpus_n,
    expected_reason,
) -> None:
    res = mod.rank_bilingual_candidates(
        query,
        candidates,
        config=config,
        corpus_term_df=corpus_df,
        corpus_doc_count=corpus_n,
    )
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
    assert res["outcome"] == "ABSTAIN"
    assert res["reason"] == "no_evidence_match"
