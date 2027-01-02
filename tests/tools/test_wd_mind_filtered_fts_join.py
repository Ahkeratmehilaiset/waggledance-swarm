# SPDX-License-Identifier: BUSL-1.1
"""Synthetic integration tests joining ``tools/wd_mind_fts_candidates.py`` and
``tools/wd_mind_filtered_direct.py``.

Both product modules are imported directly. All tests use temporary synthetic
screened fixtures only (never live bridge logs), an independently computed
caller ``SourceAnchor``, and a deterministic trusted UTC ``reference_time_utc``.
No raw search fallback is permitted.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_mind_filtered_direct as direct
from tools import wd_mind_fts_candidates as fts


_REF_TIME = "2026-12-30T12:10:00Z"
_LANE = "gemini-build-1"
_SCOPE = "builders_shared"
_V1_KEYS = frozenset(
    {
        "schema",
        "authority",
        "source_identity",
        "generation",
        "indexed_end_offset",
        "policy_sha256",
        "index_state",
        "candidates",
    }
)
_HIT_KEYS = frozenset({"source_offset", "source_length", "source_event_sha256", "verification"})
_DEFAULT_READER_PERMISSIONS: dict[str, tuple[str, ...]] = {
    lane: ("own", "builders_shared")
    for lane in (*sorted(direct.BUILDER_SOURCE_ALLOWLIST), "claude-rco-1", "claude-rco-2")
}

_PREINDEX_ELIGIBLE_CASES: tuple[tuple[str, dict], ...] = (
    (
        "quartz_preindex_ok_fable.py",
        dict(
            agent="fable-5",
            ts_utc="2026-12-30T12:00:00Z",
            message="quartz_preindex_ok_fable.py käsittelyaika 42 µs, token on validi",
        ),
    ),
    (
        "quartz_preindex_ok_gemini.py",
        dict(
            agent="gemini-build-1",
            ts_utc="2026-12-30T12:09:00Z",  # exact 60s boundary before _REF_TIME
            message="quartz_preindex_ok_gemini.py synkronointi valmis",
        ),
    ),
)

_PREINDEX_EXCLUDED_CASES: tuple[tuple[str, dict, str | None], ...] = (
    ("canary_nonbuilder_excl.py", dict(agent="external-bot", message="canary_nonbuilder_excl.py unknown author"), None),
    ("canary_rco_author_excl.py", dict(agent="claude-rco-1", message="canary_rco_author_excl.py rco author"), None),
    ("canary_rco_route_excl.py", dict(agent="codex-lead-1", to="claude-rco-2", message="canary_rco_route_excl.py routed"), None),
    ("canary_rco_verdict_excl.py", dict(agent="codex-tools-1", status="rco_pass", message="canary_rco_verdict_excl.py verdict"), None),
    ("canary_policy_removed_excl.py", dict(agent="grok-build-1", message="canary_policy_removed_excl.py removed"), "policy_removed"),
    ("canary_prefix_withdrawn_excl.py", dict(agent="codex-lead-1", message="canary_prefix_withdrawn_excl.py prefix"), "prefix_withdrawn"),
    ("canary_tail_withdrawn_excl.py", dict(agent="fable-5", message="canary_tail_withdrawn_excl.py tail"), "tail_withdrawn"),
    ("canary_quarantined_task_excl.py", dict(agent="gemini-build-1", task_id="syn-preidx-q", message="canary_quarantined_task_excl.py task"), None),
    ("canary_quarantined_status_excl.py", dict(agent="codex-tools-1", status="quarantined", message="canary_quarantined_status_excl.py status"), None),
    ("canary_too_young_59s_excl.py", dict(agent="codex-lead-1", ts_utc="2026-12-30T12:09:01Z", message="canary_too_young_59s_excl.py 59s"), None),
    ("canary_future_ts_excl.py", dict(agent="gemini-build-1", ts_utc="2026-12-30T12:10:01Z", message="canary_future_ts_excl.py future"), None),
    ("canary_secret_excl.py", dict(agent="codex-lead-1", message="canary_secret_excl.py api_key=sk-live1234567890abcdef"), None),
    ("canary_pii_email_excl.py", dict(agent="grok-build-1", message="canary_pii_email_excl.py contact person@example.com"), None),
    ("canary_sealed_excl.py", dict(agent="fable-5", message="canary_sealed_excl.py heldout dataset"), None),
)

_PREINDEX_FORBIDDEN_RAW_BYTES = (b"sk-live1234567890abcdef", b"person@example.com")

_FORMAT_MUTATION_SQL: dict[str, tuple[str, ...]] = {
    "explicit_legacy_marker_no_table": (
        "UPDATE meta SET internal_format_version = 'fts5_only_v1'",
        "DROP TABLE exact_token",
    ),
    "explicit_legacy_marker_with_table": ("UPDATE meta SET internal_format_version = 'fts5_only_v1'",),
    "pre_normalization_marker": ("UPDATE meta SET internal_format_version = 'exact_tier_v1'",),
    "missing_exact_token_table": ("DROP TABLE exact_token",),
    "bad_exact_token_schema": (
        "DROP TABLE exact_token",
        "CREATE TABLE exact_token (term TEXT NOT NULL, source_row INTEGER NOT NULL)",
    ),
    "duplicate_meta_row": (
        "INSERT INTO meta SELECT source_identity, generation, indexed_end,"
        " policy_sha256, boundary_sha256, schema_name, internal_format_version FROM meta",
    ),
}


def _make_event(
    *,
    agent: str = "codex-lead-1",
    event_type: str = "message",
    message: str = "synthetic screened builder event",
    ts_utc: str = "2026-12-30T12:00:00Z",
    to: str = "codex-tools-1",
    task_id: str = "syn-join-1",
    status: str = "info",
    role: str = "builder",
    payload: dict | None = None,
) -> dict:
    return {
        "ts_utc": ts_utc,
        "agent": agent,
        "type": event_type,
        "task_id": task_id,
        "status": status,
        "to": to,
        "role": role,
        "message": message,
        "payload": payload if payload is not None else {},
    }


def _independent_event_sha256(event: dict) -> str:
    """Compute canonical UTF-8 sorted-key JSON SHA-256 independently via stdlib."""
    raw = json.dumps(
        event, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _write_log(path: Path, events: list[dict]) -> list[dict]:
    """Write synthetic JSONL and return per-row offset, length, independent sha256, and text."""
    records: list[dict] = []
    offset = 0
    chunks: list[bytes] = []
    for event in events:
        raw = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        chunks.append(raw)
        records.append(
            {
                "source_offset": offset,
                "source_length": len(raw),
                "source_event_sha256": _independent_event_sha256(event),
                "text": event["message"],
            }
        )
        offset += len(raw)
    path.write_bytes(b"".join(chunks))
    return records


def _screened_fts_rows(records: list[dict], indices: list[int] | None = None) -> list[dict]:
    chosen = records if indices is None else [records[i] for i in indices]
    return [
        {
            "screened": True,
            "source_offset": rec["source_offset"],
            "source_length": rec["source_length"],
            "text": rec["text"],
        }
        for rec in chosen
    ]


def _build_index(
    db_path: Path,
    anchor: direct.SourceAnchor,
    policy: direct.FilteredDirectPolicy,
    records: list[dict],
    indices: list[int] | None = None,
) -> None:
    fts.build(
        db_path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy.policy_sha256(),
        boundary_sha256=anchor.boundary_sha256,
        rows=_screened_fts_rows(records, indices),
    )


def _setup_join(
    tmp_path: Path,
    stem: str,
    events: list[dict],
    *,
    policy: direct.FilteredDirectPolicy | None = None,
    build: bool = True,
    indices: list[int] | None = None,
) -> tuple[Path, Path, list[dict], direct.SourceAnchor, direct.FilteredDirectPolicy]:
    log_path = tmp_path / f"syn_join_{stem}.jsonl"
    db_path = tmp_path / f"syn_join_{stem}.sqlite"
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(log_path, source_identity=f"syn-{stem}-id", generation=f"syn-{stem}-gen")
    active_policy = direct.build_default_five_builder_policy() if policy is None else policy
    if build:
        _build_index(db_path, anchor, active_policy, records, indices)
    return log_path, db_path, records, anchor, active_policy


def _query_index(
    db_path: Path,
    text: str,
    anchor: direct.SourceAnchor,
    policy: direct.FilteredDirectPolicy,
    *,
    log_end: int | None = None,
    boundary_sha256: str | None = None,
) -> dict:
    return fts.query(
        db_path,
        text,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy.policy_sha256(),
        log_end=anchor.boundary_offset if log_end is None else log_end,
        boundary_sha256=anchor.boundary_sha256 if boundary_sha256 is None else boundary_sha256,
    )


def _file_fingerprint(path: Path) -> tuple[str, int]:
    """Return (sha256, inode) to prove a file remained byte- and inode-unchanged."""
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_ino


def _assert_unchanged(fingerprints: dict[Path, tuple[str, int]]) -> None:
    """Every recorded file is still byte- and inode-identical."""
    for path, fingerprint in fingerprints.items():
        assert _file_fingerprint(path) == fingerprint


def _offsets(result: dict, key: str = "results") -> list[int]:
    """Source offsets of verified results, or of an envelope's candidates."""
    return [item["source_offset"] for item in result[key]]


