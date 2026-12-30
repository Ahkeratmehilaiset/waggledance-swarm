# SPDX-License-Identifier: BUSL-1.1
"""Synthetic integration tests joining tools/wd_mind_fts_candidates.py and tools/wd_mind_filtered_direct.py.

Target: eventual combined tree containing both modules under ``tools/``.
No implementation code is copied here; both modules are imported directly.
Recorded reviewed dependency snapshots at draft time (2026-12-30):
- tools/wd_mind_filtered_direct.py (4bc017767):
  sha256=f763c88972781e5f468e181001d9e86a5fa491de0145bc2e76ae41dd20d22a4f
- tools/wd_mind_fts_candidates.py (grok-build-1/mind-fts-1230 draft):
  sha256=aed7dea1133015705af49655dbd5a9b884963823cd32fd8cac8ffa313c53bde7

All tests use temporary synthetic screened fixtures only (never live bridge
logs), an independently computed caller ``SourceAnchor``, and a deterministic
trusted UTC ``reference_time_utc``. No raw search fallback is permitted.
"""
from __future__ import annotations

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


def _write_log(path: Path, events: list[dict]) -> list[dict]:
    """Write synthetic JSONL and return per-row offset, length, sha256, and text."""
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
                "source_event_sha256": direct.canonical_event_sha256(event),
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


def test_fts_build_query_to_verify_candidates_five_builders_and_long_finnish_identifiers(tmp_path: Path) -> None:
    log_path = tmp_path / "syn_join_builders.jsonl"
    db_path = tmp_path / "syn_join_builders.sqlite"
    events = [
        _make_event(agent="codex-lead-1", message="Lead updated wd_bridge_mind_session.py in 420 µs ✅"),
        _make_event(agent="codex-tools-1", message="Tools checked create_selected_row_resolver jatkuvuushälytys"),
        _make_event(agent="fable-5", message="Fable verified tarkistussummavirhe token on validi"),
        _make_event(agent="gemini-build-1", message="Gemini wrote wd_mind_filtered_direct.py peruslinja"),
        _make_event(agent="grok-build-1", message="Grok built wd_mind_fts_candidates.py sivuindeksi"),
    ]
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-join-id-1", generation="syn-join-gen-1")
    policy = direct.build_default_five_builder_policy()
    policy_sha = policy.policy_sha256()

    fts.build(
        db_path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy_sha,
        boundary_sha256=anchor.boundary_sha256,
        rows=_screened_fts_rows(records),
    )

    for idx, query_text in enumerate(
        (
            "wd_bridge_mind_session.py",
            "jatkuvuushälytys",
            "tarkistussummavirhe",
            "wd_mind_filtered_direct.py",
            "wd_mind_fts_candidates.py",
        )
    ):
        envelope = fts.query(
            db_path,
            query_text,
            source_identity=anchor.source_identity,
            generation=anchor.generation,
            policy_sha256=policy_sha,
            log_end=anchor.boundary_offset,
            boundary_sha256=anchor.boundary_sha256,
        )
        assert envelope["schema"] == direct.SCHEMA_CANDIDATES
        assert envelope["authority"] == "none"
        assert envelope["index_state"] == "READY"
        assert len(envelope["candidates"]) == 1
        assert set(envelope["candidates"][0]) == {"source_offset", "source_length"}

        verified = direct.verify_candidates(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=envelope,
            reference_time_utc=_REF_TIME,
            max_results=3,
        )
        assert verified["schema"] == direct.SCHEMA_RESULT
        assert verified["mode"] == "verified_candidates"
        assert verified["authority"] == "none"
        assert verified["raw_fallback_used"] is False
        assert verified["rco_clearance_inferred"] is False
        assert verified["rco_events_excluded_by_policy"] is True
        assert verified["status"] == "FOUND"
        assert len(verified["results"]) == 1
        hit = verified["results"][0]
        # Strictly offset-only verified reference: no rank_score, no content.
        assert set(hit) == {"source_offset", "source_length", "source_event_sha256", "verification"}
        assert hit["source_offset"] == records[idx]["source_offset"]
        assert hit["source_length"] == records[idx]["source_length"]
        assert hit["source_event_sha256"] == records[idx]["source_event_sha256"]
        assert hit["verification"] == "CANONICAL_ROW_VERIFIED"


