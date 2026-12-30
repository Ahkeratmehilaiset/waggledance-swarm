# SPDX-License-Identifier: BUSL-1.1
"""Synthetic unit tests for tools/wd_mind_filtered_direct.py.

All tests run strictly against temporary synthetic JSONL fixtures (never the
live bridge log) and verify:
- exact five-builder source allowlist (Lead, Tools, Fable, Gemini, Grok),
- separate reader lane / reader scope enforcement and fail-closed unknown denial,
- strict exclusion of RCO authors, RCO-addressed routes, and review verdicts,
- never inferring RCO clearance from missing RCO events,
- identical in-prefix + appended tail withdrawal checks in BOTH direct search
  and candidate verification (including malicious offsets),
- fail-closed refusal on malformed revocation records in BOTH APIs,
- single-open-handle verified prefix binding (zero reopen TOCTOU on selected rows),
- deterministic 60-second quarantine age enforcement using trusted reference clock
  in BOTH APIs (59s excluded, 60s eligible, future excluded, invalid clock refused),
- targeted PII/secret filtering while preserving long code identifiers, Finnish
  compounds, micro-signs, emojis, Git SHAs, and Finnish prose ("token on ..."),
- strictly offset-only returned hits (no rank_score, no content) capped at 1..3 rows,
- independent caller SourceAnchor verification (never trusting index digest alone),
- fail-closed refusal with zero raw-search fallback on tampering or non-READY states.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_mind_filtered_direct as mod

# Deterministic trusted reference clock: 5 minutes after default 12:00:00Z event ts.
_REF_TIME = "2026-12-30T12:05:00Z"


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
            reference_time_utc=_REF_TIME,
            max_results=3,
        )
        assert res["schema"] == mod.SCHEMA_RESULT
        assert res["authority"] == "none"
        assert res["raw_fallback_used"] is False
        assert res["rco_clearance_inferred"] is False
        assert res["rco_events_excluded_by_policy"] is True
        assert res["status"] == "FOUND"
        assert res["coverage"]["min_eligible_age_seconds"] == 60
        assert len(res["results"]) == 1
        hit = res["results"][0]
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

    res_own = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="own",
        query="alpha",
        reference_time_utc=_REF_TIME,
    )
    assert res_own["status"] == "FOUND"
    assert [h["source_offset"] for h in res_own["results"]] == [meta[1]["source_offset"]]

    res_rco_own = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="claude-rco-1",
        reader_scope="own",
        query="alpha",
        reference_time_utc=_REF_TIME,
    )
    assert res_rco_own["status"] == "OUT_OF_SCOPE"
    assert res_rco_own["results"] == []
    assert res_rco_own["rco_clearance_inferred"] is False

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
            reference_time_utc=_REF_TIME,
        )
    assert exc_info.value.code == "reader_unauthorized"

    with pytest.raises(mod.FilteredDirectRefused) as exc_unknown:
        mod.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="unknown-lane-9",
            reader_scope="own",
            query="alpha",
            reference_time_utc=_REF_TIME,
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
        reference_time_utc=_REF_TIME,
    )
    assert res["status"] == "FOUND"
    assert len(res["results"]) == 1
    assert res["results"][0]["source_offset"] == meta[7]["source_offset"]
    assert res["rco_clearance_inferred"] is False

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
        reference_time_utc=_REF_TIME,
    )
    assert res["status"] == "FOUND"
    assert len(res["results"]) == 1
    assert res["results"][0]["source_offset"] == meta[-1]["source_offset"]


def test_in_prefix_and_tail_withdrawals_identical_in_both_apis(tmp_path: Path) -> None:
    """Regression for 78f5de699: verify_candidates must enforce BOTH in-prefix and tail withdrawals."""
    log_path = tmp_path / "synthetic_withdrawals.jsonl"
    row_keep = _make_event(agent="codex-lead-1", message="cobalt surviving builder row")
    row_prefix_withdrawn = _make_event(agent="codex-tools-1", message="cobalt withdrawn inside prefix")
    row_tail_withdrawn = _make_event(agent="fable-5", message="cobalt withdrawn in tail")
    prefix_withdrawal_event = _make_event(
        agent="codex-lead-1",
        status="decision",
        message="withdraw second row inside verified prefix",
        payload={"removed_source_refs": [mod.canonical_event_sha256(row_prefix_withdrawn)]},
    )
    base_events = [row_keep, row_prefix_withdrawn, row_tail_withdrawn, prefix_withdrawal_event]
    meta = _write_synthetic_log(log_path, base_events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-w-1", generation="syn-w-gen-1")
    policy = mod.build_default_five_builder_policy()

    # Append a tail withdrawal targeting row_tail_withdrawn after anchor.boundary_offset.
    tail_event = _make_event(
        agent="codex-lead-1",
        status="decision",
        message="withdraw third row in appended tail",
        payload={"withdrawn_event_sha256": meta[2]["source_event_sha256"]},
    )
    tail_bytes = (json.dumps(tail_event, separators=(",", ":")) + "\n").encode("utf-8")
    with log_path.open("ab") as handle:
        handle.write(tail_bytes)

    # 1. Direct search excludes BOTH in-prefix withdrawn and tail withdrawn rows.
    res_direct = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="cobalt",
        reference_time_utc=_REF_TIME,
    )
    assert res_direct["status"] == "FOUND"
    assert [h["source_offset"] for h in res_direct["results"]] == [meta[0]["source_offset"]]

    # 2. Malicious candidate envelope proposing BOTH withdrawn offsets + surviving offset.
    envelope = {
        "schema": mod.SCHEMA_CANDIDATES,
        "authority": "none",
        "source_identity": "syn-w-1",
        "generation": "syn-w-gen-1",
        "indexed_end_offset": anchor.boundary_offset,
        "policy_sha256": policy.policy_sha256(),
        "index_state": "READY",
        "candidates": [
            {"source_offset": meta[1]["source_offset"], "source_length": meta[1]["source_length"]},
            {"source_offset": meta[2]["source_offset"], "source_length": meta[2]["source_length"]},
            {"source_offset": meta[0]["source_offset"], "source_length": meta[0]["source_length"]},
        ],
    }
    res_cand = mod.verify_candidates(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        candidate_envelope=envelope,
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_cand["status"] == "FOUND"
    assert res_cand["coverage"]["uncovered_tail_bytes"] == len(tail_bytes)
    assert [h["source_offset"] for h in res_cand["results"]] == [meta[0]["source_offset"]]


def test_malformed_revocations_fail_closed_in_both_apis(tmp_path: Path) -> None:
    """Regression: malformed revocation records must fail closed, never be ignored."""
    bad_payloads = [
        {"removed_source_refs": "not-a-list"},
        {"removed_source_refs": ["not-a-64-hex-digest"]},
        {"withdrawn_event_sha256": 12345},
        {"withdrawn_event_sha256": "deadbeef"},
    ]
    policy = mod.build_default_five_builder_policy()

    for idx, bad_payload in enumerate(bad_payloads):
        log_path = tmp_path / f"synthetic_bad_rev_{idx}.jsonl"
        events = [
            _make_event(agent="codex-lead-1", message="sapphire valid row"),
            _make_event(agent="codex-lead-1", message="malformed revocation", payload=bad_payload),
        ]
        meta = _write_synthetic_log(log_path, events)
        anchor = mod.compute_source_anchor(log_path, source_identity=f"syn-rev-{idx}", generation="gen-1")

        with pytest.raises(mod.FilteredDirectRefused) as exc_direct:
            mod.search_filtered_direct(
                source_path=log_path,
                anchor=anchor,
                policy=policy,
                reader_lane="gemini-build-1",
                reader_scope="builders_shared",
                query="sapphire",
                reference_time_utc=_REF_TIME,
            )
        assert exc_direct.value.code == "malformed_revocation_record"

        with pytest.raises(mod.FilteredDirectRefused) as exc_cand:
            mod.verify_candidate_offsets(
                source_path=log_path,
                anchor=anchor,
                policy=policy,
                reader_lane="gemini-build-1",
                reader_scope="builders_shared",
                offsets=[meta[0]["source_offset"]],
                reference_time_utc=_REF_TIME,
            )
        assert exc_cand.value.code == "malformed_revocation_record"


def test_sixty_second_quarantine_age_enforced_in_both_apis(tmp_path: Path) -> None:
    """Regression: enforce >=60s quarantine age against deterministic trusted reference clock."""
    log_path = tmp_path / "synthetic_age.jsonl"
    ref_dt = datetime(2026, 12, 30, 12, 10, 0, tzinfo=timezone.utc)
    events = [
        # Exactly 60s old -> ELIGIBLE.
        _make_event(agent="codex-lead-1", ts_utc="2026-12-30T12:09:00Z", message="topaz exactly sixty seconds"),
        # 59s old -> EXCLUDED (inside 60s quarantine window).
        _make_event(agent="codex-tools-1", ts_utc="2026-12-30T12:09:01Z", message="topaz fifty nine seconds"),
        # 1s in future -> EXCLUDED (future timestamp).
        _make_event(agent="fable-5", ts_utc="2026-12-30T12:10:01Z", message="topaz future timestamp"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-age-1", generation="syn-age-gen-1")
    policy = mod.build_default_five_builder_policy()

    # Both direct search and candidate verification must return ONLY the >=60s row.
    res_direct = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="topaz",
        reference_time_utc=ref_dt,
    )
    assert res_direct["status"] == "FOUND"
    assert [h["source_offset"] for h in res_direct["results"]] == [meta[0]["source_offset"]]

    res_cand = mod.verify_candidate_offsets(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        offsets=[meta[0]["source_offset"], meta[1]["source_offset"], meta[2]["source_offset"]],
        reference_time_utc=ref_dt,
    )
    assert res_cand["status"] == "FOUND"
    assert [h["source_offset"] for h in res_cand["results"]] == [meta[0]["source_offset"]]

    # Naive or non-UTC reference_time_utc fails closed in both APIs.
    naive_dt = datetime(2026, 12, 30, 12, 10, 0)
    non_utc_dt = datetime(2026, 12, 30, 14, 10, 0, tzinfo=timezone(timedelta(hours=2)))
    for bad_ref in (naive_dt, non_utc_dt, "not-a-time"):
        with pytest.raises(mod.FilteredDirectRefused) as exc_d:
            mod.search_filtered_direct(
                source_path=log_path,
                anchor=anchor,
                policy=policy,
                reader_lane="gemini-build-1",
                reader_scope="builders_shared",
                query="topaz",
                reference_time_utc=bad_ref,  # type: ignore[arg-type]
            )
        assert exc_d.value.code == "reference_time_invalid"

        with pytest.raises(mod.FilteredDirectRefused) as exc_c:
            mod.verify_candidate_offsets(
                source_path=log_path,
                anchor=anchor,
                policy=policy,
                reader_lane="gemini-build-1",
                reader_scope="builders_shared",
                offsets=[meta[0]["source_offset"]],
                reference_time_utc=bad_ref,  # type: ignore[arg-type]
            )
        assert exc_c.value.code == "reference_time_invalid"

    # Cannot weaken quarantine below 60 seconds.
    with pytest.raises(mod.FilteredDirectRefused) as exc_age:
        mod.verify_candidate_offsets(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            offsets=[meta[0]["source_offset"]],
            reference_time_utc=ref_dt,
            min_eligible_age_seconds=59,
        )
    assert exc_age.value.code == "min_eligible_age_invalid"


def test_verified_prefix_binding_opens_source_once_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: selected rows must slice verified prefix bytes (zero source reopen TOCTOU)."""
    log_path = tmp_path / "synthetic_single_open.jsonl"
    events = [_make_event(agent="codex-lead-1", message="emerald single open check")]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-open-1", generation="syn-open-gen-1")
    policy = mod.build_default_five_builder_policy()

    real_open = Path.open
    open_calls: list[Path] = []

    def counting_open(self: Path, *args, **kwargs):
        if self == log_path:
            open_calls.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)

    res_direct = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="emerald",
        reference_time_utc=_REF_TIME,
    )
    assert res_direct["status"] == "FOUND"
    assert len(open_calls) == 1

    open_calls.clear()
    res_cand = mod.verify_candidate_offsets(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        offsets=[meta[0]["source_offset"]],
        reference_time_utc=_REF_TIME,
    )
    assert res_cand["status"] == "FOUND"
    assert len(open_calls) == 1