def _v3_content_policy(
    *,
    removed_source_refs: tuple[str, ...] = (),
    quarantined_task_ids: tuple[str, ...] = (),
    reader_permissions: dict[str, tuple[str, ...]] | None = None,
    lanes: tuple[str, ...] | None = None,
    types: tuple[str, ...] | None = None,
) -> direct.FilteredDirectPolicy:
    """Build a FilteredDirectPolicy through the real wd.mind-content-policy.v3 JSON adapter."""
    doc = {
        "schema": direct.SCHEMA_CONTENT_POLICY_V3,
        "lanes": list(sorted(direct.BUILDER_SOURCE_ALLOWLIST) if lanes is None else lanes),
        "types": list(sorted(direct.ALLOWED_EVENT_TYPES) if types is None else types),
        "task_scope": direct.CONTENT_POLICY_V3_TASK_SCOPE,
        "removed_source_refs": list(removed_source_refs),
        "max_message_chars": direct.MAX_MESSAGE_CHARS,
        "max_chunk_chars": direct.CONTENT_POLICY_V3_MAX_CHUNK_CHARS,
    }
    return direct.filtered_direct_policy_from_content_v3(
        json.dumps(doc, ensure_ascii=False, separators=(",", ":")),
        reader_permissions=_DEFAULT_READER_PERMISSIONS if reader_permissions is None else reader_permissions,
        quarantined_task_ids=quarantined_task_ids,
    )


def _verify_envelope(
    log_path: Path,
    anchor: direct.SourceAnchor,
    policy: direct.FilteredDirectPolicy,
    envelope: dict,
    *,
    reader_lane: str = _LANE,
    reader_scope: str = _SCOPE,
    reference_time_utc: str = _REF_TIME,
    max_results: int = 3,
) -> dict:
    return direct.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane=reader_lane,
        reader_scope=reader_scope,
        candidate_envelope=envelope,
        reference_time_utc=reference_time_utc,
        max_results=max_results,
    )


def _search_direct(
    log_path: Path,
    query: str,
    anchor: direct.SourceAnchor,
    policy: direct.FilteredDirectPolicy,
    *,
    reader_lane: str = _LANE,
    reader_scope: str = _SCOPE,
    reference_time_utc: str = _REF_TIME,
    **extra: object,
) -> dict:
    return direct.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane=reader_lane,
        reader_scope=reader_scope,
        query=query,
        reference_time_utc=reference_time_utc,
        **extra,
    )


def _query_verified(
    db_path: Path,
    text: str,
    log_path: Path,
    anchor: object,
    policy: object,
    *,
    reader_lane: str = _LANE,
    reader_scope: str = _SCOPE,
    reference_time_utc: str = _REF_TIME,
    **extra: object,
) -> dict:
    return fts.query_verified(
        db_path,
        text,
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane=reader_lane,
        reader_scope=reader_scope,
        reference_time_utc=reference_time_utc,
        **extra,
    )


def _query_fresh_verified(
    index_dir: Path,
    text: str,
    log_path: Path,
    anchor: object,
    policy: object,
    *,
    reader_lane: str = _LANE,
    reader_scope: str = _SCOPE,
    reference_time_utc: str = _REF_TIME,
    **extra: object,
) -> dict:
    return fts.query_fresh_verified(
        index_dir,
        text,
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane=reader_lane,
        reader_scope=reader_scope,
        reference_time_utc=reference_time_utc,
        **extra,
    )


def _fresh_path(index_dir: Path, anchor: object, policy: object, *, reference_time_utc: str = _REF_TIME, **extra: object) -> Path:
    return fts.fresh_screened_index_path(
        index_dir, anchor=anchor, policy=policy, reference_time_utc=reference_time_utc, **extra
    )


def _build_fresh(
    index_dir: Path, log_path: Path, anchor: object, policy: object, *, reference_time_utc: str = _REF_TIME, **extra: object
) -> Path:
    return fts.build_fresh_screened(
        index_dir, source_path=log_path, anchor=anchor, policy=policy, reference_time_utc=reference_time_utc, **extra
    )


_ROUTE_LIMIT_KEYS = (
    "negative_basis",
    "max_results",
    "result_cap_reached",
    "more_matches",
    "candidate_scan",
)


def _without_route_limits(result: dict) -> dict:
    body = {key: value for key, value in result.items() if key != "mode"}
    coverage = dict(body["coverage"])
    for key in _ROUTE_LIMIT_KEYS:
        assert key in coverage
        coverage.pop(key)
    body["coverage"] = coverage
    return body


def _assert_route_limit_semantics(verified: dict, direct_res: dict) -> None:
    """State what each route's coverage says, including a negative and a capped list."""
    verified_limits = verified["coverage"]
    direct_limits = direct_res["coverage"]
    limit = verified_limits["max_results"]
    assert limit == direct_limits["max_results"]
    assert direct_limits["negative_basis"] == "FULL_COVERED_PREFIX_SCAN"
    assert direct_limits["candidate_scan"] == "NOT_APPLICABLE"
    assert direct_limits["result_cap_reached"] is (len(direct_res["results"]) >= limit)
    if len(direct_res["results"]) < limit:
        assert direct_limits["more_matches"] == "NO"
        assert direct_limits["result_cap_reached"] is False
    else:
        assert direct_limits["more_matches"] in {"YES", "NO"}
        assert direct_limits["result_cap_reached"] is True
    if direct_res["status"] == "NOT_FOUND":
        assert direct_res["results"] == []
        assert direct_limits["more_matches"] == "NO"
    assert verified_limits["negative_basis"] == "CANDIDATE_SET_ONLY"
    assert verified_limits["candidate_scan"] in {"COMPLETE", "INCOMPLETE"}
    assert verified_limits["result_cap_reached"] is (len(verified["results"]) >= limit)
    if verified_limits["candidate_scan"] == "COMPLETE" and len(verified["results"]) < limit:
        assert verified_limits["more_matches"] == "NONE_AMONG_CANDIDATES"
        assert verified_limits["result_cap_reached"] is False
    else:
        assert verified_limits["more_matches"] == "UNKNOWN"
    if verified["status"] == "NOT_FOUND":
        assert verified["results"] == []
        assert verified_limits["candidate_scan"] == "COMPLETE"
        assert verified_limits["more_matches"] == "NONE_AMONG_CANDIDATES"
    if len(verified["results"]) >= limit:
        assert verified_limits["result_cap_reached"] is True
        assert verified_limits["more_matches"] == "UNKNOWN"


def _assert_verified_matches_direct(verified: dict, direct_res: dict) -> None:
    assert verified["mode"] == "verified_candidates"
    assert direct_res["mode"] == "filtered_direct"
    assert _without_route_limits(verified) == _without_route_limits(direct_res)
    _assert_route_limit_semantics(verified, direct_res)
    assert verified["raw_fallback_used"] is False
    assert verified["rco_clearance_inferred"] is False
    assert verified["rco_events_excluded_by_policy"] is True
    assert all(set(h) == _HIT_KEYS for h in verified["results"])


def _assert_direct_refused(code: str, fn) -> None:
    with pytest.raises(direct.FilteredDirectRefused) as exc:
        fn()
    assert exc.value.code == code


def _assert_fts_refused(reason: str, fn) -> None:
    with pytest.raises(fts.Refused) as exc:
        fn()
    assert exc.value.reason == reason


def _table_contents(db_path: Path, match_terms: tuple[str, ...]) -> tuple[list[tuple[str, int]], dict[str, list[int]], list[tuple[int, int]]]:
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
        exact_rows = [
            (str(tok), int(row))
            for tok, row in db.execute(
                "SELECT token, source_row FROM exact_token ORDER BY token, source_row"
            ).fetchall()
        ]
        cand_hits = {
            term: [
                int(row[0])
                for row in db.execute(
                    "SELECT rowid FROM cand WHERE cand MATCH ? ORDER BY rowid",
                    ('"' + term.replace('"', '""') + '"',),
                ).fetchall()
            ]
            for term in match_terms
        }
        spans = [
            (int(off), int(length))
            for off, length in db.execute(
                "SELECT source_offset, source_length FROM spans ORDER BY source_offset"
            ).fetchall()
        ]
    return exact_rows, cand_hits, spans