def test_withdrawals_fts_delete_and_malicious_stale_offsets_blocked(tmp_path: Path) -> None:
    """Exercise FTS withdraw() plus malicious envelopes pointing at in-prefix/policy withdrawn rows."""
    log_path = tmp_path / "syn_join_withdraw.jsonl"
    db_path = tmp_path / "syn_join_withdraw.sqlite"

    keep_row = _make_event(agent="codex-lead-1", message="cobalt surviving builder notice")
    in_prefix_withdrawn = _make_event(agent="codex-tools-1", message="cobalt withdrawn inside prefix")
    fts_withdrawn_row = _make_event(agent="fable-5", message="cobalt withdrawn from fts and policy")
    prefix_revocation = _make_event(
        agent="codex-lead-1",
        status="decision",
        message="revoke second row inside prefix",
        payload={"removed_source_refs": [direct.canonical_event_sha256(in_prefix_withdrawn)]},
    )
    records = _write_log(log_path, [keep_row, in_prefix_withdrawn, fts_withdrawn_row, prefix_revocation])
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-w-id", generation="syn-w-gen")
    policy = direct.build_default_five_builder_policy(
        removed_source_refs=(records[2]["source_event_sha256"],),
    )
    policy_sha = policy.policy_sha256()

    # Deliberately index all three "cobalt" rows (simulating an untrusted/stale index before revocation).
    fts.build(
        db_path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy_sha,
        boundary_sha256=anchor.boundary_sha256,
        rows=_screened_fts_rows(records, [0, 1, 2]),
    )

    # 1. Malicious/pre-withdrawal FTS query still returns offsets [0, 1, 2]; verify_candidates drops 1 and 2.
    stale_env = fts.query(
        db_path,
        "cobalt",
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy_sha,
        log_end=anchor.boundary_offset,
        boundary_sha256=anchor.boundary_sha256,
    )
    assert [c["source_offset"] for c in stale_env["candidates"]] == [
        records[0]["source_offset"],
        records[1]["source_offset"],
        records[2]["source_offset"],
    ]
    res_before_fts_withdraw = direct.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        candidate_envelope=stale_env,
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_before_fts_withdraw["status"] == "FOUND"
    assert [h["source_offset"] for h in res_before_fts_withdraw["results"]] == [records[0]["source_offset"]]

    # 2. Withdraw offset[2] in FTS; subsequent FTS query no longer returns offset[2].
    fts.withdraw(
        db_path,
        policy_sha256=policy_sha,
        source_offset=records[2]["source_offset"],
        log_end=anchor.boundary_offset,
    )
    after_env = fts.query(
        db_path,
        "cobalt",
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy_sha,
        log_end=anchor.boundary_offset,
        boundary_sha256=anchor.boundary_sha256,
    )
    assert [c["source_offset"] for c in after_env["candidates"]] == [
        records[0]["source_offset"],
        records[1]["source_offset"],
    ]

    # 3. Crafted malicious envelope targeting ONLY withdrawn offsets yields NOT_FOUND (never leaks).
    malicious_env = dict(
        after_env,
        candidates=[
            {"source_offset": records[1]["source_offset"], "source_length": records[1]["source_length"]},
            {"source_offset": records[2]["source_offset"], "source_length": records[2]["source_length"]},
        ],
    )
    res_malicious = direct.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        candidate_envelope=malicious_env,
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_malicious["status"] == "NOT_FOUND"
    assert res_malicious["results"] == []

    # 4. Purge cleans up the owned FTS file and sidecars cleanly.
    fts.purge(db_path)
    assert not db_path.exists()