def test_verify_candidates_rejects_rank_score_non_ready_and_tampered_anchor(tmp_path: Path) -> None:
    log_path = tmp_path / "synthetic_candidates_failclosed.jsonl"
    events = [_make_event(agent="codex-lead-1", message="garnet valid candidate")]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-fc-1", generation="syn-fc-gen-1")
    policy = mod.build_default_five_builder_policy()

    base_env = {
        "schema": mod.SCHEMA_CANDIDATES,
        "authority": "none",
        "source_identity": "syn-fc-1",
        "generation": "syn-fc-gen-1",
        "indexed_end_offset": anchor.boundary_offset,
        "policy_sha256": policy.policy_sha256(),
        "index_state": "READY",
        "candidates": [{"source_offset": meta[0]["source_offset"], "source_length": meta[0]["source_length"]}],
    }

    bad_env = dict(base_env)
    bad_env["candidates"] = [
        {"source_offset": meta[0]["source_offset"], "source_length": meta[0]["source_length"], "rank_score": 0.9}
    ]
    with pytest.raises(mod.FilteredDirectRefused) as exc_rank:
        mod.verify_candidates(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=bad_env,
            reference_time_utc=_REF_TIME,
        )
    assert exc_rank.value.code == "candidate_item_keys_invalid"

    for state in ("STALE_TAIL", "REBUILD_REQUIRED", "BUSY"):
        stale_env = dict(base_env, index_state=state)
        with pytest.raises(mod.FilteredDirectRefused) as exc_state:
            mod.verify_candidates(
                source_path=log_path,
                anchor=anchor,
                policy=policy,
                reader_lane="gemini-build-1",
                reader_scope="builders_shared",
                candidate_envelope=stale_env,
                reference_time_utc=_REF_TIME,
            )
        assert exc_state.value.code == f"index_not_ready_{state.lower()}"

    tampered_anchor = mod.SourceAnchor(
        source_identity="syn-fc-1",
        generation="syn-fc-gen-1",
        boundary_offset=anchor.boundary_offset,
        boundary_sha256=hashlib.sha256(b"tampered").hexdigest(),
    )
    tampered_env = dict(base_env, boundary_sha256=tampered_anchor.boundary_sha256)
    with pytest.raises(mod.FilteredDirectRefused) as exc_tamper:
        mod.verify_candidates(
            source_path=log_path,
            anchor=tampered_anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            candidate_envelope=tampered_env,
            reference_time_utc=_REF_TIME,
        )
    assert exc_tamper.value.code == "boundary_mismatch"