def _build_preindex_fixture(
    tmp_path: Path,
    *,
    use_v3_policy: bool = False,
) -> tuple[Path, list[dict], direct.SourceAnchor, direct.FilteredDirectPolicy]:
    log_path = tmp_path / "syn_preindex_gate.jsonl"
    prefix_events = [_make_event(**kwargs) for _, kwargs in _PREINDEX_ELIGIBLE_CASES]
    tagged: dict[str, dict] = {}
    for _, kwargs, tag in _PREINDEX_EXCLUDED_CASES:
        event = _make_event(**kwargs)
        prefix_events.append(event)
        if tag is not None:
            tagged[tag] = event
            if tag == "prefix_withdrawn":
                prefix_events.append(
                    _make_event(
                        agent="codex-lead-1",
                        event_type="withdrawal",
                        message="revoke prefix row",
                        payload={"withdrawn_event_sha256": _independent_event_sha256(event)},
                    )
                )
    records = _write_log(log_path, prefix_events)
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-preidx-id", generation="syn-preidx-gen")

    tail_withdrawal = _make_event(
        agent="codex-lead-1",
        event_type="withdrawal",
        ts_utc="2026-12-30T12:09:30Z",
        message="revoke tail target",
        payload={"withdrawn_event_sha256": _independent_event_sha256(tagged["tail_withdrawn"])},
    )
    with log_path.open("ab") as fh:
        fh.write((json.dumps(tail_withdrawal, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))

    removed_refs = (_independent_event_sha256(tagged["policy_removed"]),)
    if use_v3_policy:
        policy = _v3_content_policy(removed_source_refs=removed_refs, quarantined_task_ids=("syn-preidx-q",))
    else:
        policy = direct.build_default_five_builder_policy(
            removed_source_refs=removed_refs,
            quarantined_task_ids=("syn-preidx-q",),
        )
    return log_path, records, anchor, policy


def test_fts_build_query_to_verify_candidates_five_builders_and_long_finnish_identifiers(tmp_path: Path) -> None:
    builder_cases = (
        ("codex-lead-1", "Lead updated wd_bridge_mind_session.py in 420 µs ✅", "wd_bridge_mind_session.py"),
        ("codex-tools-1", "Tools checked create_selected_row_resolver jatkuvuushälytys", "jatkuvuushälytys"),
        ("fable-5", "Fable verified tarkistussummavirhe token on validi", "tarkistussummavirhe"),
        ("gemini-build-1", "Gemini wrote wd_mind_filtered_direct.py peruslinja", "wd_mind_filtered_direct.py"),
        ("grok-build-1", "Grok built wd_mind_fts_candidates.py sivuindeksi", "wd_mind_fts_candidates.py"),
    )
    log_path, db_path, records, anchor, policy = _setup_join(
        tmp_path, "builders", [_make_event(agent=agent, message=msg) for agent, msg, _ in builder_cases]
    )

    for idx, (_, _, query_text) in enumerate(builder_cases):
        envelope = _query_index(db_path, query_text, anchor, policy)
        assert set(envelope) == _V1_KEYS
        assert envelope["schema"] == direct.SCHEMA_CANDIDATES
        assert envelope["authority"] == "none" and envelope["index_state"] == "READY"
        assert len(envelope["candidates"]) == 1 and set(envelope["candidates"][0]) == {"source_offset", "source_length"}

        verified = _verify_envelope(log_path, anchor, policy, envelope)
        assert verified["schema"] == direct.SCHEMA_RESULT and verified["mode"] == "verified_candidates"
        assert verified["authority"] == "none" and verified["raw_fallback_used"] is False
        assert verified["rco_clearance_inferred"] is False and verified["rco_events_excluded_by_policy"] is True
        assert verified["status"] == "FOUND" and len(verified["results"]) == 1
        hit = verified["results"][0]
        assert set(hit) == _HIT_KEYS
        assert hit["source_offset"] == records[idx]["source_offset"]
        assert hit["source_length"] == records[idx]["source_length"]
        assert hit["source_event_sha256"] == records[idx]["source_event_sha256"]
        assert hit["verification"] == "CANONICAL_ROW_VERIFIED"


def test_withdrawals_fts_delete_and_malicious_stale_offsets_blocked(tmp_path: Path) -> None:
    """Exercise FTS withdraw() across all 3 tables plus malicious envelopes on withdrawn rows."""
    keep_row = _make_event(agent="codex-lead-1", message="cobalt surviving builder notice")
    in_prefix_withdrawn = _make_event(agent="codex-tools-1", message="cobalt withdrawn inside prefix")
    fts_withdrawn_row = _make_event(agent="fable-5", message="cobalt withdrawn from fts and policy")
    prefix_revocation = _make_event(
        agent="codex-lead-1",
        status="decision",
        message="revoke second row inside prefix",
        payload={"removed_source_refs": [_independent_event_sha256(in_prefix_withdrawn)]},
    )
    policy = direct.build_default_five_builder_policy(
        removed_source_refs=(_independent_event_sha256(fts_withdrawn_row),)
    )
    log_path, db_path, records, anchor, policy = _setup_join(
        tmp_path,
        "withdraw",
        [keep_row, in_prefix_withdrawn, fts_withdrawn_row, prefix_revocation],
        policy=policy,
        indices=[0, 1, 2],
    )

    # 1. Pre-withdrawal FTS query returns [0, 1, 2]; verify_candidates drops 1 and 2.
    stale_env = _query_index(db_path, "cobalt", anchor, policy)
    assert _offsets(stale_env, "candidates") == [records[i]["source_offset"] for i in range(3)]
    res_before = _verify_envelope(log_path, anchor, policy, stale_env)
    assert res_before["status"] == "FOUND"
    assert _offsets(res_before) == [records[0]["source_offset"]]

    # 2. Real product withdraw removes offset[2] across exact_token, cand, and spans.
    fts.withdraw(
        db_path,
        policy_sha256=policy.policy_sha256(),
        source_offset=records[2]["source_offset"],
        log_end=anchor.boundary_offset,
    )
    exact_rows, cand_hits, spans = _table_contents(db_path, ("cobalt",))
    surviving = [records[0]["source_offset"], records[1]["source_offset"]]
    assert all(row_off != records[2]["source_offset"] for _, row_off in exact_rows)
    assert cand_hits["cobalt"] == surviving and [off for off, _ in spans] == surviving

    after_env = _query_index(db_path, "cobalt", anchor, policy)
    assert _offsets(after_env, "candidates") == surviving

    # 3. Crafted malicious envelope targeting ONLY withdrawn offsets yields NOT_FOUND.
    malicious_env = dict(
        after_env,
        candidates=[{"source_offset": records[i]["source_offset"], "source_length": records[i]["source_length"]} for i in (1, 2)],
    )
    res_malicious = _verify_envelope(log_path, anchor, policy, malicious_env)
    assert res_malicious["status"] == "NOT_FOUND" and res_malicious["results"] == []

    # 4. Owned purge removes the index file.
    fts.purge(db_path)
    assert not db_path.exists()


def test_poisoned_fts_offsets_still_enforce_rco_secret_quarantine_and_60s_age(tmp_path: Path) -> None:
    """Even if a poisoned FTS index stores forbidden offsets, verify_candidates drops them all."""
    events = [
        _make_event(agent="claude-rco-1", message="quartz rco author row"),
        _make_event(agent="codex-lead-1", to="claude-rco-2", message="quartz rco route row"),
        _make_event(agent="codex-tools-1", message="quartz secret sk-1234567890abcdef"),
        _make_event(agent="fable-5", status="quarantined", message="quartz quarantined status"),
        _make_event(agent="gemini-build-1", ts_utc="2026-12-30T12:09:30Z", message="quartz too young 30s"),
        _make_event(agent="grok-build-1", message="quartz clean eligible builder row"),
    ]
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, "poison", events)

    env_all = _query_index(db_path, "quartz", anchor, policy)
    assert len(env_all["candidates"]) == 6
    # The sixth proposal is a clean eligible row. Five refused rows ahead of it must not turn the
    # answer into NOT_FOUND: the result limit applies to eligible rows, not to proposals.
    res_all = _verify_envelope(log_path, anchor, policy, env_all)
    assert res_all["status"] == "FOUND" and _offsets(res_all) == [records[5]["source_offset"]]
    assert res_all["rco_clearance_inferred"] is False
    assert all(set(h) == _HIT_KEYS for h in res_all["results"])

    res_tail3 = _verify_envelope(log_path, anchor, policy, dict(env_all, candidates=env_all["candidates"][3:6]))
    assert res_tail3["status"] == "FOUND"
    assert _offsets(res_tail3) == [records[5]["source_offset"]]


