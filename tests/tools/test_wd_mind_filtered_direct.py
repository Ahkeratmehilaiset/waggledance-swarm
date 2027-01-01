# SPDX-License-Identifier: BUSL-1.1
"""Synthetic checks for filtered-direct identifier comparison.

Runtime drops a row when the identifier remains after format characters are
removed and whitespace is collapsed. These cases use invented tokens only.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_mind_content_query_readonly as reader
from tools import wd_mind_filtered_direct as direct


_RECALL = (
    "token on validi",
    "mittaus kesti 12 µs ja valmistui",
    "tiedosto wd_mind_filtered_direct.py pysyi",
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "emoji ok \U0001f41d",
)


def _runtime_hit(term: str, row: str) -> bool:
    policy = reader.IdentifierPolicy((reader._normalize_identifier(term),))
    return policy.contains(reader._normalize(row, 10000))


def test_obscured_identifier_in_row_text_matches_runtime_and_is_refused():
    cases = (
        ("acct-7741", "prefix acct-\u200b7741 suffix"),
        ("acct7741", "prefix acct\u00ad7741 suffix"),
        ("acct 7741", "prefix acct\t7741 suffix"),
        ("acct 7741", "prefix acct  7741 suffix"),
        ("acct-\u200b7741", "prefix acct-7741 suffix"),
    )
    for term, row in cases:
        assert _runtime_hit(term, row) is True
        assert direct.screen_text(row, identifier_terms=frozenset({term})) == (
            False,
            "pii_identifier",
        )


def test_identifier_fold_does_not_join_distinct_tokens_or_drop_technical_text():
    assert direct.screen_text(
        "prefix acct 7741 suffix",
        identifier_terms=frozenset({"acct7741", "acct-7741"}),
    ) == (True, "ok")
    assert direct.screen_text(
        "prefix ACCT-7741 suffix",
        identifier_terms=frozenset({"acct-7741"}),
    ) == (False, "pii_identifier")
    assert direct.screen_text(
        "prefix \uFB01le-id suffix",
        identifier_terms=frozenset({"file-id"}),
    ) == (False, "pii_identifier")
    for row in _RECALL:
        assert _runtime_hit("acct-7741", row) is False
        assert direct.screen_text(row, identifier_terms=frozenset({"acct-7741"})) == (
            True,
            "ok",
        )


def test_marker_fold_matches_runtime_and_keeps_existing_exclusions():
    assert reader._normalize("keep  me", 10000) == "keep me"
    assert direct.screen_text(
        "keep me",
        extra_blocked_markers=frozenset({"keep  me"}),
    ) == (False, "blocked_marker")
    assert direct.screen_text(
        "keep\tme",
        extra_blocked_markers=frozenset({"keep me"}),
    ) == (False, "blocked_marker")
    assert direct.screen_text(
        "keepme",
        extra_blocked_markers=frozenset({"keep\u200bme"}),
    ) == (False, "blocked_marker")
    assert direct.screen_text(
        "prefix keep me suffix",
        extra_blocked_markers=frozenset({"keep me"}),
    ) == (False, "blocked_marker")
    assert direct.screen_text("see hel\u200bdout now") == (False, "sealed_marker")
    assert direct.screen_text("see held out now") == (True, "ok")
    assert reader._normalize("see held out now", 10000).lower().find("heldout") < 0
    assert direct.screen_text("salasana: keksitty")[0] is False
    assert direct.screen_text("the heldout note stays out") == (False, "sealed_marker")
    assert direct.screen_text("write me at person@example.com") == (False, "pii_email")

    obscured = "acct-\u200b7741"
    plain = "acct-7741"
    obscured_hash = direct.build_default_five_builder_policy(
        identifier_terms=(obscured,)
    ).policy_sha256()
    plain_hash = direct.build_default_five_builder_policy(
        identifier_terms=(plain,)
    ).policy_sha256()
    assert obscured_hash != plain_hash
    stored = hashlib.sha256(
        json.dumps([obscured.casefold()], ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    assert obscured.casefold() != plain.casefold()
    assert stored != hashlib.sha256(
        json.dumps([plain.casefold()], ensure_ascii=False).encode("utf-8")
    ).hexdigest()
