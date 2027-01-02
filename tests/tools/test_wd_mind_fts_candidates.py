# SPDX-License-Identifier: BUSL-1.1
"""Synthetic checks that an old FTS file does not stay eligible.

Identifier screening can change while the policy digest stays the same.
``exact_tier_v3`` and ``exact_tier_v2`` are then stale posting lists, not a current index.
From ``exact_tier_v5`` on the stored marker also carries an explicit screening version, so a
``exact_tier_v4`` file and a file built under another screening version are refused the same way.
A change of the screening module file fails one test here until a version decision is recorded.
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
    assert fts.INTERNAL_FORMAT_VERSION == "exact_tier_v5"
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
    assert stored == ("exact_tier_v5:" + fts.screening_policy_version(),)
    assert stored == (fts.stored_format_marker(),)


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
    assert live.name == _path_name(anchor, policy, fts.stored_format_marker())
    assert live.name != _path_name(anchor, policy, "exact_tier_v5")
    assert live.name != _path_name(anchor, policy, "exact_tier_v4")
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


# ------------------------------------------------------------------ limits of an answer

_LIMIT_KEYS = {"negative_basis", "max_results", "result_cap_reached", "more_matches", "candidate_scan"}
_LIMIT_VALUES = {
    "negative_basis": {"FULL_COVERED_PREFIX_SCAN", "CANDIDATE_SET_ONLY", "NOT_EVALUATED"},
    "more_matches": {"YES", "NO", "UNKNOWN", "NONE_AMONG_CANDIDATES", "NOT_EVALUATED"},
    "candidate_scan": {"NOT_APPLICABLE", "COMPLETE", "INCOMPLETE", "NOT_EVALUATED"},
}


def _limits_fixture(tmp_path: Path, messages: list[str]):
    log_path = tmp_path / "syn.jsonl"
    _write_log(log_path, [_event("codex-lead-1", message) for message in messages])
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-limits-id", generation="syn-limits-gen")
    policy = _policy()
    db_path = tmp_path / "limits.sqlite3"
    fts.build_screened(db_path, source_path=log_path, anchor=anchor, policy=policy, reference_time_utc=_REF)

    def scan(text: str, scope: str = "builders_shared", lane: str = "codex-lead-1") -> dict:
        return direct.search_filtered_direct(
            source_path=log_path, anchor=anchor, policy=policy, reader_lane=lane,
            reader_scope=scope, query=text, reference_time_utc=_REF)

    def indexed(text: str, scope: str = "builders_shared", lane: str = "codex-lead-1") -> dict:
        return fts.query_verified(
            db_path, text, source_path=log_path, anchor=anchor, policy=policy, reader_lane=lane,
            reader_scope=scope, reference_time_utc=_REF)

    return scan, indexed


def _limits(answer: dict) -> dict:
    coverage = answer["coverage"]
    assert _LIMIT_KEYS <= set(coverage)
    assert tuple(sorted(_LIMIT_KEYS)) == tuple(sorted(direct.RESULT_LIMIT_KEYS))
    picked = {key: coverage[key] for key in _LIMIT_KEYS}
    for key, allowed in _LIMIT_VALUES.items():
        assert picked[key] in allowed, key
    assert type(picked["max_results"]) is int and type(picked["result_cap_reached"]) is bool
    assert picked["result_cap_reached"] == (len(answer["results"]) >= picked["max_results"])
    return picked


def test_full_scan_says_whether_the_row_limit_cut_the_list_and_what_a_negative_rests_on(tmp_path: Path) -> None:
    messages = ["beacon report number %d" % index for index in range(5)] + ["solo lighthouse entry"]
    scan, _ = _limits_fixture(tmp_path, messages)
    cut = scan("beacon")
    assert cut["status"] == "FOUND" and len(cut["results"]) == direct.MAX_SELECTED_ROWS
    assert _limits(cut) == {"negative_basis": "FULL_COVERED_PREFIX_SCAN", "max_results": direct.MAX_SELECTED_ROWS,
                            "result_cap_reached": True, "more_matches": "YES", "candidate_scan": "NOT_APPLICABLE"}
    whole = scan("lighthouse")
    assert whole["status"] == "FOUND" and len(whole["results"]) == 1
    assert _limits(whole) == {"negative_basis": "FULL_COVERED_PREFIX_SCAN", "max_results": direct.MAX_SELECTED_ROWS,
                              "result_cap_reached": False, "more_matches": "NO", "candidate_scan": "NOT_APPLICABLE"}
    absent = scan("zeppelin")
    assert absent["status"] == "NOT_FOUND" and absent["results"] == []
    assert _limits(absent)["negative_basis"] == "FULL_COVERED_PREFIX_SCAN"
    assert _limits(absent)["more_matches"] == "NO"


def test_candidate_route_never_presents_its_negative_as_a_statement_about_the_source(tmp_path: Path) -> None:
    messages = ["beacon report number %d" % index for index in range(5)] + ["solo lighthouse entry"]
    scan, indexed = _limits_fixture(tmp_path, messages)
    absent = indexed("zeppelin")
    assert absent["status"] == "NOT_FOUND" and absent["results"] == []
    assert _limits(absent) == {"negative_basis": "CANDIDATE_SET_ONLY", "max_results": direct.MAX_SELECTED_ROWS,
                               "result_cap_reached": False, "more_matches": "NONE_AMONG_CANDIDATES",
                               "candidate_scan": "COMPLETE"}
    one = indexed("lighthouse")
    assert one["status"] == "FOUND" and len(one["results"]) == 1
    assert _limits(one)["more_matches"] == "NONE_AMONG_CANDIDATES" and _limits(one)["candidate_scan"] == "COMPLETE"
    capped = indexed("beacon")
    assert capped["status"] == "FOUND" and len(capped["results"]) == direct.MAX_SELECTED_ROWS
    assert _limits(capped)["result_cap_reached"] is True and _limits(capped)["more_matches"] == "UNKNOWN"
    assert _limits(capped)["negative_basis"] == "CANDIDATE_SET_ONLY"
    # Same top-level contract on both routes, unchanged: the new facts live inside coverage only.
    assert set(absent) == set(scan("zeppelin")) == {
        "schema", "mode", "authority", "sender_authentication", "source_authentication", "raw_fallback_used",
        "rco_clearance_inferred", "rco_events_excluded_by_policy", "status", "reader_lane", "reader_scope",
        "policy_sha256", "coverage", "results"}
    assert set(absent["coverage"]) == set(scan("zeppelin")["coverage"])
    assert absent["schema"] == direct.SCHEMA_RESULT == "wd.mind-filtered-direct-result.v1"
    assert absent["authority"] == "none" and absent["raw_fallback_used"] is False


def test_more_index_matches_than_the_envelope_carries_is_said_in_the_answer(tmp_path: Path) -> None:
    over = direct.MAX_CANDIDATE_PROPOSALS + 8
    messages = ["lantern item number %d" % index for index in range(over)]
    messages += ["harbor item number %d" % index for index in range(direct.MAX_CANDIDATE_PROPOSALS)]
    scan, indexed = _limits_fixture(tmp_path, messages)
    cut = indexed("lantern")
    assert cut["status"] == "FOUND" and len(cut["results"]) == direct.MAX_SELECTED_ROWS
    assert _limits(cut)["candidate_scan"] == "INCOMPLETE" and _limits(cut)["more_matches"] == "UNKNOWN"
    exact = indexed("harbor")
    assert exact["status"] == "FOUND" and _limits(exact)["candidate_scan"] == "COMPLETE"
    assert _limits(exact)["more_matches"] == "UNKNOWN"  # the row limit was reached
    assert _limits(scan("lantern"))["more_matches"] == "YES"
    # Nothing of the rows is carried by the new fields: fixed tokens, bools and the limit only.
    for answer in (cut, exact):
        for key in _LIMIT_KEYS:
            assert type(answer["coverage"][key]) in (str, bool, int)
            assert "lantern" not in str(answer["coverage"][key]) and "harbor" not in str(answer["coverage"][key])


def test_a_reader_without_scope_gets_not_evaluated_limits(tmp_path: Path) -> None:
    scan, indexed = _limits_fixture(tmp_path, ["beacon report number 0"])
    outside = scan("beacon", scope="own", lane="claude-rco-1")
    assert outside["status"] == "OUT_OF_SCOPE" and outside["results"] == []
    assert _limits(outside)["negative_basis"] == "NOT_EVALUATED" and _limits(outside)["more_matches"] == "NOT_EVALUATED"
    outside_indexed = indexed("beacon", scope="own", lane="claude-rco-1")
    assert outside_indexed["status"] == "OUT_OF_SCOPE"
    assert _limits(outside_indexed)["candidate_scan"] == "NOT_EVALUATED"


_OTHER_SCREENING = "screening_other"
# Content digest (LF line endings) of every wd_mind_filtered_direct.py this
# screening version was decided for. A changed file is not in the table: decide
# whether screening changed, give a new SCREENING_FORMAT_VERSION if it did, and
# record the new digest with the version that is right for it.
_DECIDED_SCREENING_FILES = {
    "1465b218c7b326547cf998699b04ed5b1d6776cf632939c182bb7b23ff41b183": "screening_v1",
    "37d230b3d0907743c112c231ed0fcdcb7329de82650a89a8e7b0e5e5cf266e96": "screening_v2",
    "93ea4027ca08a72749feb9b6727c4771126f3e3143a9abb52d73bfc03f094fd6": "screening_v3",
    "7b991091cd9797d4a12b07cd016d01c2795ddea2266b313a9244ea18b7cf5d76": "screening_v4",
    "84de24bf38f6f4024a96e777a1d93b070bd0b06b81f90cb1d6473bcbab59a195": "screening_v5",
    "4a225998292ff3c30f742fa0e9d11c44585263af15ec3d90956deb93805ee887": "screening_v6",
    "e4acc3ea4e461ac53a389c8f6011f3dcfde74b344f95f07abb7cf776d508dd95": "screening_v7",
}


def _version_fixture(tmp_path: Path):
    events = [
        _event("codex-lead-1", "visible builder notice"),
        _event("codex-tools-1", "second visible builder notice"),
    ]
    log_path = tmp_path / "syn.jsonl"
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-index-id", generation="syn-index-gen")
    policy = _policy()
    db_path = tmp_path / "bound.sqlite3"
    fts.build(
        db_path,
        source_identity=anchor.source_identity,
        generation=anchor.generation,
        indexed_end_offset=anchor.boundary_offset,
        policy_sha256=policy.policy_sha256(),
        boundary_sha256=anchor.boundary_sha256,
        rows=[{key: row[key] for key in ("source_offset", "source_length", "text", "screened")} for row in records],
    )
    return log_path, anchor, policy, db_path


def test_screening_version_is_explicit_and_belongs_to_the_loaded_module(monkeypatch) -> None:
    assert fts._filtered_direct_module() is direct
    assert fts.SCREENING_FORMAT_VERSION == "screening_v1"
    expected = getattr(direct, "SCREENING_FORMAT_VERSION", fts.SCREENING_FORMAT_VERSION)
    assert fts.screening_policy_version() == expected
    assert fts.stored_format_marker() == "exact_tier_v5:" + expected
    # A version the loaded module declares wins over this module's own.
    monkeypatch.setattr(direct, "SCREENING_FORMAT_VERSION", "screening_v9", raising=False)
    assert fts.screening_policy_version() == "screening_v9"
    assert fts.stored_format_marker() == "exact_tier_v5:screening_v9"
    # A declared value that is no plain label is refused, never replaced by the own value.
    for bad in (None, "", 7, "Screening_V9", "screening v9", "x" * 65, "exact_tier_v5:screening_v1"):
        monkeypatch.setattr(direct, "SCREENING_FORMAT_VERSION", bad, raising=False)
        with pytest.raises(fts.Refused):
            fts.screening_policy_version()
        with pytest.raises(fts.Refused):
            fts.stored_format_marker()


def test_version_is_not_taken_from_a_file_on_disk() -> None:
    names = set(fts.screening_policy_version.__code__.co_names) | set(fts.stored_format_marker.__code__.co_names)
    assert names.isdisjoint({"read_bytes", "read_text", "open", "hashlib", "sha256", "__file__", "Path"})


def test_changed_screening_module_file_needs_a_version_decision() -> None:
    content = Path(direct.__file__).read_bytes().replace(b"\r\n", b"\n")
    digest = hashlib.sha256(content).hexdigest()
    assert digest in _DECIDED_SCREENING_FILES, (
        "wd_mind_filtered_direct.py changed: decide whether screening changed, "
        "give a new SCREENING_FORMAT_VERSION if it did, then record " + digest
    )
    if not hasattr(direct, "SCREENING_FORMAT_VERSION"):
        assert _DECIDED_SCREENING_FILES[digest] == fts.SCREENING_FORMAT_VERSION
    assert _DECIDED_SCREENING_FILES[digest] == fts.screening_policy_version()


def test_index_built_under_other_screening_code_needs_a_rebuild(tmp_path: Path, monkeypatch) -> None:
    log_path, anchor, policy, db_path = _version_fixture(tmp_path)
    ready = _query(db_path, "visible", anchor, policy)
    assert ready["index_state"] == "READY" and ready["candidates"]
    current = fts.stored_format_marker()
    current_name = fts.fresh_screened_index_path(
        tmp_path, anchor=anchor, policy=policy, reference_time_utc=_REF
    ).name

    # Same policy digest, same format constant, other screening version.
    monkeypatch.setattr(fts, "screening_policy_version", lambda: _OTHER_SCREENING)
    assert policy.policy_sha256() == _policy().policy_sha256()
    assert fts.stored_format_marker() == fts.INTERNAL_FORMAT_VERSION + ":" + _OTHER_SCREENING
    assert fts.stored_format_marker() != current
    stale = _query(db_path, "visible", anchor, policy)
    assert set(stale) == _PUBLIC_ENVELOPE
    assert stale["index_state"] == "REBUILD_REQUIRED" and stale["candidates"] == []
    other_name = fts.fresh_screened_index_path(
        tmp_path, anchor=anchor, policy=policy, reference_time_utc=_REF
    ).name
    assert other_name != current_name
    with pytest.raises(fts.Refused):
        fts.withdraw(
            db_path,
            policy_sha256=policy.policy_sha256(),
            source_offset=0,
            log_end=anchor.boundary_offset,
        )
    # The file itself was not touched: under its own screening version it is current again.
    monkeypatch.undo()
    again = _query(db_path, "visible", anchor, policy)
    assert again["index_state"] == "READY" and again["candidates"] == ready["candidates"]


def test_builder_and_query_share_one_marker(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(fts, "screening_policy_version", lambda: _OTHER_SCREENING)
    log_path, anchor, policy, db_path = _version_fixture(tmp_path)
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0) as conn:
        stored = conn.execute("SELECT internal_format_version FROM meta").fetchone()
    assert stored == ("exact_tier_v5:" + _OTHER_SCREENING,)
    assert _query(db_path, "visible", anchor, policy)["index_state"] == "READY"
    monkeypatch.undo()
    assert _query(db_path, "visible", anchor, policy)["index_state"] == "REBUILD_REQUIRED"


def test_bare_format_constant_and_v4_files_are_refused(tmp_path: Path) -> None:
    log_path, anchor, policy, db_path = _version_fixture(tmp_path)
    for marker in (
        "exact_tier_v5",
        "exact_tier_v4",
        "exact_tier_v5:",
        "exact_tier_v4:" + fts.screening_policy_version(),
        "exact_tier_v5:screening_v0",
        "exact_tier_v5:" + "5" * 64,
        "exact_tier_v5:" + fts.screening_policy_version() + " ",
    ):
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE meta SET internal_format_version = ?", (marker,))
        refused = _query(db_path, "visible", anchor, policy)
        assert refused["index_state"] == "REBUILD_REQUIRED" and refused["candidates"] == [], marker


def test_unknown_screening_version_accepts_nothing_and_builds_nothing(tmp_path: Path, monkeypatch) -> None:
    log_path, anchor, policy, db_path = _version_fixture(tmp_path)

    def _unavailable() -> str:
        raise fts.Refused("screening_version")

    monkeypatch.setattr(fts, "screening_policy_version", _unavailable)
    assert _query(db_path, "visible", anchor, policy)["index_state"] == "REBUILD_REQUIRED"
    with pytest.raises(fts.Refused):
        fts.build(
            tmp_path / "never.sqlite3",
            source_identity=anchor.source_identity,
            generation=anchor.generation,
            indexed_end_offset=anchor.boundary_offset,
            policy_sha256=policy.policy_sha256(),
            boundary_sha256=anchor.boundary_sha256,
            rows=[],
        )
    assert not (tmp_path / "never.sqlite3").exists()
    with pytest.raises(direct.FilteredDirectRefused) as exc:
        fts.fresh_screened_index_path(tmp_path, anchor=anchor, policy=policy, reference_time_utc=_REF)
    assert exc.value.code == "screening_version_unavailable"
    for bad in ("", "G" * 64, "x" * 65, None, 7):
        monkeypatch.setattr(fts, "screening_policy_version", lambda bad=bad: bad)
        with pytest.raises(fts.Refused):
            fts.stored_format_marker()


def test_screening_v7_rebuild_refuses_and_preserves_every_previous_index(
    tmp_path: Path,
) -> None:
    assert direct.SCREENING_FORMAT_VERSION == "screening_v7"
    assert fts.screening_policy_version() == "screening_v7"
    assert fts.stored_format_marker() == "exact_tier_v5:screening_v7"
    # No two recorded module files share a version unless a person decided so; v6 is not reused for v7.
    assert sorted(_DECIDED_SCREENING_FILES.values()) == ["screening_v1", "screening_v2", "screening_v3", "screening_v4", "screening_v5", "screening_v6", "screening_v7"]

    events = [
        _event("codex-lead-1", "jatkuvuustarkistin token on validi 12 \u00b5s"),
        _event("gemini-build-1", "excluded_v2_probe 010190-123A synteettinen"),
        # Kept by screening v2, dropped by the shared minimum of screening v3.
        _event("gemini-build-1", "excluded_v3_probe was prejudged early"),
        _event("gemini-build-1", "excluded_v4_probe https://example.invalid/path"),
        _event("gemini-build-1", "excluded_v5_probe user@example.invalid."),
        _event("gemini-build-1", "excluded_v6_probe FI21.1234.5600.0007.85"),
    ]
    log_path = tmp_path / "syn.jsonl"
    records = _write_log(log_path, events)
    anchor = direct.compute_source_anchor(
        log_path, source_identity="syn-v2-id", generation="syn-v2-gen"
    )
    policy = _policy()

    directory = tmp_path / "quiescent"
    directory.mkdir()

    # Seed retained pre-existing v4, v5:screening_v1 through v5:screening_v3 index files in the directory.
    old_specs = (
        ("exact_tier_v4", directory / _path_name(anchor, policy, "exact_tier_v4")),
        (
            "exact_tier_v5:screening_v1",
            directory / _path_name(anchor, policy, "exact_tier_v5:screening_v1"),
        ),
        (
            "exact_tier_v5:screening_v2",
            directory / _path_name(anchor, policy, "exact_tier_v5:screening_v2"),
        ),
        (
            "exact_tier_v5:screening_v3",
            directory / _path_name(anchor, policy, "exact_tier_v5:screening_v3"),
        ),
        (
            "exact_tier_v5:screening_v4",
            directory / _path_name(anchor, policy, "exact_tier_v5:screening_v4"),
        ),
        (
            "exact_tier_v5:screening_v5",
            directory / _path_name(anchor, policy, "exact_tier_v5:screening_v5"),
        ),
        (
            "exact_tier_v5:screening_v6",
            directory / _path_name(anchor, policy, "exact_tier_v5:screening_v6"),
        ),
    )
    assert len({old_path for _, old_path in old_specs}) == 7
    old_digests: dict[Path, str] = {}
    for marker, old_path in old_specs:
        fts.build(
            old_path,
            source_identity=anchor.source_identity,
            generation=anchor.generation,
            indexed_end_offset=anchor.boundary_offset,
            policy_sha256=policy.policy_sha256(),
            boundary_sha256=anchor.boundary_sha256,
            rows=[
                {key: row[key] for key in ("source_offset", "source_length", "text", "screened")}
                for row in records
            ],
        )
        with sqlite3.connect(old_path) as conn:
            conn.execute("UPDATE meta SET internal_format_version = ?", (marker,))
        old_digests[old_path] = hashlib.sha256(old_path.read_bytes()).hexdigest()
        refused = _query(old_path, "jatkuvuustarkistin", anchor, policy)
        assert refused["index_state"] == "REBUILD_REQUIRED" and refused["candidates"] == [], marker

    # Before fresh rebuild, query_fresh_verified refuses with index_not_ready_rebuild_required.
    with pytest.raises(direct.FilteredDirectRefused) as pre_err:
        fts.query_fresh_verified(
            directory,
            "jatkuvuustarkistin",
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            reference_time_utc=_REF,
        )
    assert pre_err.value.code == "index_not_ready_rebuild_required"

    # Fresh rebuild succeeds alongside retained old indices without deleting or modifying them.
    rebuilt = fts.build_fresh_screened(
        directory,
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=_REF,
    )
    assert rebuilt.name == _path_name(anchor, policy, "exact_tier_v5:screening_v7")
    assert rebuilt.is_file()
    assert rebuilt not in {old_path for _, old_path in old_specs}
    with sqlite3.connect(rebuilt.as_uri() + "?mode=ro", uri=True, timeout=0) as conn:
        stored = conn.execute("SELECT internal_format_version FROM meta").fetchone()
    assert stored == ("exact_tier_v5:screening_v7",)

    # Old v4, screening_v1 through screening_v6 files remain untouched on disk and still refuse queries.
    for marker, old_path in old_specs:
        assert old_path.is_file(), marker
        assert hashlib.sha256(old_path.read_bytes()).hexdigest() == old_digests[old_path], marker
        assert _query(old_path, "jatkuvuustarkistin", anchor, policy)["index_state"] == "REBUILD_REQUIRED"

    # Fresh v5:screening_v7 index answers benign rows and excludes the rows screened since prior versions.
    found = fts.query_fresh_verified(
        directory,
        "jatkuvuustarkistin",
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="codex-lead-1",
        reader_scope="builders_shared",
        reference_time_utc=_REF,
    )
    assert found["status"] == "FOUND"
    assert len(found["results"]) == 1
    assert found["results"][0]["source_offset"] == records[0]["source_offset"]

    for probe in ("excluded_v2_probe", "excluded_v3_probe", "excluded_v4_probe", "excluded_v5_probe", "excluded_v6_probe"):
        excluded = fts.query_fresh_verified(
            directory,
            probe,
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            reference_time_utc=_REF,
        )
        assert excluded["status"] == "NOT_FOUND" and excluded["results"] == [], probe