def test_partial_tail_stale_boundary_busy_and_rebuild_refusal_fail_closed(tmp_path: Path) -> None:
    log_path, db_path, records, anchor, policy = _setup_join(
        tmp_path, "states", [_make_event(agent="codex-lead-1", message="amber state transition check")]
    )

    # 1. Rebuild in place is refused by FTS module.
    _assert_fts_refused("rebuild", lambda: _build_index(db_path, anchor, policy, records))

    # 2. Partial tail -> STALE_TAIL -> verify_candidates refuses fail-closed.
    stale_tail_env = _query_index(db_path, "amber", anchor, policy, log_end=anchor.boundary_offset + 64)
    assert stale_tail_env["index_state"] == "STALE_TAIL"
    _assert_direct_refused("index_not_ready_stale_tail", lambda: _verify_envelope(log_path, anchor, policy, stale_tail_env))

    # 3. Stale boundary hash -> REBUILD_REQUIRED -> verify_candidates refuses fail-closed.
    rebuild_env = _query_index(db_path, "amber", anchor, policy, boundary_sha256=hashlib.sha256(b"different-prefix").hexdigest())
    assert rebuild_env["index_state"] == "REBUILD_REQUIRED"
    _assert_direct_refused("index_not_ready_rebuild_required", lambda: _verify_envelope(log_path, anchor, policy, rebuild_env))

    # 4. Locked SQLite DB -> BUSY -> verify_candidates and query_verified both refuse fail-closed.
    lock_conn = sqlite3.connect(db_path, timeout=0, isolation_level=None)
    try:
        lock_conn.execute("BEGIN EXCLUSIVE")
        busy_env = _query_index(db_path, "amber", anchor, policy)
        _assert_direct_refused("index_not_ready_busy", lambda: _query_verified(db_path, "amber", log_path, anchor, policy))
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()
    assert busy_env["index_state"] == "BUSY"
    _assert_direct_refused("index_not_ready_busy", lambda: _verify_envelope(log_path, anchor, policy, busy_env))

    # 5. Paired query_verified preserves REBUILD_REQUIRED (missing & advanced anchor) and STALE_TAIL without rebuild/deletion.
    before_fp = _file_fingerprint(db_path)
    missing_db = tmp_path / "missing_qv.sqlite"
    _assert_direct_refused("index_not_ready_rebuild_required", lambda: _query_verified(missing_db, "amber", log_path, anchor, policy))
    assert not missing_db.exists()

    # Pure STALE_TAIL: stored boundary matches anchor, indexed_end < anchor.boundary_offset.
    stale_end_db = tmp_path / "stale_end_qv.sqlite"
    fts.build(
        stale_end_db,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=0,
        policy_sha256=policy.policy_sha256(),
        boundary_sha256=anchor.boundary_sha256,
        rows=[],
    )
    stale_end_fp = _file_fingerprint(stale_end_db)
    _assert_direct_refused("index_not_ready_stale_tail", lambda: _query_verified(stale_end_db, "amber", log_path, anchor, policy))
    assert _file_fingerprint(stale_end_db) == stale_end_fp

    # Advanced anchor (new boundary_sha256 + boundary_offset) hits boundary check -> REBUILD_REQUIRED.
    with log_path.open("ab") as fh:
        fh.write((json.dumps(_make_event(agent="fable-5", message="amber appended tail"), separators=(",", ":")) + "\n").encode("utf-8"))
    advanced_anchor = direct.compute_source_anchor(log_path, source_identity=anchor.source_identity, generation=anchor.generation)
    _assert_direct_refused(
        "index_not_ready_rebuild_required",
        lambda: _query_verified(db_path, "amber", log_path, advanced_anchor, policy),
    )
    assert _file_fingerprint(db_path) == before_fp


def test_empty_query_not_found_out_of_scope_and_cap_three(tmp_path: Path) -> None:
    events = [_make_event(agent="codex-lead-1", message=f"obsidian shared token item {i}") for i in range(5)]
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, "cap3", events)

    _assert_fts_refused("unknown", lambda: _query_index(db_path, "", anchor, policy))
    _assert_fts_refused("unknown", lambda: _query_verified(db_path, "", log_path, anchor, policy))

    miss_env = _query_index(db_path, "nonexistenttermxyz", anchor, policy)
    assert miss_env["index_state"] == "READY" and miss_env["candidates"] == []
    res_miss = _verify_envelope(log_path, anchor, policy, miss_env)
    assert res_miss["status"] == "NOT_FOUND" and res_miss["results"] == []
    assert _query_verified(db_path, "nonexistenttermxyz", log_path, anchor, policy) == res_miss

    hit5_env = _query_index(db_path, "obsidian", anchor, policy)
    assert len(hit5_env["candidates"]) == 5
    res_cap3 = _verify_envelope(log_path, anchor, policy, hit5_env, max_results=3)
    assert res_cap3["status"] == "FOUND"
    assert _offsets(res_cap3) == [records[i]["source_offset"] for i in range(3)]
    qv_cap3 = _query_verified(db_path, "obsidian", log_path, anchor, policy, max_results=3)
    assert qv_cap3 == res_cap3 and all(set(h) == _HIT_KEYS for h in qv_cap3["results"])

    _assert_direct_refused("max_results_invalid", lambda: _verify_envelope(log_path, anchor, policy, hit5_env, max_results=4))
    _assert_direct_refused("max_results_invalid", lambda: _query_verified(db_path, "obsidian", log_path, anchor, policy, max_results=4))

    res_rco_own = _verify_envelope(log_path, anchor, policy, hit5_env, reader_lane="claude-rco-1", reader_scope="own")
    assert res_rco_own["status"] == "OUT_OF_SCOPE" and res_rco_own["results"] == [] and res_rco_own["rco_clearance_inferred"] is False
    assert _query_verified(db_path, "obsidian", log_path, anchor, policy, reader_lane="claude-rco-1", reader_scope="own") == res_rco_own