def test_poisoned_fts_offsets_still_enforce_rco_secret_quarantine_and_60s_age(tmp_path: Path) -> None:
    """Even if a poisoned FTS index stores forbidden offsets, verify_candidates drops them all."""
    log_path = tmp_path / "syn_join_poison.jsonl"
    db_path = tmp_path / "syn_join_poison.sqlite"
    events = [
        _make_event(agent="claude-rco-1", message="quartz rco author row"),
        _make_event(agent="codex-lead-1", to="claude-rco-2", message="quartz rco route row"),
        _make_event(agent="codex-tools-1", message="quartz secret sk-1234567890abcdef"),
        _make_event(agent="fable-5", status="quarantined", message="quartz quarantined status"),
        _make_event(agent="gemini-build-1", ts_utc="2026-12-30T12:09:30Z", message="quartz too young 30s"),
        _make_event(agent="grok-build-1", message="quartz clean eligible builder row"),
    ]
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-p-id", generation="syn-p-gen")
    policy = direct.build_default_five_builder_policy()
    policy_sha = policy.policy_sha256()

    # Poisoned FTS index contains forbidden rows [0..4] plus clean row [5].
    fts.build(
        db_path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy_sha,
        boundary_sha256=anchor.boundary_sha256,
        rows=_screened_fts_rows(records),
    )

    # First 3 candidates from FTS are rows [0, 1, 2] (RCO author, RCO route, secret) -> all dropped -> NOT_FOUND.
    env_all = fts.query(
        db_path,
        "quartz",
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy_sha,
        log_end=anchor.boundary_offset,
        boundary_sha256=anchor.boundary_sha256,
    )
    assert len(env_all["candidates"]) == 6
    res_first3 = direct.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        candidate_envelope=env_all,
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_first3["status"] == "NOT_FOUND"
    assert res_first3["results"] == []
    assert res_first3["rco_clearance_inferred"] is False

    # Next 3 candidates [3, 4, 5] (quarantined, 30s young, clean) -> only clean row [5] survives.
    env_tail3 = dict(env_all, candidates=env_all["candidates"][3:6])
    res_tail3 = direct.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        candidate_envelope=env_tail3,
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_tail3["status"] == "FOUND"
    assert [h["source_offset"] for h in res_tail3["results"]] == [records[5]["source_offset"]]


def test_partial_tail_stale_boundary_busy_and_rebuild_refusal_fail_closed(tmp_path: Path) -> None:
    log_path = tmp_path / "syn_join_states.jsonl"
    db_path = tmp_path / "syn_join_states.sqlite"
    events = [_make_event(agent="codex-lead-1", message="amber state transition check")]
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-s-id", generation="syn-s-gen")
    policy = direct.build_default_five_builder_policy()
    policy_sha = policy.policy_sha256()

    fts.build(
        db_path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy_sha,
        boundary_sha256=anchor.boundary_sha256,
        rows=_screened_fts_rows(records),
    )

    # 1. Rebuild in place is refused by FTS module.
    with pytest.raises(fts.Refused) as exc_rebuild:
        fts.build(
            db_path,
            source_identity=anchor.source_identity,
            generation=anchor.generation,
            indexed_end_offset=anchor.boundary_offset,
            policy_sha256=policy_sha,
            boundary_sha256=anchor.boundary_sha256,
            rows=_screened_fts_rows(records),
        )
    assert exc_rebuild.value.reason == "rebuild"

    # 2. Partial tail / appended log -> FTS returns STALE_TAIL -> verify_candidates refuses fail-closed (no raw fallback).
    stale_tail_env = fts.query(
        db_path,
        "amber",
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy_sha,
        log_end=anchor.boundary_offset + 64,
        boundary_sha256=anchor.boundary_sha256,
    )
    assert stale_tail_env["index_state"] == "STALE_TAIL"
    with pytest.raises(direct.FilteredDirectRefused) as exc_stale:
        direct.verify_candidates(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=stale_tail_env,
            reference_time_utc=_REF_TIME,
        )
    assert exc_stale.value.code == "index_not_ready_stale_tail"

    # 3. Stale boundary hash -> FTS returns REBUILD_REQUIRED -> verify_candidates refuses fail-closed.
    bad_boundary_sha = hashlib.sha256(b"different-prefix").hexdigest()
    rebuild_env = fts.query(
        db_path,
        "amber",
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy_sha,
        log_end=anchor.boundary_offset,
        boundary_sha256=bad_boundary_sha,
    )
    assert rebuild_env["index_state"] == "REBUILD_REQUIRED"
    with pytest.raises(direct.FilteredDirectRefused) as exc_req:
        direct.verify_candidates(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=rebuild_env,
            reference_time_utc=_REF_TIME,
        )
    assert exc_req.value.code == "index_not_ready_rebuild_required"

    # 4. Locked SQLite DB -> FTS returns BUSY -> verify_candidates refuses fail-closed.
    lock_conn = sqlite3.connect(db_path, timeout=0, isolation_level=None)
    try:
        lock_conn.execute("BEGIN EXCLUSIVE")
        busy_env = fts.query(
            db_path,
            "amber",
            source_identity=anchor.source_identity,
            generation=anchor.generation,
            policy_sha256=policy_sha,
            log_end=anchor.boundary_offset,
            boundary_sha256=anchor.boundary_sha256,
        )
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()
    assert busy_env["index_state"] == "BUSY"
    with pytest.raises(direct.FilteredDirectRefused) as exc_busy:
        direct.verify_candidates(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=busy_env,
            reference_time_utc=_REF_TIME,
        )
    assert exc_busy.value.code == "index_not_ready_busy"


