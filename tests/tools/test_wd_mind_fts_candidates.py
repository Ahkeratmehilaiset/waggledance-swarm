# SPDX-License-Identifier: BUSL-1.1
"""Synthetic checks that an old FTS file does not stay eligible.

Identifier screening can change while the policy digest stays the same.
``exact_tier_v3`` and ``exact_tier_v2`` are then stale posting lists, not a current index.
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


_REF = "2026-12-30T12:10:00Z"
_PUBLIC_ENVELOPE = frozenset(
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


def _event(agent: str, message: str) -> dict:
    return {
        "ts_utc": "2026-12-30T12:00:00Z",
        "agent": agent,
        "type": "message",
        "task_id": "syn-index-1",
        "status": "info",
        "to": "codex-tools-1",
        "role": "builder",
        "message": message,
        "payload": {},
    }


def _write_log(path: Path, events: list[dict]) -> list[dict]:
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
                "text": event["message"],
                "screened": True,
                "event": event,
            }
        )
        offset += len(raw)
    path.write_bytes(b"".join(chunks))
    return records


def _policy(*removed: str) -> direct.FilteredDirectPolicy:
    return direct.build_default_five_builder_policy(
        identifier_terms=("acct-7741",),
        removed_source_refs=removed,
    )


def _query(db: Path, text: str, anchor: direct.SourceAnchor, policy: direct.FilteredDirectPolicy) -> dict:
    return fts.query(
        db,
        text,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        policy_sha256=policy.policy_sha256(),
        log_end=anchor.boundary_offset,
        boundary_sha256=anchor.boundary_sha256,
    )


def _path_name(anchor: direct.SourceAnchor, policy: direct.FilteredDirectPolicy, version: str) -> str:
    reference_ns, _ = direct._parse_utc_timestamp(_REF, "reference_time_invalid")
    min_age = direct.MIN_ELIGIBLE_AGE_SECONDS
    binding = {
        "schema": fts.SCHEMA,
        "internal_format_version": version,
        "source_identity": anchor.source_identity,
        "generation": anchor.generation,
        "boundary_offset": anchor.boundary_offset,
        "boundary_sha256": anchor.boundary_sha256,
        "policy_sha256": policy.policy_sha256(),
        "eligibility_reference_ns": reference_ns,
        "min_eligible_age_seconds": min_age,
        "eligibility_cutoff_ns": reference_ns - (min_age * direct._NS_PER_SECOND),
    }
    encoded = json.dumps(binding, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "wd-mind-fts-" + hashlib.sha256(encoded).hexdigest()[:32] + ".sqlite3"


def test_current_build_drops_the_hidden_identifier_and_keeps_the_public_envelope(tmp_path: Path) -> None:
    assert fts.SCHEMA == "wd.mind-candidate-offsets.v1"
    assert fts.INTERNAL_FORMAT_VERSION == "exact_tier_v4"
    events = [
        _event("codex-lead-1", "visible builder notice"),
        _event("codex-tools-1", "hidden acct-\u200b7741 marker"),
    ]
    log_path = tmp_path / "syn.jsonl"
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-index-id", generation="syn-index-gen")
    policy = _policy()
    same = _policy()
    assert policy.policy_sha256() == same.policy_sha256()
    prepared = direct.prepare_screened_index_rows(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=_REF,
    )
    assert [row["text"] for row in prepared] == ["visible builder notice"]

    db_path = tmp_path / "current.sqlite3"
    fts.build_screened(
        db_path,
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=_REF,
    )
    visible = _query(db_path, "visible", anchor, policy)
    assert set(visible) == _PUBLIC_ENVELOPE
    assert visible["schema"] == fts.SCHEMA and visible["authority"] == "none"
    assert visible["index_state"] == "READY"
    assert visible["candidates"] == [
        {"source_offset": records[0]["source_offset"], "source_length": records[0]["source_length"]}
    ]
    hidden = _query(db_path, "hidden", anchor, policy)
    assert hidden["index_state"] == "READY" and hidden["candidates"] == []
    found = direct.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="codex-lead-1",
        reader_scope="builders_shared",
        query="hidden",
        reference_time_utc=_REF,
    )
    assert found["status"] == "NOT_FOUND" and found["results"] == []
    assert found["authority"] == "none" and found["raw_fallback_used"] is False
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0) as conn:
        stored = conn.execute("SELECT internal_format_version FROM meta").fetchone()
    assert stored == ("exact_tier_v4",)


def test_v2_file_and_its_old_path_no_longer_qualify(tmp_path: Path) -> None:
    events = [
        _event("codex-lead-1", "visible builder notice"),
        _event("codex-tools-1", "hidden acct-\u200b7741 marker"),
    ]
    log_path = tmp_path / "syn.jsonl"
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-index-id", generation="syn-index-gen")
    policy = _policy()
    db_path = tmp_path / "stale-exact-tier-v2.sqlite3"
    fts.build(
        db_path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy.policy_sha256(),
        boundary_sha256=anchor.boundary_sha256,
        rows=[{key: row[key] for key in ("source_offset", "source_length", "text", "screened")} for row in records],
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE meta SET internal_format_version = 'exact_tier_v3'")
    refused_v3 = _query(db_path, "hidden", anchor, policy)
    assert refused_v3["index_state"] == "REBUILD_REQUIRED" and refused_v3["candidates"] == []
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE meta SET internal_format_version = 'exact_tier_v2'")
    refused = _query(db_path, "hidden", anchor, policy)
    assert set(refused) == _PUBLIC_ENVELOPE
    assert refused["index_state"] == "REBUILD_REQUIRED"
    assert refused["candidates"] == []
    assert refused["authority"] == "none" and refused["schema"] == fts.SCHEMA

    directory = tmp_path / "kept"
    directory.mkdir()
    kept = directory / db_path.name
    kept.write_bytes(db_path.read_bytes())
    with pytest.raises(direct.FilteredDirectRefused) as exc:
        fts.query_fresh_verified(
            directory,
            "hidden",
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            reference_time_utc=_REF,
        )
    assert exc.value.code == "index_not_ready_rebuild_required"
    live = fts.fresh_screened_index_path(
        directory,
        anchor=anchor,
        policy=policy,
        reference_time_utc=_REF,
    )
    assert live.name == _path_name(anchor, policy, "exact_tier_v4")
    assert live.name != _path_name(anchor, policy, "exact_tier_v3")
    assert live.name != _path_name(anchor, policy, "exact_tier_v2")
    assert live.name != kept.name
    assert not live.exists()


def test_removed_ref_still_refuses_the_previous_index(tmp_path: Path) -> None:
    event = _event("codex-lead-1", "visible builder notice")
    log_path = tmp_path / "syn.jsonl"
    records = _write_log(log_path, [event])
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-index-id", generation="syn-index-gen")
    policy = _policy()
    removed = _policy(direct.canonical_event_sha256(event))
    assert removed.policy_sha256() != policy.policy_sha256()
    db_path = tmp_path / "current.sqlite3"
    fts.build_screened(
        db_path,
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=_REF,
    )
    env = _query(db_path, "visible", anchor, removed)
    assert env["index_state"] == "REBUILD_REQUIRED" and env["candidates"] == []
    assert set(env) == _PUBLIC_ENVELOPE
    assert records[0]["source_offset"] == 0
