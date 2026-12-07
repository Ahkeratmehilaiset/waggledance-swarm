#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Optional, offline-only bilingual ranking and abstention arm for Mind replay.

This module is pure stdlib Python and strictly offline:
- Operates only on caller-supplied plain data (already-screened, decoded
  synthetic passages and precomputed similarity scores).
- Never mutates or weakens production Mind screens
  (``tools/wd_mind_content_query_readonly.py``), never wires itself into live
  Mind runtime paths, never reads credentials or files, and never invokes any
  model, translation provider, or subprocess.
- Strictly separates four outcomes:
  ``CANDIDATES`` | ``ABSTAIN`` | ``UNMEASURED`` | ``REFUSED``.
- Always emits ``execution_allowed: False`` and ``authority: "none"``, and
  never echoes raw passage or query text inside ``diagnostics`` or ``reason``.
"""
from __future__ import annotations

import math
import re
from typing import Any

SCHEMA = "wd.mind-bilingual-rank-result.v1"
ARM_NAME = "optional_bilingual_v2"

MAX_QUERY_CHARS = 512
MAX_TEXT_CHARS = 4096
MAX_DOC_ID_CHARS = 256
MAX_CANDIDATES = 10_000

# Default generic bound-reply line (mirrors tools/wd_mind_full_runtime.py).
GENERIC_REPLY_TEXT = "Task result supplied; see validation scope and evidence."

# Matches tools/wd_mind_content_query_readonly.py::_Q4_TOKEN.
_TOKEN_RE = re.compile(r"[^\W_]{2,}", re.UNICODE)

# High-frequency EN/FI function words excluded from standalone exact-hit evidence
# so out-of-corpus queries cannot bypass ABSTAIN on function words like "on"/"ja".
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "has", "have", "had", "not", "but", "into", "about", "what", "which", "when",
    "how", "where", "who", "can", "will", "all", "any", "its", "our", "your",
    "ja", "on", "ei", "tai", "kun", "se", "ne", "onko", "mikä", "mitä", "missä",
    "milloin", "miten", "kuka", "että", "joka", "jotka", "sekä", "myös", "vain",
    "ole", "oli", "ovat", "oleva", "sen", "niin", "nyt", "jos", "kuin", "koko",
})

# Strictly unambiguous FI -> EN WaggleDance Bridge domain mappings.
# Polysemous stems (e.g. "tarkistu*", which collides across "tarkistussumma"
# checksum vs "tarkistuksessa" review) are intentionally omitted to prevent
# false-positive prefix collisions on OOV queries.
_FI_EXACT_TO_EN: dict[str, str] = {
    "tila": "status",
    "tilan": "status",
    "tilaa": "status",
    "tilassa": "status",
    "tilasta": "status",
    "tilaan": "status",
    "esto": "block",
    "eston": "block",
    "estot": "block",
    "loki": "log",
    "lokin": "log",
    "lokissa": "log",
    "lokista": "log",
    "vika": "error",
    "vian": "error",
    "viat": "error",
}

_FI_STEM_TO_EN: tuple[tuple[str, str], ...] = (
    ("käyttöraja", "quota"),
    ("kiintiö", "quota"),
    ("nollaus", "reset"),
    ("kaista", "lane"),
    ("kaisto", "lane"),
    ("katselmoin", "review"),
    ("kapasiteet", "capacity"),
    ("heräty", "wake"),
    ("silta", "bridge"),
    ("sillan", "bridge"),
    ("muisti", "mind"),
    ("haara", "branch"),
    ("aikakatkais", "timeout"),
    ("virhe", "error"),
    ("hyväksy", "pass"),
    ("hylkä", "reject"),
    ("suunnitelm", "plan"),
    ("päätö", "decision"),
    ("kysely", "query"),
    ("yhdist", "merge"),
    ("seurant", "monitor"),
    ("seurann", "monitor"),
    ("valvon", "monitor"),
)

DEFAULT_CONFIG: dict[str, Any] = {
    "top_k": 3,
    "min_cosine": 0.55,
    "dense_abs_floor": 0.84,
    "dense_margin_over_median": 0.04,
    "min_char4_coverage": 0.25,
    "min_distinct_query_tokens": 2,
    "min_token_gram_ratio": 0.50,
}

_ALLOWED_CANDIDATE_KEYS = frozenset({
    "doc_id",
    "text",
    "score",
    "time_utc",
    "superseded",
    "is_generic_reply",
})


def _is_finite_number(value: Any) -> bool:
    if type(value) is int:
        return True
    if type(value) is float:
        return math.isfinite(value)
    return False


def _validate_unit_float(value: Any, low: float, high: float) -> float | None:
    if not _is_finite_number(value):
        return None
    if not (low <= value <= high):
        return None
    return float(value)


def _response(
    *,
    outcome: str,
    reason: str | None,
    ranked_doc_ids: list[str] | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "arm": ARM_NAME,
        "outcome": outcome,
        "reason": reason,
        "ranked_doc_ids": list(ranked_doc_ids or []),
        "diagnostics": list(diagnostics or []),
        "execution_allowed": False,
        "authority": "none",
    }


def _validate_config(config: Any) -> dict[str, Any] | None:
    merged = dict(DEFAULT_CONFIG)
    if config is None:
        return merged
    if type(config) is not dict:
        return None
    for key, value in config.items():
        if key not in DEFAULT_CONFIG:
            return None
        merged[key] = value

    top_k = merged["top_k"]
    if type(top_k) is not int or not (1 <= top_k <= 10):
        return None
    min_distinct = merged["min_distinct_query_tokens"]
    if type(min_distinct) is not int or not (1 <= min_distinct <= 10):
        return None

    min_cosine = _validate_unit_float(merged["min_cosine"], -1.0, 1.0)
    dense_abs_floor = _validate_unit_float(merged["dense_abs_floor"], -1.0, 1.0)
    dense_margin = _validate_unit_float(merged["dense_margin_over_median"], 0.0, 2.0)
    min_char4_cov = _validate_unit_float(merged["min_char4_coverage"], 0.0, 1.0)
    min_tok_ratio = _validate_unit_float(merged["min_token_gram_ratio"], 0.0, 1.0)
    if None in (min_cosine, dense_abs_floor, dense_margin, min_char4_cov, min_tok_ratio):
        return None

    return {
        "top_k": top_k,
        "min_cosine": min_cosine,
        "dense_abs_floor": dense_abs_floor,
        "dense_margin_over_median": dense_margin,
        "min_char4_coverage": min_char4_cov,
        "min_distinct_query_tokens": min_distinct,
        "min_token_gram_ratio": min_tok_ratio,
    }


def _prefix_char4(token: str) -> frozenset[str]:
    """Prefix-biased intra-word 4-grams (reduces Finnish suffix collisions)."""
    if len(token) < 4:
        return frozenset()
    cut = max(4, int(math.ceil(len(token) * 0.65)))
    stem = token[:cut]
    return frozenset(stem[i:i + 4] for i in range(len(stem) - 3))


def extract_bilingual_terms(text: str) -> dict[str, Any]:
    """Extract normalized word tokens, prefix 4-grams per token, and FI->EN terms.

    Pure stdlib helper with zero I/O or external dependencies.
    """
    if type(text) is not str or "\x00" in text:
        raise ValueError("text must be a plain str without NUL bytes")

    raw_tokens = _TOKEN_RE.findall(text.lower())
    content_words = frozenset(tok for tok in raw_tokens if tok not in _STOPWORDS)
    prefix_grams_by_token: dict[str, frozenset[str]] = {}
    glossary_en: set[str] = set()

    for tok in content_words:
        grams = _prefix_char4(tok)
        if grams:
            prefix_grams_by_token[tok] = grams
        exact_en = _FI_EXACT_TO_EN.get(tok)
        if exact_en is not None:
            glossary_en.add(exact_en)
            continue
        for fi_stem, en_word in _FI_STEM_TO_EN:
            if tok.startswith(fi_stem):
                glossary_en.add(en_word)

    return {
        "words": content_words,
        "prefix_grams_by_token": prefix_grams_by_token,
        "glossary_en": frozenset(glossary_en),
    }


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _token_char4_overlap(
    query_grams_by_token: dict[str, frozenset[str]],
    doc_grams_by_token: dict[str, frozenset[str]],
    *,
    min_token_gram_ratio: float,
) -> tuple[int, float]:
    """Count distinct query tokens with strong prefix-4gram match in document."""
    if not query_grams_by_token or not doc_grams_by_token:
        return 0, 0.0
    doc_token_gram_sets = tuple(doc_grams_by_token.values())
    matched_tokens = 0
    total_ratio = 0.0
    for q_grams in query_grams_by_token.values():
        best_ratio = 0.0
        for d_grams in doc_token_gram_sets:
            common = len(q_grams & d_grams)
            if common:
                # Normalize by the shorter prefix-gram set so a short nominative
                # stem (e.g. "asetus") matches its longer inflected form ("asetukset").
                ratio = common / min(len(q_grams), len(d_grams))
                if ratio > best_ratio:
                    best_ratio = ratio
        if best_ratio >= min_token_gram_ratio:
            matched_tokens += 1
            total_ratio += best_ratio
    coverage = total_ratio / len(query_grams_by_token)
    return matched_tokens, round(coverage, 6)


def rank_bilingual_candidates(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Rank pre-screened synthetic candidates or return ABSTAIN/UNMEASURED/REFUSED.

    Pure-data offline arm. Never reads files or models, never weakens screens,
    and never echoes raw query or passage text in diagnostics or reasons.
    """
    cfg = _validate_config(config)
    if cfg is None:
        return _response(outcome="REFUSED", reason="invalid_config")

    if type(query) is not str or "\x00" in query:
        return _response(outcome="REFUSED", reason="invalid_query")
    if not query.strip():
        return _response(outcome="REFUSED", reason="empty_query")
    if len(query) > MAX_QUERY_CHARS:
        return _response(outcome="REFUSED", reason="query_too_long")

    if type(candidates) is not list:
        return _response(outcome="REFUSED", reason="invalid_candidates")
    if len(candidates) > MAX_CANDIDATES:
        return _response(outcome="REFUSED", reason="too_many_candidates")

    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for item in candidates:
        if type(item) is not dict:
            return _response(outcome="REFUSED", reason="invalid_candidate_object")
        if any(key not in _ALLOWED_CANDIDATE_KEYS for key in item):
            return _response(outcome="REFUSED", reason="unknown_candidate_field")

        doc_id = item.get("doc_id")
        if (
            type(doc_id) is not str
            or not doc_id.strip()
            or len(doc_id) > MAX_DOC_ID_CHARS
            or "\x00" in doc_id
        ):
            return _response(outcome="REFUSED", reason="invalid_doc_id")
        if doc_id in seen_ids:
            return _response(outcome="REFUSED", reason="duplicate_doc_id")
        seen_ids.add(doc_id)

        text = item.get("text")
        if type(text) is not str or len(text) > MAX_TEXT_CHARS or "\x00" in text:
            return _response(outcome="REFUSED", reason="invalid_candidate_text")

        superseded = item.get("superseded", False)
        if type(superseded) is not bool:
            return _response(outcome="REFUSED", reason="invalid_superseded_flag")

        is_generic_flag = item.get("is_generic_reply", False)
        if type(is_generic_flag) is not bool:
            return _response(outcome="REFUSED", reason="invalid_generic_flag")

        time_utc = item.get("time_utc")
        if time_utc is not None and (type(time_utc) is not str or "\x00" in time_utc or len(time_utc) > 64):
            return _response(outcome="REFUSED", reason="invalid_time_utc")

        raw_score = item.get("score")
        if raw_score is None:
            score_val = None
        else:
            score_val = _validate_unit_float(raw_score, -1.0, 1.0)
            if score_val is None:
                return _response(outcome="REFUSED", reason="invalid_score")

        stripped_text = text.strip()
        is_empty = not stripped_text
        is_generic = is_generic_flag or (stripped_text == GENERIC_REPLY_TEXT)
        validated.append({
            "doc_id": doc_id,
            "text": text,
            "score": score_val,
            "superseded": superseded,
            "is_empty": is_empty,
            "is_generic": is_generic,
        })

    # Filter out superseded rows, empty/whitespace-only passages, and generic
    # bound-reply placeholders before checking scores or computing median cosine.
    eligible = [
        c for c in validated
        if not c["superseded"] and not c["is_empty"] and not c["is_generic"]
    ]
    if not eligible:
        return _response(outcome="ABSTAIN", reason="no_eligible_candidates")

    # Separate UNMEASURED (Mind/encoder did not run or partially missing scores)
    # from ABSTAIN (Mind ran cleanly and found no matching evidence).
    if any(c["score"] is None for c in eligible):
        all_missing = all(c["score"] is None for c in eligible)
        return _response(
            outcome="UNMEASURED",
            reason="vector_scores_unavailable" if all_missing else "partial_vector_scores_unavailable",
        )

    query_terms = extract_bilingual_terms(query)
    q_words = query_terms["words"]
    q_glossary_en = query_terms["glossary_en"]
    q_grams = query_terms["prefix_grams_by_token"]

    dense_scores = [float(c["score"]) for c in eligible]
    median_cosine = _median(dense_scores)
    dense_threshold = max(cfg["dense_abs_floor"], median_cosine + cfg["dense_margin_over_median"])

    admitted: list[dict[str, Any]] = []
    for cand in eligible:
        dense_score = float(cand["score"])
        doc_terms = extract_bilingual_terms(cand["text"])
        d_words = doc_terms["words"]
        d_glossary_en = doc_terms["glossary_en"]
        d_grams = doc_terms["prefix_grams_by_token"]

        exact_hits = len(q_words & d_words)
        glossary_hits = len(
            (q_glossary_en & d_words)
            | (d_glossary_en & q_words)
            | (q_glossary_en & d_glossary_en)
        )
        char4_tokens_matched, char4_coverage = _token_char4_overlap(
            q_grams,
            d_grams,
            min_token_gram_ratio=cfg["min_token_gram_ratio"],
        )

        lexical_pass = (
            dense_score >= cfg["min_cosine"]
            and (
                exact_hits >= 1
                or glossary_hits >= 1
                or (
                    char4_tokens_matched >= cfg["min_distinct_query_tokens"]
                    and char4_coverage >= cfg["min_char4_coverage"]
                )
            )
        )
        # Dense-only margin override requires >= 3 eligible candidates so
        # background median is meaningful and cannot trigger on a 1-doc toy set.
        dense_margin_pass = len(eligible) >= 3 and dense_score >= dense_threshold

        if not (lexical_pass or dense_margin_pass):
            continue

        combined = round(
            dense_score
            + 0.35 * exact_hits
            + 0.30 * glossary_hits
            + 0.40 * char4_coverage,
            6,
        )
        admitted.append({
            "doc_id": cand["doc_id"],
            "dense_score": round(dense_score, 6),
            "exact_hits": exact_hits,
            "glossary_hits": glossary_hits,
            "char4_tokens_matched": char4_tokens_matched,
            "char4_coverage": char4_coverage,
            "combined_score": combined,
            "gate": "lexical_and_dense" if lexical_pass else "dense_margin",
        })

    if not admitted:
        return _response(outcome="ABSTAIN", reason="no_evidence_match")

    admitted.sort(key=lambda row: (-row["combined_score"], -row["dense_score"], row["doc_id"]))
    selected = admitted[:cfg["top_k"]]
    return _response(
        outcome="CANDIDATES",
        reason=None,
        ranked_doc_ids=[row["doc_id"] for row in selected],
        diagnostics=selected,
    )