@pytest.mark.parametrize("fault", ("unmarked_6col_legacy", *_FORMAT_MUTATION_SQL))
def test_legacy_unmarked_and_invalid_internal_format_indices_require_rebuild_without_migration(
    tmp_path: Path, fault: str,
) -> None:
    """Old 6-col, legacy-marked, unsupported, and malformed indices fail closed without migration."""
    log_path, _, records, anchor, policy = _setup_join(
        tmp_path, "format", [_make_event(agent="codex-lead-1", message="amber legacy_check_v1.py notice")], build=False
    )

    bad_db = tmp_path / f"bad_{fault}.sqlite"
    if fault == "unmarked_6col_legacy":
        with closing(sqlite3.connect(bad_db)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute(
                "CREATE TABLE meta (source_identity TEXT NOT NULL, generation TEXT NOT NULL,"
                " indexed_end INTEGER NOT NULL, policy_sha256 TEXT NOT NULL,"
                " boundary_sha256 TEXT NOT NULL, schema_name TEXT NOT NULL)"
            )
            db.execute("CREATE TABLE spans (source_offset INTEGER PRIMARY KEY, source_length INTEGER NOT NULL)")
            db.execute("CREATE VIRTUAL TABLE cand USING fts5(body, content='', contentless_delete=1, tokenize='unicode61')")
            db.execute(
                "INSERT INTO meta VALUES (?, ?, ?, ?, ?, ?)",
                (anchor.source_identity, anchor.generation, anchor.boundary_offset, policy.policy_sha256(), anchor.boundary_sha256, fts.SCHEMA),
            )
            db.execute("INSERT INTO spans VALUES (?, ?)", (records[0]["source_offset"], records[0]["source_length"]))
            db.execute("INSERT INTO cand(rowid, body) VALUES (?, ?)", (records[0]["source_offset"], records[0]["text"]))
            db.commit()
    else:
        _build_index(bad_db, anchor, policy, records)
        with closing(sqlite3.connect(bad_db)) as db:
            for sql in _FORMAT_MUTATION_SQL[fault]:
                db.execute(sql)
            db.commit()

    before_fp = _file_fingerprint(bad_db)
    env = _query_index(bad_db, "legacy_check_v1.py", anchor, policy)
    assert set(env) == _V1_KEYS and env["index_state"] == "REBUILD_REQUIRED" and env["candidates"] == []
    assert _file_fingerprint(bad_db) == before_fp
    _assert_direct_refused("index_not_ready_rebuild_required", lambda: _verify_envelope(log_path, anchor, policy, env))

    # Rebuilding to a fresh path restores READY and canonical verification.
    fresh_db = tmp_path / f"fresh_{fault}.sqlite"
    _build_index(fresh_db, anchor, policy, records)
    fresh_env = _query_index(fresh_db, "legacy_check_v1.py", anchor, policy)
    assert set(fresh_env) == _V1_KEYS and fresh_env["index_state"] == "READY"
    verified = _verify_envelope(log_path, anchor, policy, fresh_env)
    assert verified["status"] == "FOUND" and _offsets(verified) == [records[0]["source_offset"]]


def test_policy_change_refuses_old_envelope_and_filtered_rebuild_clears_all_three_tables(tmp_path: Path) -> None:
    """Case 7 product check: policy change refuses old envelope/index and filtered rebuild clears all 3 tables."""
    events = [
        _make_event(agent="codex-lead-1", message="amber removed_ident_v1.py notice"),
        _make_event(agent="gemini-build-1", message="amber kept_ident_v2.py notice"),
    ]
    log_path, old_db, records, anchor, old_policy = _setup_join(tmp_path, "policy", events)
    new_policy = direct.build_default_five_builder_policy(removed_source_refs=(records[0]["source_event_sha256"],))

    old_env = _query_index(old_db, "removed_ident_v1.py", anchor, old_policy)
    assert old_env["index_state"] == "READY"
    assert [h["source_offset"] for h in _verify_envelope(log_path, anchor, old_policy, old_env)["results"]] == [records[0]["source_offset"]]

    # 1. Old envelope under new policy is refused whole by the reader.
    _assert_direct_refused("candidate_policy_mismatch", lambda: _verify_envelope(log_path, anchor, new_policy, old_env))

    # 2. Old index queried under new policy requires rebuild and reader/query_verified refuse it without touching old_db.
    old_db_fp = _file_fingerprint(old_db)
    stale_idx_env = _query_index(old_db, "kept_ident_v2.py", anchor, new_policy)
    assert stale_idx_env["index_state"] == "REBUILD_REQUIRED" and stale_idx_env["candidates"] == []
    assert stale_idx_env["policy_sha256"] == old_policy.policy_sha256()
    _assert_direct_refused("index_not_ready_rebuild_required", lambda: _verify_envelope(log_path, anchor, new_policy, stale_idx_env))
    _assert_direct_refused("index_not_ready_rebuild_required", lambda: _query_verified(old_db, "kept_ident_v2.py", log_path, anchor, new_policy))
    assert _file_fingerprint(old_db) == old_db_fp

    # 3. Filtered rebuild omits the removed row across exact_token, cand, and spans.
    new_db = tmp_path / "new_policy.sqlite"
    _build_index(new_db, anchor, new_policy, records, [1])
    exact_rows, cand_hits, spans = _table_contents(new_db, ("removed_ident_v1.py", "kept_ident_v2.py", "amber"))
    assert all(row_off != records[0]["source_offset"] and tok != "removed_ident_v1.py" for tok, row_off in exact_rows)
    assert ("kept_ident_v2.py", records[1]["source_offset"]) in exact_rows
    assert cand_hits == {"removed_ident_v1.py": [], "kept_ident_v2.py": [records[1]["source_offset"]], "amber": [records[1]["source_offset"]]}
    assert spans == [(records[1]["source_offset"], records[1]["source_length"])]
    assert b"removed_ident_v1.py" not in new_db.read_bytes()

    removed_env = _query_index(new_db, "removed_ident_v1.py", anchor, new_policy)
    assert removed_env["index_state"] == "READY" and removed_env["candidates"] == []
    assert _verify_envelope(log_path, anchor, new_policy, removed_env)["status"] == "NOT_FOUND"

    kept_env = _query_index(new_db, "kept_ident_v2.py", anchor, new_policy)
    assert kept_env["index_state"] == "READY"
    kept_res = _verify_envelope(log_path, anchor, new_policy, kept_env)
    assert kept_res["status"] == "FOUND" and _offsets(kept_res) == [records[1]["source_offset"]]


def test_prepare_screened_index_rows_enforces_all_gates_before_real_fts_build(tmp_path: Path) -> None:
    """Pre-index regression: fts.build_screened derives rows only via prepare_screened_index_rows."""
    log_path, records, anchor, policy = _build_preindex_fixture(tmp_path)
    db_path = tmp_path / "preindex_real.sqlite"
    bad_anchor = direct.SourceAnchor(anchor.source_identity, anchor.generation, anchor.boundary_offset, "0" * 64)
    fake_live = tmp_path / ".agent-bridge" / "shared" / "events.jsonl"
    fake_live.parent.mkdir(parents=True)
    fake_live.write_bytes(b"{}\n")

    base_kw = dict(source_path=log_path, anchor=anchor, policy=policy, reference_time_utc=_REF_TIME)
    eligible_idents = tuple(ident for ident, _ in _PREINDEX_ELIGIBLE_CASES)
    excluded_canaries = tuple(canary for canary, _, _ in _PREINDEX_EXCLUDED_CASES)

    # Guardrails on prepare_screened_index_rows, build_screened, and query_verified.
    for extra in ({"screened": True}, {"synthetic_only": False}):
        with pytest.raises(TypeError):
            direct.prepare_screened_index_rows(**base_kw, **extra)  # type: ignore[arg-type]
    for extra in ({"rows": []}, {"screened": True}, {"synthetic_only": False}):
        with pytest.raises(TypeError):
            fts.build_screened(db_path, **base_kw, **extra)  # type: ignore[arg-type]
    for override, code in (
        ({"min_eligible_age_seconds": 59}, "min_eligible_age_invalid"),
        ({"anchor": bad_anchor}, "boundary_mismatch"),
        ({"source_path": fake_live}, "live_log_forbidden"),
    ):
        _assert_direct_refused(code, lambda kw=override: direct.prepare_screened_index_rows(**{**base_kw, **kw}))
        _assert_direct_refused(code, lambda kw=override: fts.build_screened(db_path, **{**base_kw, **kw}))
    assert not db_path.exists()

    expected_prepared = [
        {"source_offset": records[i]["source_offset"], "source_length": records[i]["source_length"], "text": records[i]["text"], "screened": True}
        for i in range(len(_PREINDEX_ELIGIBLE_CASES))
    ]
    assert direct.prepare_screened_index_rows(**base_kw) == expected_prepared

    # Build through narrow product synthetic entry; second call on existing path refuses rebuild with bytes intact.
    fts.build_screened(db_path, **base_kw)
    raw_db = db_path.read_bytes()
    _assert_fts_refused("rebuild", lambda: fts.build_screened(db_path, **base_kw))
    assert db_path.read_bytes() == raw_db

    exact_rows, cand_hits, spans = _table_contents(db_path, (*eligible_idents, *excluded_canaries))
    expected_offsets = [records[i]["source_offset"] for i in range(len(_PREINDEX_ELIGIBLE_CASES))]
    assert spans == [(records[i]["source_offset"], records[i]["source_length"]) for i in range(len(_PREINDEX_ELIGIBLE_CASES))]
    assert {off for _, off in exact_rows} == set(expected_offsets)
    for i, ident in enumerate(eligible_idents):
        assert (ident, expected_offsets[i]) in exact_rows and cand_hits[ident] == [expected_offsets[i]]
    for canary in excluded_canaries:
        assert cand_hits[canary] == [] and all(tok != canary for tok, _ in exact_rows) and canary.encode("utf-8") not in raw_db
    assert all(secret_bytes not in raw_db for secret_bytes in _PREINDEX_FORBIDDEN_RAW_BYTES)

    # Round-trip paired build_screened -> query_verified guardrails and parity with verify_candidates / direct search.
    qv_read_kw = dict(reader_lane=_LANE, reader_scope=_SCOPE, **base_kw)
    for extra in ({"synthetic_only": False}, {"log_end": 0}, {"policy_sha256": "0" * 64}, {"candidate_envelope": {}}):
        with pytest.raises(TypeError):
            fts.query_verified(db_path, eligible_idents[0], **qv_read_kw, **extra)  # type: ignore[arg-type]
    for override, code in (
        ({"anchor": object()}, "anchor_invalid"),
        ({"policy": object()}, "policy_invalid"),
        ({"min_eligible_age_seconds": 59}, "min_eligible_age_invalid"),
        ({"anchor": bad_anchor}, "boundary_mismatch"),
        ({"source_path": fake_live}, "live_log_forbidden"),
    ):
        _assert_direct_refused(code, lambda kw=override: fts.query_verified(db_path, eligible_idents[0], **{**qv_read_kw, **kw}))

    for i, ident in enumerate(eligible_idents):
        env = _query_index(db_path, ident, anchor, policy)
        assert set(env) == _V1_KEYS and env["index_state"] == "READY"
        verified = _verify_envelope(log_path, anchor, policy, env)
        paired = _query_verified(db_path, ident, log_path, anchor, policy)
        direct_res = _search_direct(log_path, ident, anchor, policy)
        assert paired == verified and paired["status"] == "FOUND"
        _assert_verified_matches_direct(paired, direct_res)
        assert _offsets(paired) == [expected_offsets[i]]

    excl_env = _query_index(db_path, "canary_secret_excl.py", anchor, policy)
    assert excl_env["index_state"] == "READY" and excl_env["candidates"] == []
    excl_paired = _query_verified(db_path, "canary_secret_excl.py", log_path, anchor, policy)
    excl_direct = _search_direct(log_path, "canary_secret_excl.py", anchor, policy)
    assert excl_paired["status"] == "NOT_FOUND" and excl_direct["status"] == "NOT_FOUND"
    _assert_verified_matches_direct(excl_paired, excl_direct)
    assert db_path.read_bytes() == raw_db


def test_v3_policy_fresh_build_selection_eligibility_crossing_and_removal_regression(tmp_path: Path) -> None:
    """Permanent MindAge42 + selection regression across real v3 policy -> fresh build -> verified selection.

    Reuses the synthetic pre-index fixture to prove end-to-end that:
    1. A real ``wd.mind-content-policy.v3`` JSON adapter policy drives
       ``build_fresh_screened`` and ``query_fresh_verified`` (rejecting 3-core or RCO policies).
    2. When a fixed source crosses the 60s eligibility threshold (same log, anchor, and policy),
       the old generation file remains byte- and inode-unchanged, querying the later generation
       before explicit rebuild fails closed with ``index_not_ready_rebuild_required`` (zero false
       absence, zero writes), and explicit ``build_fresh_screened`` agrees identically with
       ``search_filtered_direct``.
    3. Changing ``min_eligible_age_seconds`` or removing a previously eligible row via v3
       ``removed_source_refs`` requires a fresh build, leaves prior files untouched, and keeps
       removed rows excluded across verified selection, SQLite tables, and raw DB bytes.
    """
    log_path, records, anchor, policy = _build_preindex_fixture(tmp_path, use_v3_policy=True)
    index_dir = tmp_path / "fresh_generations"
    index_dir.mkdir()
    # The source log and every finished generation, by fingerprint. Nothing below may change them.
    unchanged = {log_path: _file_fingerprint(log_path)}

    fable, gemini = "quartz_preindex_ok_fable.py", "quartz_preindex_ok_gemini.py"
    young, removed = "canary_too_young_59s_excl.py", "canary_policy_removed_excl.py"
    rec_fable, rec_gemini = records[0], records[1]
    rec_young = next(r for r in records if r["text"].startswith(young))
    rec_removed = next(r for r in records if r["text"].startswith(removed))
    t59, t59_equiv, t69 = _REF_TIME, "2026-12-30T12:10:00.000000+00:00", "2026-12-30T12:10:10Z"

    def _fresh_query(
        term: str, active_policy: direct.FilteredDirectPolicy = policy, ref_time: str = t59, **extra: object
    ) -> dict:
        return _query_fresh_verified(
            index_dir, term, log_path, anchor, active_policy, reference_time_utc=ref_time, **extra
        )

    def _assert_fresh_parity(
        cases: tuple[tuple[str, list[int]], ...],
        *,
        active_policy: direct.FilteredDirectPolicy = policy,
        ref_time: str = t59,
        **extra: object,
    ) -> None:
        for term, expected_offsets in cases:
            fresh_res = _fresh_query(term, active_policy, ref_time, **extra)
            direct_res = _search_direct(
                log_path, term, anchor, active_policy, reference_time_utc=ref_time, **extra
            )
            _assert_verified_matches_direct(fresh_res, direct_res)
            assert _offsets(fresh_res) == expected_offsets

    def _assert_unbuilt_then_build(
        term: str,
        known: set[Path],
        *,
        active_policy: direct.FilteredDirectPolicy = policy,
        ref_time: str = t69,
        **extra: object,
    ) -> Path:
        """A generation not yet built has its own path, refuses to read and writes nothing; then build it."""
        expected = _fresh_path(index_dir, anchor, active_policy, reference_time_utc=ref_time, **extra)
        assert expected not in known and not expected.exists()
        _assert_direct_refused(
            "index_not_ready_rebuild_required", lambda: _fresh_query(term, active_policy, ref_time, **extra)
        )
        _assert_unchanged(unchanged)
        assert {p.name for p in index_dir.iterdir()} == {p.name for p in known}
        built = _build_fresh(index_dir, log_path, anchor, active_policy, reference_time_utc=ref_time, **extra)
        assert built == expected
        _assert_unchanged(unchanged)
        unchanged[built] = _file_fingerprint(built)
        return built

    # Real v3 policy adapter fail-closed checks (no 3-core subset, no RCO source).
    _assert_direct_refused(
        "policy_v3_five_builders_required",
        lambda: _v3_content_policy(lanes=("codex-lead-1", "codex-tools-1", "fable-5")),
    )
    _assert_direct_refused(
        "policy_v3_rco_source_forbidden",
        lambda: _v3_content_policy(lanes=(*sorted(direct.BUILDER_SOURCE_ALLOWLIST), "claude-rco-1")),
    )

    # 1. Missing initial generation and pre-I/O guardrails fail closed with zero directory writes.
    over_budget = direct.DEFAULT_MAX_SOURCE_BYTES + 1
    _assert_direct_refused("index_not_ready_rebuild_required", lambda: _fresh_query(fable))
    _assert_direct_refused(
        "source_budget_invalid",
        lambda: _build_fresh(index_dir, log_path, anchor, policy, reference_time_utc=t59, max_source_bytes=over_budget),
    )
    _assert_direct_refused("source_budget_invalid", lambda: _fresh_query(fable, max_source_bytes=over_budget))
    _assert_direct_refused("reader_unknown", lambda: _fresh_query(fable, reader_lane="external-bot"))
    assert list(index_dir.iterdir()) == []

    # Build t59 generation: 59s row and policy-removed row are excluded; equivalent ISO spelling reuses same path.
    p59 = _build_fresh(index_dir, log_path, anchor, policy, reference_time_utc=t59)
    assert p59 == _fresh_path(index_dir, anchor, policy, reference_time_utc=t59)
    assert p59 == _fresh_path(index_dir, anchor, policy, reference_time_utc=t59_equiv)
    unchanged[p59] = _file_fingerprint(p59)
    p59_bytes = p59.read_bytes()
    assert young.encode("utf-8") not in p59_bytes and removed.encode("utf-8") not in p59_bytes
    _assert_fts_refused(
        "rebuild", lambda: _build_fresh(index_dir, log_path, anchor, policy, reference_time_utc=t59_equiv)
    )
    _assert_unchanged(unchanged)

    _assert_fresh_parity((
        (fable, [rec_fable["source_offset"]]),
        (gemini, [rec_gemini["source_offset"]]),
        (young, []),
        (removed, []),
    ))
    assert _fresh_query(fable, ref_time=t59_equiv) == _fresh_query(fable)

    # 2. MindAge42 regression: fixed source crosses 60s eligibility threshold at t69 (same log, anchor, policy).
    _assert_unchanged(unchanged)
    direct_young_t69 = _search_direct(log_path, young, anchor, policy, reference_time_utc=t69)
    assert direct_young_t69["status"] == "FOUND"
    assert _offsets(direct_young_t69) == [rec_young["source_offset"]]
    assert direct_young_t69["results"][0]["source_event_sha256"] == rec_young["source_event_sha256"]

    # The later generation is refused until built; the explicit build leaves p59 unchanged and agrees with direct search.
    p69 = _assert_unbuilt_then_build(young, {p59})
    _assert_fresh_parity(
        (
            (young, [rec_young["source_offset"]]),
            (fable, [rec_fable["source_offset"]]),
            (gemini, [rec_gemini["source_offset"]]),
            ("canary_future_ts_excl.py", []),
            (removed, []),
            ("canary_rco_author_excl.py", []),
            ("canary_secret_excl.py", []),
        ),
        ref_time=t69,
    )

    # Non-quiescent directory marker blocks selection and rebuild fail-closed without mutating retained indices.
    partial_marker = index_dir / "active.partial"
    partial_marker.write_bytes(b"in-flight")
    try:
        _assert_direct_refused("index_not_ready_rebuild_required", lambda: _fresh_query(young, ref_time=t69))
        _assert_fts_refused(
            "rebuild",
            lambda: _build_fresh(
                index_dir, log_path, anchor, policy, reference_time_utc=t69, min_eligible_age_seconds=120
            ),
        )
    finally:
        partial_marker.unlink()
    _assert_unchanged(unchanged)

    # Tightening min_eligible_age_seconds (69s < 120s) also binds to a distinct path and requires explicit build.
    p69_age120 = _assert_unbuilt_then_build(young, {p59, p69}, min_eligible_age_seconds=120)
    _assert_fresh_parity(
        ((young, []), (fable, [rec_fable["source_offset"]])),
        ref_time=t69,
        min_eligible_age_seconds=120,
    )

    # 3. Removing a previously eligible row via v3 policy requires rebuild and keeps removed rows excluded everywhere.
    policy_removed = _v3_content_policy(
        removed_source_refs=(rec_removed["source_event_sha256"], rec_gemini["source_event_sha256"]),
        quarantined_task_ids=("syn-preidx-q",),
    )
    p_removed = _assert_unbuilt_then_build(gemini, {p59, p69, p69_age120}, active_policy=policy_removed)
    p_removed_bytes = p_removed.read_bytes()
    exact_rows, cand_hits, spans = _table_contents(p_removed, (fable, young, gemini, removed))
    assert spans == [
        (rec_fable["source_offset"], rec_fable["source_length"]),
        (rec_young["source_offset"], rec_young["source_length"]),
    ]
    assert cand_hits == {
        fable: [rec_fable["source_offset"]],
        young: [rec_young["source_offset"]],
        gemini: [],
        removed: [],
    }
    assert all(
        row_off not in {rec_gemini["source_offset"], rec_removed["source_offset"]} and tok not in {gemini, removed}
        for tok, row_off in exact_rows
    )
    assert gemini.encode("utf-8") not in p_removed_bytes and removed.encode("utf-8") not in p_removed_bytes

    _assert_fresh_parity(
        (
            (gemini, []),
            (removed, []),
            (fable, [rec_fable["source_offset"]]),
            (young, [rec_young["source_offset"]]),
        ),
        active_policy=policy_removed,
        ref_time=t69,
    )

    # Prior generations and source log remained byte- and inode-unchanged throughout.
    _assert_unchanged(unchanged)


# ---------------------------------------------------------------------------
# Regression cases for the review of the index route (false NOT_FOUND, and rows
# that the index proposes although the query text does not match them).
#
# Two kinds of assertion are used. Where the index hands over every matching
# row (fewer than its proposal limit), the index route must give exactly the
# eligible matching rows, as the direct search does. Where it cannot have seen
# every row, or where its own matching differs from the direct search, the
# assertion is the property only: never NOT_FOUND while an eligible match
# exists, and never FOUND for a row the direct search does not match. How an
# incomplete answer is expressed (a status of its own or a refusal) is left
# open. Order of several rows is not asserted here.
# ---------------------------------------------------------------------------


def _route_outcome(fn) -> tuple[str, list[int]]:
    """Status and offsets of one index-route call; an explicit refusal is its own outcome."""
    try:
        result = fn()
    except (fts.Refused, direct.FilteredDirectRefused):
        return "REFUSED", []
    return result["status"], _offsets(result)


def _assert_no_false_absence(outcome: tuple[str, list[int]], eligible: list[int]) -> None:
    """An eligible match exists: the route may find it or say it could not finish, never NOT_FOUND."""
    status, offsets = outcome
    assert eligible, "the fixture must hold an eligible match"
    assert status != "NOT_FOUND"
    if status == "FOUND":
        assert offsets and set(offsets) <= set(eligible) and len(offsets) <= direct.MAX_SELECTED_ROWS
    else:
        assert offsets == []


def _assert_no_false_found(outcome: tuple[str, list[int]]) -> None:
    """No row matches the query text: whatever the route answers, it returns no row."""
    status, offsets = outcome
    assert status != "FOUND" and offsets == []


def _append_tail_withdrawals(log_path: Path, events: list[dict]) -> None:
    """Append one withdrawal row per event after the anchored prefix (the anchor is already computed)."""
    with log_path.open("ab") as fh:
        for event in events:
            withdrawal = _make_event(
                agent="codex-lead-1",
                event_type="withdrawal",
                ts_utc="2026-12-30T12:09:30Z",
                message="revoke tail target",
                payload={"withdrawn_event_sha256": _independent_event_sha256(event)},
            )
            fh.write((json.dumps(withdrawal, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))


@pytest.mark.parametrize("max_results", [1, 3])
def test_own_row_after_three_foreign_rows_is_found_through_the_index(tmp_path: Path, max_results: int) -> None:
    """Scope "own" as a builder: three older rows of another builder stand ahead of the reader's own row."""
    events = [_make_event(agent="codex-lead-1", message=f"garnet shared marker lead row {i}") for i in range(3)]
    events.append(_make_event(agent="gemini-build-1", message="garnet shared marker own row"))
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, f"own{max_results}", events)
    own = [records[3]["source_offset"]]

    envelope = _query_index(db_path, "garnet", anchor, policy)
    assert _offsets(envelope, "candidates") == [rec["source_offset"] for rec in records]

    direct_res = _search_direct(log_path, "garnet", anchor, policy, reader_scope="own", max_results=max_results)
    assert direct_res["status"] == "FOUND" and _offsets(direct_res) == own

    by_envelope = _verify_envelope(log_path, anchor, policy, envelope, reader_scope="own", max_results=max_results)
    assert by_envelope["status"] == "FOUND" and _offsets(by_envelope) == own
    by_query = _query_verified(db_path, "garnet", log_path, anchor, policy, reader_scope="own", max_results=max_results)
    assert by_query["status"] == "FOUND" and _offsets(by_query) == own
    assert all(set(h) == _HIT_KEYS for h in by_query["results"])


def test_one_foreign_row_ahead_does_not_hide_the_own_row_at_limit_one(tmp_path: Path) -> None:
    """With max_results=1 a single older row of another builder is enough to trigger the fault."""
    events = [
        _make_event(agent="grok-build-1", message="peridot single foreign row"),
        _make_event(agent="gemini-build-1", message="peridot single own row"),
    ]
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, "own-limit1", events)
    own = [records[1]["source_offset"]]

    by_query = _query_verified(db_path, "peridot", log_path, anchor, policy, reader_scope="own", max_results=1)
    assert by_query["status"] == "FOUND" and _offsets(by_query) == own
    shared = _query_verified(db_path, "peridot", log_path, anchor, policy, max_results=1)
    assert shared["status"] == "FOUND" and len(shared["results"]) == 1
    assert set(_offsets(shared)) <= {rec["source_offset"] for rec in records}