def test_empty_query_not_found_out_of_scope_and_cap_three(tmp_path: Path) -> None:
    log_path = tmp_path / "syn_join_cap3.jsonl"
    db_path = tmp_path / "syn_join_cap3.sqlite"
    events = [
        _make_event(agent="codex-lead-1", message=f"obsidian shared token item {i}")
        for i in range(5)
    ]
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-c-id", generation="syn-c-gen")
    policy = direct.build_default_five_builder_policy()
    policy_sha = policy.policy_sha256()

    fts.build(
        db_path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy_sha,
        boundary_sha256=anchor.boundary_sha256,
        rows=_screened_fts_rows(records),
    )

    # Empty query refused by FTS fail-closed.
    with pytest.raises(fts.Refused) as exc_empty:
        fts.query(
            db_path,
            "",
            source_identity=anchor.source_identity,
            generation=anchor.generation,
            policy_sha256=policy_sha,
            log_end=anchor.boundary_offset,
            boundary_sha256=anchor.boundary_sha256,
        )
    assert exc_empty.value.reason == "unknown"

    # Non-matching term -> empty READY envelope -> NOT_FOUND.
    miss_env = fts.query(
        db_path,
        "nonexistenttermxyz",
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy_sha,
        log_end=anchor.boundary_offset,
        boundary_sha256=anchor.boundary_sha256,
    )
    assert miss_env["index_state"] == "READY"
    assert miss_env["candidates"] == []
    res_miss = direct.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        candidate_envelope=miss_env,
        reference_time_utc=_REF_TIME,
    )
    assert res_miss["status"] == "NOT_FOUND"
    assert res_miss["results"] == []

    # 5 FTS hits -> verify_candidates strictly caps final canonical verification at 3 rows.
    hit5_env = fts.query(
        db_path,
        "obsidian",
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy_sha,
        log_end=anchor.boundary_offset,
        boundary_sha256=anchor.boundary_sha256,
    )
    assert len(hit5_env["candidates"]) == 5
    res_cap3 = direct.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        candidate_envelope=hit5_env,
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_cap3["status"] == "FOUND"
    assert len(res_cap3["results"]) == 3
    assert [h["source_offset"] for h in res_cap3["results"]] == [
        records[0]["source_offset"],
        records[1]["source_offset"],
        records[2]["source_offset"],
    ]

    # Requesting >3 results is refused fail-closed.
    with pytest.raises(direct.FilteredDirectRefused) as exc_cap4:
        direct.verify_candidates(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=hit5_env,
            reference_time_utc=_REF_TIME,
            max_results=4,
        )
    assert exc_cap4.value.code == "max_results_invalid"

    # Authorized RCO reader requesting "own" gets explicit OUT_OF_SCOPE (never leaks builders).
    res_rco_own = direct.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="claude-rco-1",
        reader_scope="own",
        candidate_envelope=hit5_env,
        reference_time_utc=_REF_TIME,
    )
    assert res_rco_own["status"] == "OUT_OF_SCOPE"
    assert res_rco_own["results"] == []
    assert res_rco_own["rco_clearance_inferred"] is False
