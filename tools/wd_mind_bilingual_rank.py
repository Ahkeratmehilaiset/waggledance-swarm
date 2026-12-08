#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Optional, offline-only bilingual ranking and abstention arm for Mind replay.

This module is pure stdlib Python and strictly offline:
- Operates only on caller-supplied plain data (already-screened, decoded
  synthetic passages, precomputed similarity scores, and optional frozen-corpus
  document-frequency statistics).
- Never mutates or weakens production Mind screens
  (``tools/wd_mind_content_query_readonly.py``), never wires itself into live
  Mind runtime paths, never reads credentials or files, and never invokes any
  model, translation provider, or subprocess.
- Strictly separates five outcomes:
  ``CANDIDATES`` | ``ABSTAIN`` | ``NO_ANSWER`` | ``UNMEASURED`` | ``REFUSED``.
- Preserves ``superseded`` rows by default (passing ``superseded`` through in
  ``diagnostics``) so prior-state questions retain eligible evidence and the
  downstream scorer/provenance checker decides staleness.
- Always emits ``execution_allowed: False``, ``authority: "none"``,
  ``calibration_status: "uncalibrated_placeholder_deferred"``, and a
  deterministic ``tuning_sha256`` over the active config and vocabulary tables,
  and never echoes raw passage or query text inside ``diagnostics`` or
  ``reason``.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

SCHEMA = "wd.mind-bilingual-rank-result.v1"
TUNING_SCHEMA = "wd.mind-bilingual-rank-tuning.v1"
ARM_NAME = "optional_bilingual_v2"
CALIBRATION_STATUS = "uncalibrated_placeholder_deferred"

MAX_QUERY_CHARS = 512
MAX_TEXT_CHARS = 4096
MAX_DOC_ID_CHARS = 256
MAX_CANDIDATES = 10_000
MAX_CORPUS_DF_TERMS = 200_000
MAX_CORPUS_DOC_COUNT = 10_000_000
MAX_TERM_CHARS = 128

# Default generic bound-reply line (mirrors tools/wd_mind_full_runtime.py).
GENERIC_REPLY_TEXT = "Task result supplied; see validation scope and evidence."

# Matches tools/wd_mind_content_query_readonly.py::_Q4_TOKEN.
_TOKEN_RE = re.compile(r"[^\W_]{2,}", re.UNICODE)

# Restrict doc_id to opaque identifier characters so free text cannot be
# smuggled into diagnostics; callers may additionally require strict 64-hex
# source_event_sha256 via config["require_sha256_doc_id"] = True.
_DOC_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,256}\Z")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")

# High-frequency EN/FI function words and generic modifiers excluded from
# standalone lexical evidence so out-of-corpus queries cannot bypass ABSTAIN on
# common glue words such as "new", "uuden", "on", or "ja".
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "has", "have", "had", "not", "but", "into", "about", "what", "which", "when",
    "how", "where", "who", "can", "will", "all", "any", "its", "our", "your",
    "new", "old", "more", "most", "also", "just", "very", "been", "being",
    "does", "did", "done", "make", "made", "use", "used", "using", "same",
    "other", "each", "such", "only", "then", "than", "them", "they", "their",
    "there", "these", "those", "here", "some", "many", "much", "every", "both",
    "after", "before", "under", "over", "between", "within", "without", "through",
    "should", "would", "could", "must", "may", "might", "need", "want", "get",
    "got", "set", "put", "see", "look", "find", "keep", "take", "give", "come",
    "work", "time", "case", "part", "item", "line", "data", "text", "info",
    "note", "list", "name", "type", "kind", "form", "way", "day", "now", "still",
    "already", "never", "always", "again", "yet", "too", "well", "good", "bad",
    "first", "last", "next", "high", "low", "big", "small", "long", "short",
    "open", "close", "start", "end", "yes", "no", "ok", "true", "false", "none",
    "null",
    "ja", "on", "ei", "tai", "kun", "se", "ne", "onko", "mikä", "mitä", "missä",
    "milloin", "miten", "kuka", "että", "joka", "jotka", "sekä", "myös", "vain",
    "ole", "oli", "ovat", "oleva", "sen", "niin", "nyt", "jos", "kuin", "koko",
    "uusi", "uuden", "uudet", "uutta", "uusia", "uudesta", "uuteen", "uudessa",
    "vanha", "vanhan", "vanhat", "tämä", "tämän", "tässä", "tästä", "tähän",
    "tuo", "tuon", "nämä", "näiden", "nuo", "hän", "hänen", "me", "meidän",
    "te", "he", "heidän", "oma", "oman", "kaikki", "kaikkien", "joku", "jonkun",
    "mikään", "mitään", "jokin", "muu", "muut", "muiden", "itse", "vielä", "jo",
    "aina", "koskaan", "täällä", "siellä", "missään", "sitten", "ennen",
    "jälkeen", "kanssa", "ilman", "kautta", "mukaan", "vuoksi", "varten",
    "paljon", "vähän", "hyvin", "lisää", "enemmän", "sama", "saman", "eri",
})