@pytest.mark.parametrize("max_results", [1, 3])
def test_rows_withdrawn_in_the_tail_do_not_hide_a_later_valid_row(tmp_path: Path, max_results: int) -> None:
    """The three oldest matches are withdrawn after the index was built; the fourth is still valid."""
    events = [_make_event(agent="codex-lead-1", message=f"topaz withdrawn later row {i}") for i in range(3)]
    events.append(_make_event(agent="codex-lead-1", message="topaz row that stays valid"))
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, f"tailw{max_results}", events)
    valid = [records[3]["source_offset"]]
    _append_tail_withdrawals(log_path, events[:3])

    envelope = _query_index(db_path, "topaz", anchor, policy)
    assert _offsets(envelope, "candidates") == [rec["source_offset"] for rec in records]

    direct_res = _search_direct(log_path, "topaz", anchor, policy, max_results=max_results)
    assert direct_res["status"] == "FOUND" and _offsets(direct_res) == valid

    by_envelope = _verify_envelope(log_path, anchor, policy, envelope, max_results=max_results)
    assert by_envelope["status"] == "FOUND" and _offsets(by_envelope) == valid
    by_query = _query_verified(db_path, "topaz", log_path, anchor, policy, max_results=max_results)
    assert by_query["status"] == "FOUND" and _offsets(by_query) == valid


