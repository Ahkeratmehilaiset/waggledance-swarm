# SPDX-License-Identifier: BUSL-1.1
"""Synthetic unit tests for tools/wd_mind_filtered_direct.py.

All tests run strictly against temporary synthetic JSONL fixtures (never the
live bridge log) and verify:
- exact five-builder source allowlist (Lead, Tools, Fable, Gemini, Grok),
- separate reader lane / reader scope enforcement and fail-closed unknown denial,
- strict exclusion of RCO authors, RCO-addressed routes, and review verdicts,
- never inferring RCO clearance from missing RCO events,
- exclusion of removed_source_refs (policy + appended tail withdrawals) and quarantine,
- targeted PII/secret filtering while preserving long code identifiers, Finnish
  compounds, micro-signs, emojis, Git SHAs, and Finnish prose ("token on ..."),
- strictly offset-only returned hits (no rank_score, no content) capped at 1..3 rows,
- independent caller SourceAnchor verification (never trusting index digest alone),
- fail-closed refusal with zero raw-search fallback on tampering or non-READY states.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_mind_filtered_direct as mod


def _make_event(
    *,
    agent: str = "codex-lead-1",
    event_type: str = "message",
    message: str = "synthetic builder message",
    ts_utc: str = "2026-12-30T12:00:00Z",
    to: str = "codex-tools-1",
    task_id: str = "syn-task-1",
    status: str = "info",
    role: str = "builder",
    payload: dict | None = None,
    extra: dict | None = None,
) -> dict:
    row = {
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
    if extra:
        row.update(extra)
    return row


def _write_synthetic_log(path: Path, events: list[dict]) -> list[dict]:
    """Write synthetic JSONL and return per-row offset, length, and canonical sha256."""
    meta: list[dict] = []
    offset = 0
    chunks: list[bytes] = []
    for event in events:
        line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        chunks.append(line)
        meta.append(
            {
                "source_offset": offset,
                "source_length": len(line),
                "source_event_sha256": mod.canonical_event_sha256(event),
            }
        )
        offset += len(line)
    path.write_bytes(b"".join(chunks))
    return meta


def test_five_builder_allowlist_and_strict_offset_only_hits(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_builders.jsonl"
    events = [
        _make_event(agent="codex-lead-1", message="Lead fixed wd_bridge_mind_session.py in 420 µs ✅", ts_utc="2026-12-30T12:00:01Z"),
        _make_event(agent="codex-tools-1", message="Tools checked create_selected_row_resolver jatkuvuushälytys", ts_utc="2026-12-30T12:00:02Z"),
        _make_event(agent="fable-5", message="Fable verified token on validi commit 5256bf3b7b078baf599875e56b2b50e1e1abd87e", ts_utc="2026-12-30T12:00:03Z"),
        _make_event(agent="gemini-build-1", message="Gemini added wd_mind_filtered_direct.py tarkistussummavirhe check", ts_utc="2026-12-30T12:00:04Z"),
        _make_event(agent="grok-build-1", message="Grok drafted wd_mind_fts_candidates.py offset-only proposal", ts_utc="2026-12-30T12:00:05Z"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-file-1", generation="syn-gen-1")
    policy = mod.build_default_five_builder_policy()

    assert policy.source_authors == frozenset(
        ("codex-lead-1", "codex-tools-1", "fable-5", "gemini-build-1", "grok-build-1")
    )

    # All five builders searchable via builders_shared; long identifiers, Finnish compounds, µs, emoji, SHA preserved.
    for idx, query in enumerate(
        (
            "wd_bridge_mind_session.py",
            "create_selected_row_resolver jatkuvuushälytys",
            "5256bf3b7b078baf599875e56b2b50e1e1abd87e",
            "tarkistussummavirhe",
            "wd_mind_fts_candidates.py",
        )
    ):
        res = mod.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            query=query,
            max_results=3,
        )
        assert res["schema"] == mod.SCHEMA_RESULT
        assert res["authority"] == "none"
        assert res["raw_fallback_used"] is False
        assert res["rco_clearance_inferred"] is False
        assert res["rco_events_excluded_by_policy"] is True
        assert res["status"] == "FOUND"
        assert len(res["results"]) == 1
        hit = res["results"][0]
        # Strictly offset-only verified reference: no rank_score, no content, no agent/task metadata.
        assert set(hit) == {"source_offset", "source_length", "source_event_sha256", "verification"}
        assert hit["source_offset"] == meta[idx]["source_offset"]
        assert hit["source_length"] == meta[idx]["source_length"]
        assert hit["source_event_sha256"] == meta[idx]["source_event_sha256"]
        assert hit["verification"] == "CANONICAL_ROW_VERIFIED"


def test_separate_reader_scope_and_rco_out_of_scope(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_scopes.jsonl"
    events = [
        _make_event(agent="codex-lead-1", message="alpha unique lead topic"),
        _make_event(agent="gemini-build-1", message="alpha unique gemini topic"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-file-2", generation="syn-gen-2")
    policy = mod.build_default_five_builder_policy()

    # Own scope for gemini-build-1 returns ONLY gemini's row.
    res_own = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="own",
        query="alpha",
    )
    assert res_own["status"] == "FOUND"
    assert [h["source_offset"] for h in res_own["results"]] == [meta[1]["source_offset"]]

    # Authorized RCO reader requesting "own" gets explicit OUT_OF_SCOPE (never leaks builders, never claims NOT_FOUND).
    res_rco_own = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="claude-rco-1",
        reader_scope="own",
        query="alpha",
    )
    assert res_rco_own["status"] == "OUT_OF_SCOPE"
    assert res_rco_own["results"] == []
    assert res_rco_own["rco_clearance_inferred"] is False

    # Unauthorized reader scope fails closed.
    restricted_policy = mod.build_default_five_builder_policy(
        reader_permissions={"gemini-build-1": ("own",)},
    )
    with pytest.raises(mod.FilteredDirectRefused) as exc_info:
        mod.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=restricted_policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            query="alpha",
        )
    assert exc_info.value.code == "reader_unauthorized"

    # Unknown reader lane or unknown scope fails closed.
    with pytest.raises(mod.FilteredDirectRefused) as exc_unknown:
        mod.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="unknown-lane-9",
            reader_scope="own",
            query="alpha",
        )
    assert exc_unknown.value.code == "reader_unknown"


def test_rco_authors_routes_and_verdicts_strictly_excluded(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_rco.jsonl"
    events = [
        _make_event(agent="claude-rco-1", to="codex-lead-1", message="zebra rco author row"),
        _make_event(agent="claude-rco-2", to="codex-lead-1", message="zebra rco2 author row"),
        _make_event(agent="codex-lead-1", to="claude-rco-1", message="zebra builder to rco1 route"),
        _make_event(agent="codex-tools-1", to="gemini-build-1,claude-rco-2", message="zebra multi-to with rco2"),
        _make_event(agent="fable-5", to="codex-lead-1", status="rco_pass", message="zebra review status"),
        _make_event(agent="fable-5", to="codex-lead-1", payload={"verdict": "PASS"}, message="zebra review payload"),
        _make_event(agent="codex-lead-1", to="codex-tools-1", role="rco", message="zebra rco role"),
        _make_event(agent="grok-build-1", to="codex-lead-1", message="zebra clean builder row"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-file-3", generation="syn-gen-3")
    policy = mod.build_default_five_builder_policy()

    res = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="codex-lead-1",
        reader_scope="builders_shared",
        query="zebra",
    )
    assert res["status"] == "FOUND"
    assert len(res["results"]) == 1
    assert res["results"][0]["source_offset"] == meta[7]["source_offset"]
    assert res["rco_clearance_inferred"] is False

    # Policy itself refuses any attempt to include an RCO in source_authors.
    with pytest.raises(mod.FilteredDirectRefused) as exc_info:
        mod.FilteredDirectPolicy(
            source_authors=frozenset(("codex-lead-1", "claude-rco-1")),
            reader_permissions={"codex-lead-1": frozenset(("own",))},
        )
    assert exc_info.value.code == "policy_source_author_forbidden"


def test_removed_source_refs_quarantine_and_pii_secrets_excluded(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_filters.jsonl"
    events = [
        _make_event(agent="codex-lead-1", message="quartz withdrawn row"),
        _make_event(agent="codex-tools-1", task_id="quarantined-task", message="quartz quarantined task row"),
        _make_event(agent="fable-5", status="quarantined", message="quartz quarantined status row"),
        _make_event(agent="gemini-build-1", payload={"quarantined": True}, message="quartz quarantined payload"),
        _make_event(agent="grok-build-1", message="quartz secret sk-1234567890abcdef"),
        _make_event(agent="codex-lead-1", message="quartz api_key=my_real_secret_value"),
        _make_event(agent="codex-tools-1", message="quartz contact alice@example.com"),
        _make_event(agent="fable-5", message="quartz path C:\\Users\\someone\\secrets.txt"),
        _make_event(agent="gemini-build-1", message="quartz private name HiddenOperatorTerm"),
        _make_event(agent="grok-build-1", message="quartz PRIVATE_MARKER leak"),
        _make_event(agent="codex-lead-1", message="quartz heldout answer_key row"),
        _make_event(agent="codex-tools-1", message="quartz FI2112345600000785 iban row"),
        _make_event(agent="gemini-build-1", message="quartz clean builder message token on ok 12 µs"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-file-4", generation="syn-gen-4")
    policy = mod.build_default_five_builder_policy(
        removed_source_refs=(meta[0]["source_event_sha256"],),
        quarantined_task_ids=("quarantined-task",),
        identifier_terms=("HiddenOperatorTerm",),
    )

    res = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="quartz",
    )
    assert res["status"] == "FOUND"
    assert len(res["results"]) == 1
    assert res["results"][0]["source_offset"] == meta[-1]["source_offset"]


def test_verify_candidates_enforces_independent_anchor_offset_only_and_tail_withdrawal(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_candidates.jsonl"
    base_events = [
        _make_event(agent="codex-lead-1", message="cobalt hit one"),
        _make_event(agent="codex-tools-1", message="cobalt hit two withdrawn in tail"),
        _make_event(agent="claude-rco-1", message="cobalt forbidden rco row"),
        _make_event(agent="gemini-build-1", message="cobalt hit three"),
        _make_event(agent="grok-build-1", message="cobalt hit four beyond 3 cap"),
    ]
    meta = _write_synthetic_log(log_path, base_events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-file-5", generation="syn-gen-5")
    policy = mod.build_default_five_builder_policy()

    # Append a tail row withdrawing base_events[1] AFTER anchor.boundary_offset.
    tail_event = _make_event(
        agent="codex-lead-1",
        status="decision",
        message="withdraw row two",
        payload={"removed_source_refs": [meta[1]["source_event_sha256"]]},
    )
    tail_bytes = (json.dumps(tail_event, separators=(",", ":")) + "\n").encode("utf-8")
    with log_path.open("ab") as handle:
        handle.write(tail_bytes)

    envelope = {
        "schema": mod.SCHEMA_CANDIDATES,
        "authority": "none",
        "source_identity": "syn-file-5",
        "generation": "syn-gen-5",
        "indexed_end_offset": anchor.boundary_offset,
        "policy_sha256": policy.policy_sha256(),
        "index_state": "READY",
        "candidates": [
            {"source_offset": meta[0]["source_offset"], "source_length": meta[0]["source_length"]},
            {"source_offset": meta[1]["source_offset"], "source_length": meta[1]["source_length"]},
            {"source_offset": meta[2]["source_offset"], "source_length": meta[2]["source_length"]},
            {"source_offset": meta[3]["source_offset"], "source_length": meta[3]["source_length"]},
        ],
    }

    res = mod.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        candidate_envelope=envelope,
        max_results=3,
    )
    # Final canonical verification capped at first 3 candidates:
    # meta[0] passes; meta[1] dropped by tail withdrawal; meta[2] dropped by RCO exclusion.
    assert res["status"] == "FOUND"
    assert res["coverage"]["uncovered_tail_bytes"] == len(tail_bytes)
    assert [h["source_offset"] for h in res["results"]] == [meta[0]["source_offset"]]

    # Rejects rank_score or content inside candidate item (strictly offset-only).
    bad_envelope = dict(envelope)
    bad_envelope["candidates"] = [
        {"source_offset": meta[0]["source_offset"], "source_length": meta[0]["source_length"], "rank_score": 0.9}
    ]
    with pytest.raises(mod.FilteredDirectRefused) as exc_rank:
        mod.verify_candidates(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=bad_envelope,
        )
    assert exc_rank.value.code == "candidate_item_keys_invalid"

    # Rejects non-READY index states fail-closed (no raw fallback).
    for state in ("STALE_TAIL", "REBUILD_REQUIRED", "BUSY"):
        stale_env = dict(envelope, index_state=state)
        with pytest.raises(mod.FilteredDirectRefused) as exc_state:
            mod.verify_candidates(
                source_path=log_path,
                anchor=anchor,
                policy=policy,
                reader_lane="gemini-build-1",
                reader_scope="builders_shared",
                candidate_envelope=stale_env,
            )
        assert exc_state.value.code == f"index_not_ready_{state.lower()}"

    # Tampered source bytes fail closed even if an index claims a matching boundary_sha256.
    tampered_anchor = mod.SourceAnchor(
        source_identity="syn-file-5",
        generation="syn-gen-5",
        boundary_offset=anchor.boundary_offset,
        boundary_sha256=hashlib.sha256(b"tampered").hexdigest(),
    )
    tampered_env = dict(envelope, boundary_sha256=tampered_anchor.boundary_sha256)
    with pytest.raises(mod.FilteredDirectRefused) as exc_tamper:
        mod.verify_candidates(
            source_path=log_path,
            anchor=tampered_anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=tampered_env,
        )
    assert exc_tamper.value.code == "boundary_mismatch"


def test_max_results_cap_and_live_path_refusal(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_cap.jsonl"
    events = [_make_event(agent="codex-lead-1", message=f"amber row {i}") for i in range(5)]
    _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-file-6", generation="syn-gen-6")
    policy = mod.build_default_five_builder_policy()

    with pytest.raises(mod.FilteredDirectRefused) as exc_cap:
        mod.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            query="amber",
            max_results=4,
        )
    assert exc_cap.value.code == "max_results_invalid"

    # Synthetic-only guard refuses any path matching .agent-bridge/shared/events.jsonl.
    fake_live = tmp_path / ".agent-bridge" / "shared" / "events.jsonl"
    fake_live.parent.mkdir(parents=True, exist_ok=True)
    fake_live.write_bytes(b"")
    with pytest.raises(mod.FilteredDirectRefused) as exc_live:
        mod.compute_source_anchor(fake_live, source_identity="live", generation="live")
    assert exc_live.value.code == "live_log_forbidden"


def test_deny_unknown_types_and_bool_int_confusion(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_unknowns.jsonl"
    events = [
        _make_event(agent="unknown-agent-x", message="obsidian unknown agent"),
        _make_event(agent="codex-lead-1", event_type="unknown_type", message="obsidian unknown type"),
        _make_event(agent="codex-lead-1", ts_utc="not-a-timestamp", message="obsidian bad ts"),
        _make_event(agent="codex-lead-1", extra={"payload": "not-a-dict"}, message="obsidian bad payload"),
        _make_event(agent="codex-lead-1", message="obsidian valid builder row"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-file-7", generation="syn-gen-7")
    policy = mod.build_default_five_builder_policy()

    res = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="codex-lead-1",
        reader_scope="builders_shared",
        query="obsidian",
    )
    assert res["status"] == "FOUND"
    assert [h["source_offset"] for h in res["results"]] == [meta[-1]["source_offset"]]

    # Boolean max_results must be refused (type(True) is not int).
    with pytest.raises(mod.FilteredDirectRefused) as exc_bool:
        mod.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            query="obsidian",
            max_results=True,  # type: ignore[arg-type]
        )
    assert exc_bool.value.code == "max_results_invalid"


def test_verify_bare_candidate_offsets_for_fts_handoff(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_fts_offsets.jsonl"
    events = [
        _make_event(agent="grok-build-1", message="fts bare offset row one"),
        _make_event(agent="claude-rco-2", message="fts bare offset rco excluded"),
        _make_event(agent="gemini-build-1", message="fts bare offset row three"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-fts-1", generation="syn-fts-gen-1")
    policy = mod.build_default_five_builder_policy()

    res = mod.verify_candidate_offsets(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="grok-build-1",
        reader_scope="builders_shared",
        offsets=[meta[0]["source_offset"], meta[1]["source_offset"], meta[2]["source_offset"]],
        max_results=3,
    )
    assert res["status"] == "FOUND"
    assert [h["source_offset"] for h in res["results"]] == [meta[0]["source_offset"], meta[2]["source_offset"]]
    assert [h["source_length"] for h in res["results"]] == [meta[0]["source_length"], meta[2]["source_length"]]
    assert [h["source_event_sha256"] for h in res["results"]] == [
        meta[0]["source_event_sha256"],
        meta[2]["source_event_sha256"],
    ]