def test_max_results_cap_live_path_refusal_and_unknown_types(tmp_path: Path) -> None:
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
        reference_time_utc=_REF_TIME,
    )
    assert res["status"] == "FOUND"
    assert [h["source_offset"] for h in res["results"]] == [meta[-1]["source_offset"]]

    for bad_max in (0, 4, True):
        with pytest.raises(mod.FilteredDirectRefused) as exc_max:
            mod.search_filtered_direct(
                source_path=log_path,
                anchor=anchor,
                policy=policy,
                reader_lane="codex-lead-1",
                reader_scope="builders_shared",
                query="obsidian",
                reference_time_utc=_REF_TIME,
                max_results=bad_max,  # type: ignore[arg-type]
            )
        assert exc_max.value.code == "max_results_invalid"

    fake_live = tmp_path / ".agent-bridge" / "shared" / "events.jsonl"
    fake_live.parent.mkdir(parents=True, exist_ok=True)
    fake_live.write_bytes(b"")
    with pytest.raises(mod.FilteredDirectRefused) as exc_live:
        mod.compute_source_anchor(fake_live, source_identity="live", generation="live")
    assert exc_live.value.code == "live_log_forbidden"


def test_iban_screening_with_trailing_prose_spaced_and_non_iban_controls(tmp_path: Path) -> None:
    """Regression: IBANs followed by prose (contiguous/spaced/hyphenated) must be blocked without over-blocking SHAs or plain prose."""
    log_path = tmp_path / "synthetic_iban_prose.jsonl"
    events = [
        _make_event(agent="codex-lead-1", message="opal FI2112345600000785 iban row"),
        _make_event(agent="codex-tools-1", message="opal FI21 1234 5600 0007 85 transfer note"),
        _make_event(agent="fable-5", message="opal DE89-3704-0044-0532-0130-00 invoice paid"),
        _make_event(agent="gemini-build-1", message="opal account=FI2112345600000785, checked"),
        _make_event(agent="grok-build-1", message="opal GB82 WEST 1234 5698 7654 32 payment"),
        # Negative controls (must survive screening):
        _make_event(
            agent="codex-lead-1",
            message="opal commit de893704004405320130001234567890abcdef12 verified",
        ),
        _make_event(agent="gemini-build-1", message="opal FI21 hello world test case"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-iban-1", generation="syn-iban-gen-1")
    policy = mod.build_default_five_builder_policy()

    expected_offsets = {meta[5]["source_offset"], meta[6]["source_offset"]}

    res_direct = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="opal",
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_direct["status"] == "FOUND"
    assert {h["source_offset"] for h in res_direct["results"]} == expected_offsets

    # Verify candidate API enforces identical IBAN screening on malicious offsets.
    res_iban_only = mod.verify_candidate_offsets(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        offsets=[meta[0]["source_offset"], meta[1]["source_offset"], meta[2]["source_offset"]],
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_iban_only["status"] == "NOT_FOUND"
    assert res_iban_only["results"] == []

    res_mixed = mod.verify_candidate_offsets(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        offsets=[meta[3]["source_offset"], meta[4]["source_offset"], meta[5]["source_offset"]],
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_mixed["status"] == "FOUND"
    assert [h["source_offset"] for h in res_mixed["results"]] == [meta[5]["source_offset"]]


def test_identifier_matching_no_broad_subtoken_bleed_and_and_semantics(tmp_path: Path) -> None:
    """Regression: identifier queries must not bleed via shared subtokens and multi-term queries require all terms."""
    log_path = tmp_path / "synthetic_ident_match.jsonl"
    events = [
        _make_event(agent="codex-lead-1", message="Lead fixed wd_bridge_mind_session.py."),
        _make_event(agent="codex-tools-1", message="Tools edited tools/wd_bridge_mind_session.py cleanly"),
        _make_event(agent="fable-5", message="Fable reviewed wd_mind_filtered_direct.py"),
        _make_event(agent="gemini-build-1", message="Gemini reviewed wd_mind_fts_candidates.py"),
        _make_event(agent="grok-build-1", message="Grok ignored wd_bridge_mind_session.pyc and wd_bridge_mind_session.py.bak"),
        _make_event(agent="codex-lead-1", message="Lead ignored extra_wd_bridge_mind_session.py"),
        _make_event(agent="codex-tools-1", message="Tools checked create_selected_row_resolver only"),
        _make_event(agent="fable-5", message="Fable checked jatkuvuushälytys only"),
        _make_event(agent="gemini-build-1", message="Gemini checked create_selected_row_resolver jatkuvuushälytys together"),
        _make_event(agent="grok-build-1", message="Grok noted standalone mind session started"),
    ]
    meta = _write_synthetic_log(log_path, events)
    anchor = mod.compute_source_anchor(log_path, source_identity="syn-ident-1", generation="syn-ident-gen-1")
    policy = mod.build_default_five_builder_policy()

    # 1. Exact identifier matches sentence-ending and path-prefixed forms ONLY — no subtoken/prefix/suffix bleed.
    res_ident = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="wd_bridge_mind_session.py",
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_ident["status"] == "FOUND"
    assert {h["source_offset"] for h in res_ident["results"]} == {
        meta[0]["source_offset"],
        meta[1]["source_offset"],
    }

    # 2. Multi-term query enforces AND semantics (partial single-term rows excluded).
    res_and = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="create_selected_row_resolver jatkuvuushälytys",
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_and["status"] == "FOUND"
    assert [h["source_offset"] for h in res_and["results"]] == [meta[8]["source_offset"]]

    # 3. Standalone word query does not bleed into underscore-joined identifier subtokens.
    res_word = mod.search_filtered_direct(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="session",
        reference_time_utc=_REF_TIME,
        max_results=3,
    )
    assert res_word["status"] == "FOUND"
    assert [h["source_offset"] for h in res_word["results"]] == [meta[9]["source_offset"]]