def test_all_matches_withdrawn_in_the_tail_is_still_not_found(tmp_path: Path) -> None:
    """Control: when every match is withdrawn, absence is the true answer on both routes."""
    events = [_make_event(agent="codex-lead-1", message=f"beryl withdrawn row {i}") for i in range(4)]
    log_path, db_path, _records, anchor, policy = _setup_join(tmp_path, "tailw-all", events)
    _append_tail_withdrawals(log_path, events)

    direct_res = _search_direct(log_path, "beryl", anchor, policy)
    assert direct_res["status"] == "NOT_FOUND" and direct_res["results"] == []
    by_query = _query_verified(db_path, "beryl", log_path, anchor, policy)
    assert by_query["status"] == "NOT_FOUND" and by_query["results"] == []


def test_an_own_row_beyond_the_proposal_limit_is_never_reported_absent(tmp_path: Path) -> None:
    """More foreign matches than the index proposes, then the reader's own row: not a proof of absence."""
    foreign = fts._PROPOSAL_LIMIT + 1
    events = [_make_event(agent="codex-lead-1", message=f"onyx crowded marker row {i}") for i in range(foreign)]
    events.append(_make_event(agent="gemini-build-1", message="onyx crowded marker own row"))
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, "beyond", events)
    own = [records[foreign]["source_offset"]]

    direct_res = _search_direct(log_path, "onyx", anchor, policy, reader_scope="own")
    assert direct_res["status"] == "FOUND" and _offsets(direct_res) == own

    outcome = _route_outcome(
        lambda: _query_verified(db_path, "onyx", log_path, anchor, policy, reader_scope="own")
    )
    _assert_no_false_absence(outcome, own)