# High-frequency bridge/workflow vocabulary that must NEVER admit a candidate
# on a single lexical or glossary hit when frozen-corpus DF does not prove the
# term is rare (prevents single-hit false positives on words like "pass",
# "head", "lane", "status", "log", "error", "decision").
_GENERIC_BRIDGE_TERMS = frozenset({
    "pass", "reject", "lane", "status", "log", "error", "decision", "review",
    "bridge", "plan", "query", "merge", "branch", "block", "head", "task",
    "run", "test", "check", "update", "fix", "build", "change", "file", "code",
    "result", "report", "event", "message", "reply", "request", "claim",
    "scope", "agent", "worker", "lead", "mind", "monitor",
})

# Strictly unambiguous FI -> EN WaggleDance Bridge domain mappings.
# Polysemous entries are intentionally omitted:
# - "tarkistu*" collides across "tarkistussumma" (checksum) vs "tarkistuksessa" (review).
# - "tilaa" collides across "to order" / "space" vs "status".
_FI_EXACT_TO_EN: dict[str, str] = {
    "tila": "status",
    "tilan": "status",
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

# Uncalibrated placeholder defaults. Real calibration is intentionally deferred
# until an independent dev set exists; before v2 questions are authored, the
# chosen config + vocabulary tables are frozen via frozen_tuning_fingerprint().
DEFAULT_CONFIG: dict[str, Any] = {
    "top_k": 3,
    "min_cosine": 0.55,
    "dense_abs_floor": 0.84,
    "dense_margin_over_median": 0.04,
    "min_char4_coverage": 0.25,
    "min_distinct_query_tokens": 2,
    "min_token_gram_ratio": 0.50,
    "max_single_hit_df_ratio": 0.01,
    "max_batch_single_hit_df_ratio": 0.50,
    "max_multi_hit_df_ratio": 0.25,
    "min_multi_hits": 2,
    "weight_exact": 0.45,
    "weight_glossary": 0.35,
    "weight_char4": 0.40,
    "preserve_superseded": True,
    "require_sha256_doc_id": False,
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


def _validate_range_float(value: Any, low: float, high: float) -> float | None:
    if not _is_finite_number(value):
        return None
    if not (low <= value <= high):
        return None
    return float(value)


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
    min_multi_hits = merged["min_multi_hits"]
    if type(min_multi_hits) is not int or not (2 <= min_multi_hits <= 10):
        return None

    preserve_superseded = merged["preserve_superseded"]
    if type(preserve_superseded) is not bool:
        return None
    require_sha256 = merged["require_sha256_doc_id"]
    if type(require_sha256) is not bool:
        return None

    min_cosine = _validate_range_float(merged["min_cosine"], -1.0, 1.0)
    dense_abs_floor = _validate_range_float(merged["dense_abs_floor"], -1.0, 1.0)
    dense_margin = _validate_range_float(merged["dense_margin_over_median"], 0.0, 2.0)
    min_char4_cov = _validate_range_float(merged["min_char4_coverage"], 0.0, 1.0)
    min_tok_ratio = _validate_range_float(merged["min_token_gram_ratio"], 0.0, 1.0)
    max_single_df = _validate_range_float(merged["max_single_hit_df_ratio"], 0.0, 1.0)
    max_batch_single_df = _validate_range_float(merged["max_batch_single_hit_df_ratio"], 0.0, 1.0)
    max_multi_df = _validate_range_float(merged["max_multi_hit_df_ratio"], 0.0, 1.0)
    weight_exact = _validate_range_float(merged["weight_exact"], 0.0, 5.0)
    weight_glossary = _validate_range_float(merged["weight_glossary"], 0.0, 5.0)
    weight_char4 = _validate_range_float(merged["weight_char4"], 0.0, 5.0)

    if None in (
        min_cosine,
        dense_abs_floor,
        dense_margin,
        min_char4_cov,
        min_tok_ratio,
        max_single_df,
        max_batch_single_df,
        max_multi_df,
        weight_exact,
        weight_glossary,
        weight_char4,
    ):
        return None

    return {
        "top_k": top_k,
        "min_cosine": min_cosine,
        "dense_abs_floor": dense_abs_floor,
        "dense_margin_over_median": dense_margin,
        "min_char4_coverage": min_char4_cov,
        "min_distinct_query_tokens": min_distinct,
        "min_token_gram_ratio": min_tok_ratio,
        "max_single_hit_df_ratio": max_single_df,
        "max_batch_single_hit_df_ratio": max_batch_single_df,
        "max_multi_hit_df_ratio": max_multi_df,
        "min_multi_hits": min_multi_hits,
        "weight_exact": weight_exact,
        "weight_glossary": weight_glossary,
        "weight_char4": weight_char4,
        "preserve_superseded": preserve_superseded,
        "require_sha256_doc_id": require_sha256,
    }


def _compute_tuning_sha256(validated_cfg: dict[str, Any]) -> str:
    payload = {
        "schema": TUNING_SCHEMA,
        "arm": ARM_NAME,
        "calibration_status": CALIBRATION_STATUS,
        "config": validated_cfg,
        "stopwords": sorted(_STOPWORDS),
        "generic_bridge_terms": sorted(_GENERIC_BRIDGE_TERMS),
        "fi_exact_to_en": sorted(_FI_EXACT_TO_EN.items()),
        "fi_stem_to_en": list(_FI_STEM_TO_EN),
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def frozen_tuning_fingerprint(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a canonical, hash-pinned snapshot of active tuning & vocabulary tables.

    Used to freeze thresholds, weights, stopwords, and glossary mappings before
    independent v2 evaluation questions are authored.
    """
    cfg = _validate_config(config)
    if cfg is None:
        raise ValueError("invalid_config")
    return {
        "schema": TUNING_SCHEMA,
        "arm": ARM_NAME,
        "calibration_status": CALIBRATION_STATUS,
        "tuning_sha256": _compute_tuning_sha256(cfg),
        "config": cfg,
    }


def _response(
    *,
    outcome: str,
    reason: str | None,
    tuning_sha256: str | None,
    ranked_doc_ids: list[str] | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "arm": ARM_NAME,
        "calibration_status": CALIBRATION_STATUS,
        "tuning_sha256": tuning_sha256,
        "outcome": outcome,
        "reason": reason,
        "ranked_doc_ids": list(ranked_doc_ids or []),
        "diagnostics": list(diagnostics or []),
        "execution_allowed": False,
        "authority": "none",
    }


def _validate_corpus_stats(
    corpus_term_df: Any,
    corpus_doc_count: Any,
) -> tuple[bool, dict[str, int] | None, int | None]:
    if corpus_term_df is None and corpus_doc_count is None:
        return True, None, None
    if corpus_term_df is None or corpus_doc_count is None:
        return False, None, None
    if type(corpus_doc_count) is not int or not (1 <= corpus_doc_count <= MAX_CORPUS_DOC_COUNT):
        return False, None, None
    if type(corpus_term_df) is not dict or len(corpus_term_df) > MAX_CORPUS_DF_TERMS:
        return False, None, None
    cleaned: dict[str, int] = {}
    for term, count in corpus_term_df.items():
        if (
            type(term) is not str
            or not term.strip()
            or len(term) > MAX_TERM_CHARS
            or "\x00" in term
        ):
            return False, None, None
        if type(count) is not int or not (0 <= count <= corpus_doc_count):
            return False, None, None
        norm = term.lower()
        # Keep the larger DF if caller passed distinct cases of the same term.
        prev = cleaned.get(norm)
        cleaned[norm] = count if prev is None else max(prev, count)
    return True, cleaned, corpus_doc_count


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
) -> tuple[dict[str, str], float]:
    """Map each matching query token to its best document token and report coverage."""
    if not query_grams_by_token or not doc_grams_by_token:
        return {}, 0.0
    # Break equal overlaps consistently across processes and input order.
    doc_tokens = sorted(doc_grams_by_token.items())
    matched_tokens: dict[str, str] = {}
    total_ratio = 0.0
    for q_tok, q_grams in query_grams_by_token.items():
        best_ratio = 0.0
        best_token = None
        for d_tok, d_grams in doc_tokens:
            common = len(q_grams & d_grams)
            if common:
                # Normalize by the shorter prefix-gram set so a short nominative
                # stem (e.g. "asetus") matches its longer inflected form ("asetukset").
                ratio = common / min(len(q_grams), len(d_grams))
                if ratio > best_ratio or (ratio == best_ratio and d_tok == q_tok):
                    best_ratio = ratio
                    best_token = d_tok
        if best_token is not None and best_ratio >= min_token_gram_ratio:
            matched_tokens[q_tok] = best_token
            total_ratio += best_ratio
    coverage = total_ratio / len(query_grams_by_token)
    return matched_tokens, round(coverage, 6)


def rank_bilingual_candidates(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
    corpus_term_df: dict[str, int] | None = None,
    corpus_doc_count: int | None = None,
) -> dict[str, Any]:
    """Rank pre-screened candidates or return ABSTAIN/NO_ANSWER/UNMEASURED/REFUSED.

    Pure-data offline arm. Never reads files or models, never weakens screens,
    preserves superseded rows by default for prior-state questions, and never
    echoes raw query or passage text in diagnostics or reasons.
    """
    cfg = _validate_config(config)
    if cfg is None:
        return _response(outcome="REFUSED", reason="invalid_config", tuning_sha256=None)

    tuning_sha256 = _compute_tuning_sha256(cfg)

    if type(query) is not str or "\x00" in query:
        return _response(outcome="REFUSED", reason="invalid_query", tuning_sha256=tuning_sha256)
    if not query.strip():
        return _response(outcome="REFUSED", reason="empty_query", tuning_sha256=tuning_sha256)
    if len(query) > MAX_QUERY_CHARS:
        return _response(outcome="REFUSED", reason="query_too_long", tuning_sha256=tuning_sha256)

    stats_ok, clean_corpus_df, clean_corpus_n = _validate_corpus_stats(
        corpus_term_df,
        corpus_doc_count,
    )
    if not stats_ok:
        return _response(
            outcome="REFUSED",
            reason="invalid_corpus_stats",
            tuning_sha256=tuning_sha256,
        )

    if type(candidates) is not list:
        return _response(
            outcome="REFUSED",
            reason="invalid_candidates",
            tuning_sha256=tuning_sha256,
        )
    if len(candidates) > MAX_CANDIDATES:
        return _response(
            outcome="REFUSED",
            reason="too_many_candidates",
            tuning_sha256=tuning_sha256,
        )

    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for item in candidates:
        if type(item) is not dict:
            return _response(
                outcome="REFUSED",
                reason="invalid_candidate_object",
                tuning_sha256=tuning_sha256,
            )
        if any(key not in _ALLOWED_CANDIDATE_KEYS for key in item):
            return _response(
                outcome="REFUSED",
                reason="unknown_candidate_field",
                tuning_sha256=tuning_sha256,
            )

        doc_id = item.get("doc_id")
        if (
            type(doc_id) is not str
            or len(doc_id) > MAX_DOC_ID_CHARS
            or "\x00" in doc_id
            or _DOC_ID_RE.fullmatch(doc_id) is None
            or (cfg["require_sha256_doc_id"] and _SHA256_HEX_RE.fullmatch(doc_id) is None)
        ):
            return _response(
                outcome="REFUSED",
                reason="invalid_doc_id",
                tuning_sha256=tuning_sha256,
            )
        if doc_id in seen_ids:
            return _response(
                outcome="REFUSED",
                reason="duplicate_doc_id",
                tuning_sha256=tuning_sha256,
            )
        seen_ids.add(doc_id)

        text = item.get("text")
        if type(text) is not str or len(text) > MAX_TEXT_CHARS or "\x00" in text:
            return _response(
                outcome="REFUSED",
                reason="invalid_candidate_text",
                tuning_sha256=tuning_sha256,
            )

        superseded = item.get("superseded", False)
        if type(superseded) is not bool:
            return _response(
                outcome="REFUSED",
                reason="invalid_superseded_flag",
                tuning_sha256=tuning_sha256,
            )

        is_generic_flag = item.get("is_generic_reply", False)
        if type(is_generic_flag) is not bool:
            return _response(
                outcome="REFUSED",
                reason="invalid_generic_flag",
                tuning_sha256=tuning_sha256,
            )

        time_utc = item.get("time_utc")
        if time_utc is not None and (
            type(time_utc) is not str or "\x00" in time_utc or len(time_utc) > 64
        ):
            return _response(
                outcome="REFUSED",
                reason="invalid_time_utc",
                tuning_sha256=tuning_sha256,
            )

        raw_score = item.get("score")
        if raw_score is None:
            score_val = None
        else:
            score_val = _validate_range_float(raw_score, -1.0, 1.0)
            if score_val is None:
                return _response(
                    outcome="REFUSED",
                    reason="invalid_score",
                    tuning_sha256=tuning_sha256,
                )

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

    # Separate empty upstream response (NO_ANSWER) from evaluated ABSTAIN.
    if not validated:
        return _response(
            outcome="NO_ANSWER",
            reason="no_upstream_candidates",
            tuning_sha256=tuning_sha256,
        )

    # Check missing vector scores across the WHOLE input BEFORE filtering so
    # an unscored candidate set always reports UNMEASURED rather than ABSTAIN.
    if any(c["score"] is None for c in validated):
        all_missing = all(c["score"] is None for c in validated)
        return _response(
            outcome="UNMEASURED",
            reason="vector_scores_unavailable" if all_missing else "partial_vector_scores_unavailable",
            tuning_sha256=tuning_sha256,
        )

    # Filter out empty/whitespace-only passages and generic bound-reply lines
    # before computing eligible counts or median cosine. Superseded rows stay
    # eligible by default (preserve_superseded=True) for prior-state questions.
    eligible = [
        c for c in validated
        if not c["is_empty"]
        and not c["is_generic"]
        and (cfg["preserve_superseded"] or not c["superseded"])
    ]
    if not eligible:
        return _response(
            outcome="ABSTAIN",
            reason="no_eligible_candidates",
            tuning_sha256=tuning_sha256,
        )

    query_terms = extract_bilingual_terms(query)
    q_words = query_terms["words"]
    q_glossary_en = query_terms["glossary_en"]
    q_grams = query_terms["prefix_grams_by_token"]

    extracted_docs: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (cand, extract_bilingual_terms(cand["text"])) for cand in eligible
    ]

    use_corpus_df = clean_corpus_df is not None and clean_corpus_n is not None
    if use_corpus_df:
        assert clean_corpus_df is not None and clean_corpus_n is not None
        df_table = clean_corpus_df
        n_docs = clean_corpus_n
    else:
        batch_df: dict[str, int] = {}
        for _, doc_terms in extracted_docs:
            for term in doc_terms["words"] | doc_terms["glossary_en"]:
                batch_df[term] = batch_df.get(term, 0) + 1
        df_table = batch_df
        n_docs = len(eligible)

    def _df(term: str) -> int:
        return df_table.get(term, 0)

    def _df_ratio(term: str) -> float:
        return _df(term) / n_docs

    def _term_idf(term: str) -> float:
        # Squared normalized IDF cleanly favors a single rare decisive term
        # over several high-frequency common terms.
        n_eff = n_docs if (use_corpus_df or n_docs >= 3) else 3
        clamped_df = min(_df(term), n_eff)
        norm = math.log((n_eff + 1.0) / (clamped_df + 1.0)) / math.log(n_eff + 1.0)
        weight = norm * norm
        if not use_corpus_df and term in _GENERIC_BRIDGE_TERMS:
            weight *= 0.15
        return weight

    def _is_rare_term(term: str) -> bool:
        if use_corpus_df:
            return _df_ratio(term) <= cfg["max_single_hit_df_ratio"]
        if term in _GENERIC_BRIDGE_TERMS:
            return False
        if n_docs == 1:
            return True
        if n_docs <= 3:
            return _df(term) == 1
        return _df(term) < n_docs and _df_ratio(term) <= cfg["max_batch_single_hit_df_ratio"]

    def _is_non_ubiquitous(term: str) -> bool:
        if use_corpus_df:
            return _df_ratio(term) <= cfg["max_multi_hit_df_ratio"]
        if term in _GENERIC_BRIDGE_TERMS:
            return (
                n_docs >= 4
                and _df(term) < n_docs
                and _df_ratio(term) <= cfg["max_multi_hit_df_ratio"]
            )
        # In batch-only mode without frozen corpus DF, a tiny top-K batch can
        # legitimately contain multiple on-topic hits sharing 2+ specific
        # non-generic domain terms (e.g. "quota" + "reset"); single-term
        # admission is still blocked by _is_rare_term above.
        return True

    dense_scores = [float(c["score"]) for c in eligible]
    median_cosine = _median(dense_scores)
    dense_threshold = max(
        cfg["dense_abs_floor"],
        median_cosine + cfg["dense_margin_over_median"],
    )

    admitted: list[dict[str, Any]] = []
    for cand, doc_terms in extracted_docs:
        dense_score = float(cand["score"])
        d_words = doc_terms["words"]
        d_glossary_en = doc_terms["glossary_en"]
        d_grams = doc_terms["prefix_grams_by_token"]

        exact_terms = q_words & d_words
        glossary_terms = (
            (q_glossary_en & d_words)
            | (d_glossary_en & q_words)
            | (q_glossary_en & d_glossary_en)
        )
        matched_concepts = exact_terms | glossary_terms

        rare_exact_hits = sum(1 for term in exact_terms if _is_rare_term(term))
        rare_glossary_hits = sum(1 for term in glossary_terms if _is_rare_term(term))
        non_ubiquitous_hits = sum(1 for term in matched_concepts if _is_non_ubiquitous(term))

        matched_char4_tokens, char4_coverage = _token_char4_overlap(
            q_grams,
            d_grams,
            min_token_gram_ratio=cfg["min_token_gram_ratio"],
        )
        # Two spellings matched to a single document term supply one concept.
        char4_non_ubiquitous_terms = {
            doc_token for query_token, doc_token in matched_char4_tokens.items()
            if _is_non_ubiquitous(query_token) and _is_non_ubiquitous(doc_token)
        }

        lexical_pass = (
            dense_score >= cfg["min_cosine"]
            and (
                rare_exact_hits >= 1
                or rare_glossary_hits >= 1
                or non_ubiquitous_hits >= cfg["min_multi_hits"]
                or (
                    len(char4_non_ubiquitous_terms) >= cfg["min_distinct_query_tokens"]
                    and char4_coverage >= cfg["min_char4_coverage"]
                )
            )
        )
        # Dense-only margin override requires >= 3 eligible candidates so
        # background median is meaningful and cannot trigger on a 1-2 doc set.
        dense_margin_pass = len(eligible) >= 3 and dense_score >= dense_threshold

        if not (lexical_pass or dense_margin_pass):
            continue

        exact_idf = sum(_term_idf(term) for term in exact_terms)
        glossary_idf = sum(_term_idf(term) for term in (glossary_terms - exact_terms))
        combined = round(
            dense_score
            + cfg["weight_exact"] * exact_idf
            + cfg["weight_glossary"] * glossary_idf
            + cfg["weight_char4"] * char4_coverage,
            6,
        )
        admitted.append({
            "doc_id": cand["doc_id"],
            "superseded": cand["superseded"],
            "dense_score": round(dense_score, 6),
            "exact_hits": len(exact_terms),
            "rare_exact_hits": rare_exact_hits,
            "glossary_hits": len(glossary_terms),
            "rare_glossary_hits": rare_glossary_hits,
            "exact_idf": round(exact_idf, 6),
            "glossary_idf": round(glossary_idf, 6),
            "char4_tokens_matched": len(matched_char4_tokens),
            "char4_coverage": char4_coverage,
            "combined_score": combined,
            "gate": "lexical_and_dense" if lexical_pass else "dense_margin",
        })

    if not admitted:
        return _response(
            outcome="ABSTAIN",
            reason="no_evidence_match",
            tuning_sha256=tuning_sha256,
        )

    admitted.sort(
        key=lambda row: (
            -row["combined_score"],
            -row["dense_score"],
            row["superseded"],
            row["doc_id"],
        )
    )
    selected = admitted[:cfg["top_k"]]
    return _response(
        outcome="CANDIDATES",
        reason=None,
        tuning_sha256=tuning_sha256,
        ranked_doc_ids=[row["doc_id"] for row in selected],
        diagnostics=selected,
    )