def test_words_in_another_order_are_not_reported_absent(tmp_path: Path) -> None:
    """The direct search needs every word, in any order; the index matches an ordered phrase."""
    events = [
        _make_event(agent="codex-lead-1", message="zircon failed to deploy after the second retry"),
        _make_event(agent="codex-lead-1", message="zircon unrelated maintenance row"),
    ]
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, "unordered", events)
    match = [records[0]["source_offset"]]

    direct_res = _search_direct(log_path, "deploy failed", anchor, policy)
    assert direct_res["status"] == "FOUND" and _offsets(direct_res) == match
    _assert_no_false_absence(
        _route_outcome(lambda: _query_verified(db_path, "deploy failed", log_path, anchor, policy)), match
    )

    # Control: one of the two words occurs nowhere, so no row may come back on either route.
    direct_miss = _search_direct(log_path, "deploy nonexistentwordxyz", anchor, policy)
    assert direct_miss["status"] == "NOT_FOUND" and direct_miss["results"] == []
    _assert_no_false_found(
        _route_outcome(lambda: _query_verified(db_path, "deploy nonexistentwordxyz", log_path, anchor, policy))
    )


_LOOKALIKE_CASES: tuple[tuple[str, str, str, str], ...] = (
    # (case id, query, message that only looks alike to the index, message that really matches)
    ("diacritic-plain-query", "saa", "sää on kirkas koko viikon", "saa nähdä mitä tapahtuu"),
    ("diacritic-accented-query", "sää", "saa nähdä mitä tapahtuu", "sää on kirkas koko viikon"),
    ("hyphen-query", "jasper-gate", "jasper gate was reached", "jasper-gate was reached"),
)


@pytest.mark.parametrize("case", _LOOKALIKE_CASES, ids=[case[0] for case in _LOOKALIKE_CASES])
def test_a_row_that_only_looks_alike_to_the_index_is_never_returned_as_found(tmp_path: Path, case) -> None:
    """The index folds accents and splits on hyphens; the returned rows must match the query text itself."""
    case_id, query, lookalike, real = case
    # The look-alike row is the older one, so an oldest-first proposal list puts it ahead.
    events = [
        _make_event(agent="codex-lead-1", message=lookalike),
        _make_event(agent="codex-lead-1", message=real),
    ]
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, f"look-{case_id}", events)
    match = [records[1]["source_offset"]]

    direct_res = _search_direct(log_path, query, anchor, policy)
    assert direct_res["status"] == "FOUND" and _offsets(direct_res) == match
    by_query = _query_verified(db_path, query, log_path, anchor, policy)
    assert by_query["status"] == "FOUND" and _offsets(by_query) == match

    # Only the look-alike row exists: the direct search finds nothing, and the index route returns no row.
    solo_log, solo_db, _solo_records, solo_anchor, solo_policy = _setup_join(
        tmp_path, f"look-solo-{case_id}", [_make_event(agent="codex-lead-1", message=lookalike)]
    )
    direct_solo = _search_direct(solo_log, query, solo_anchor, solo_policy)
    assert direct_solo["status"] == "NOT_FOUND" and direct_solo["results"] == []
    _assert_no_false_found(
        _route_outcome(lambda: _query_verified(solo_db, query, solo_log, solo_anchor, solo_policy))
    )


# ---------------------------------------------------------------------------
# Letters outside Latin-1 and text that changes under normalization.
#
# The direct search folds query and row with NFKC and casefold and reads its
# words with a Latin-1 letter class; the index stores the raw row text with its
# own tokenizer. Where the two disagree, the index may propose nothing for a
# row the direct search finds. The property: when the direct search finds the
# row, the index route returns exactly that row, or refuses with
# candidate_scan_incomplete. It never answers NOT_FOUND there. Each kind has a
# single-word and a multi-word case.
# ---------------------------------------------------------------------------

_UNICODE_MATCH_CASES: tuple[tuple[str, str, str], ...] = (
    # (case id, query, message of the row that the direct search finds)
    ("caron-single", "šakki", "šakki on mukava peli"),
    ("caron-inside-single", "Dvořák", "Dvořák kirjoitti muistion"),
    ("stroke-single", "Łódź", "kokous pidettiin Łódź toimistolla"),
    ("caron-multi", "Škoda huolto", "Škoda huolto tehtiin eilen"),
    ("caron-multi-reordered", "huolto Škoda", "Škoda huolto tehtiin eilen"),
    ("sharp-s-single", "strasse", "Straße marker row"),
    ("sharp-s-multi", "strasse closed", "Straße closed for repair"),
    ("sharp-s-reverse-multi", "Straße closed", "strasse closed since monday"),
    ("superscript-single", "m2", "the room is 40 m² wide"),
    ("superscript-multi-as-written", "40 m²", "the room is 40 m² wide"),
    ("superscript-multi-plain", "40 m2", "the room is 40 m² wide"),
    ("ligature-single", "file", "\ufb01le open in the editor"),
    ("ligature-multi", "file open", "\ufb01le open in the editor"),
)

_UNICODE_ABSENT_CASES: tuple[tuple[str, str, str], ...] = (
    # (case id, query, message of a row that the direct search does not find)
    ("caron-absent", "šakki", "tammi on toinen peli"),
    ("caron-folded-lookalike", "sakki", "šakki on mukava peli"),
    ("sharp-s-one-word-missing", "strasse closed", "Straße open again"),
    ("superscript-other-number", "40 m²", "the room is 30 m² wide"),
)


def _assert_found_or_scan_incomplete(fn, match: list[int]) -> None:
    """The row exists for the direct search: exactly that row, or the one explicit incomplete-scan refusal."""
    try:
        result = fn()
    except direct.FilteredDirectRefused as exc:
        assert exc.code == "candidate_scan_incomplete"
        return
    assert result["status"] == "FOUND" and _offsets(result) == match
    assert all(set(h) == _HIT_KEYS for h in result["results"])


@pytest.mark.parametrize("case", _UNICODE_MATCH_CASES, ids=[case[0] for case in _UNICODE_MATCH_CASES])
def test_a_row_the_direct_search_finds_is_never_reported_absent_for_unicode_text(tmp_path: Path, case) -> None:
    """Non-Latin-1 letters and normalized forms, one word and several: FOUND or an explicit incomplete scan."""
    case_id, query, message = case
    events = [
        _make_event(agent="codex-lead-1", message="unrelated quartz maintenance row"),
        _make_event(agent="codex-lead-1", message=message),
    ]
    log_path, db_path, records, anchor, policy = _setup_join(tmp_path, f"uni-{case_id}", events)
    match = [records[1]["source_offset"]]

    direct_res = _search_direct(log_path, query, anchor, policy)
    assert direct_res["status"] == "FOUND" and _offsets(direct_res) == match

    _assert_found_or_scan_incomplete(lambda: _query_verified(db_path, query, log_path, anchor, policy), match)
    _assert_found_or_scan_incomplete(
        lambda: _query_verified(db_path, query, log_path, anchor, policy, max_results=1), match
    )


@pytest.mark.parametrize("case", _UNICODE_ABSENT_CASES, ids=[case[0] for case in _UNICODE_ABSENT_CASES])
def test_unicode_text_that_the_direct_search_does_not_find_returns_no_row(tmp_path: Path, case) -> None:
    """The other side: no row matches for the direct search, so the index route returns no row either."""
    case_id, query, message = case
    events = [
        _make_event(agent="codex-lead-1", message="unrelated quartz maintenance row"),
        _make_event(agent="codex-lead-1", message=message),
    ]
    log_path, db_path, _records, anchor, policy = _setup_join(tmp_path, f"uni-absent-{case_id}", events)

    direct_res = _search_direct(log_path, query, anchor, policy)
    assert direct_res["status"] == "NOT_FOUND" and direct_res["results"] == []
    _assert_no_false_found(_route_outcome(lambda: _query_verified(db_path, query, log_path, anchor, policy)))


def test_negative_and_capped_answers_state_each_route_without_dropping_shared_fields(tmp_path: Path) -> None:
    events = [_make_event(message=f"beacon report number {index}") for index in range(5)]
    log_path, db_path, _records, anchor, policy = _setup_join(tmp_path, "beacon-cap", events)
    direct_hit = _search_direct(log_path, "beacon", anchor, policy)
    verified_hit = _query_verified(db_path, "beacon", log_path, anchor, policy)
    assert direct_hit["status"] == verified_hit["status"] == "FOUND"
    assert len(direct_hit["results"]) == len(verified_hit["results"]) == direct.MAX_SELECTED_ROWS
    _assert_route_limit_semantics(verified_hit, direct_hit)
    assert direct_hit["coverage"]["more_matches"] == "YES"
    assert verified_hit["coverage"]["more_matches"] == "UNKNOWN"
    assert verified_hit["coverage"]["candidate_scan"] == "COMPLETE"
    assert verified_hit["coverage"]["negative_basis"] == "CANDIDATE_SET_ONLY"
    direct_miss = _search_direct(log_path, "zeppelin", anchor, policy)
    verified_miss = _query_verified(db_path, "zeppelin", log_path, anchor, policy)
    _assert_verified_matches_direct(verified_miss, direct_miss)
