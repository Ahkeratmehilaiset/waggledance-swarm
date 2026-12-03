# SPDX-License-Identifier: BUSL-1.1
"""Focused offline unit and parity tests for `tools/wd_wake_six_reader_fixture.py`."""
from __future__ import annotations

import ast
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import threading

import pytest

from tools import wd_wake_offline_index as offline_index
from tools import wd_wake_six_reader_fixture as fixture


@contextmanager
def _hold_readonly_wal_shm(index_path: Path):
    """Hold a read-only SQLite connection so `-shm` stays mapped across the barrier.

    Workaround strictly for deterministic test assertions of the fixture itself:
    PR #2236 (`tools/wd_wake_offline_index.py:221`) opens readers with `timeout=0`,
    which exposes a Windows `-shm` DMS initialization `database is locked` race
    when 6 processes simultaneously open a freshly closed WAL database.
    """
    holder: dict[str, sqlite3.Connection] = {}

    def _open() -> None:
        uri = index_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=0)
        con.execute("SELECT 1 FROM boundaries LIMIT 1").fetchall()
        holder["con"] = con

    try:
        yield _open
    finally:
        if "con" in holder:
            holder["con"].close()


def test_six_readers_common_barrier_cold_warm_and_control_suite(tmp_path):
    six_dir = tmp_path / "six_reader"
    with _hold_readonly_wal_shm(six_dir / "index.sqlite") as open_shm:
        report = fixture.run_six_reader_benchmark(
            six_dir,
            filler_rows=1_500,
            concurrent_append=True,
            on_before_release=open_shm,
        )
    suite = fixture.run_control_and_failure_suite(tmp_path / "controls")

    assert report["schema"] == fixture.SCHEMA
    assert report["measurement_scope"] == "offline_fixture_lookup_only"
    assert report["live_six_lane_acceptance"] == "unknown_offline_fixture_only"
    assert report["six_lane_acceptance_status"] == "complete_six_lanes_offline_only"
    assert report["fixture_lookup_passed"] is True
    assert report["failures"] == []

    roster = report["roster"]
    assert roster["eligible_count"] == 6
    assert roster["unavailable_lanes"] == []
    assert roster["distinct_reader_pids"] == 6

    canonical = report["canonical_reference"]
    assert canonical["canonical_full_reads"] == 1
    assert canonical["indexed_full_reads"] == 0
    assert canonical["canonical_row_count"] == 1_506
    assert canonical["canonical_bytes_read"] > 100_000

    build = report["index_construction"]
    assert build["initial_indexed_rows"] == 1_506
    assert build["initial_build_ms"] >= 0.0
    assert build["queue_publish_ms"] >= 0.0
    assert build["concurrent_append"]["enabled"] is True
    assert build["concurrent_append"]["indexed_rows"] == 6
    assert build["concurrent_append"]["post_append_all_closed"] is True

    per_lane = report["per_lane"]
    assert len(per_lane) == 6
    seen_lanes = set()
    seen_pids = set()
    for obs in per_lane:
        seen_lanes.add(obs["lane"])
        seen_pids.add(obs["pid"])
        assert obs["error"] is None
        assert obs["reference_match"] is True
        assert obs["reference_mismatches"] == ()
        assert obs["answer_match"] is True
        assert obs["computed_answer"] == obs["expected_answer"]
        assert obs["closed"] is False
        assert obs["cold_read_ms"] >= 0.0
        assert obs["warm_read_ms"] >= 0.0
        assert obs["first_task_op_ms"] >= 0.0
        assert obs["release_to_cold_read_ms"] >= obs["cold_read_ms"]
        assert obs["release_to_first_task_op_ms"] >= obs["release_to_cold_read_ms"]
        assert obs["release_to_first_task_op_ms"] <= fixture.WAKE_TO_WORK_BUDGET_MS
        assert 0 < obs["canonical_bytes_read"] < 4096
        assert obs["peak_rss_bytes"] > 0
        # Explicit unknowns for unmeasured real model/production stages.
        assert obs["stage_timings_ms"]["queue"] is None
        assert obs["stage_timings_ms"]["turn_start"] is None
        assert obs["stage_timings_ms"]["durable_write"] is None
        assert obs["stage_status"]["queue"] == "unknown_offline_fixture"
        assert obs["stage_status"]["turn_start"] == "unknown_offline_fixture"
        assert obs["stage_status"]["durable_write"] == "unknown_offline_fixture"

    assert seen_lanes == set(fixture.DEFAULT_LANES)
    assert len(seen_pids) == 6

    unknown_stages = {item["stage"] for item in report["explicit_unknowns"]}
    assert {
        "queue",
        "turn_start",
        "installed_control_recheck",
        "real_model_work",
        "durable_write",
        "production_host_contention",
    }.issubset(unknown_stages)
    assert all(item["status"] == "unknown" for item in report["explicit_unknowns"])

    assert suite["all_passed"] is True
    names = {item["name"]: item for item in suite["scenarios"]}
    expected_scenarios = {
        "repeated_delivery",
        "wrong_nonce",
        "replaced_request",
        "prior_hold",
        "later_cancellation",
        "accepted_queue_entry",
        "partial_last_row",
        "replaced_log",
    }
    assert set(names) == expected_scenarios
    assert names["replaced_log"]["recovery_ms"] is not None
    assert names["replaced_log"]["recovery_ms"] >= 0.0
    assert all(item["indexed_full_reads"] == 0 for item in suite["scenarios"])


def test_six_readers_overlap_uncommitted_wal_writer_transaction(tmp_path, monkeypatch):
    """Deterministically pause the writer inside BEGIN IMMEDIATE while six readers run."""
    started = threading.Event()
    allow_commit = threading.Event()
    original_publish_accepted = offline_index._publish_accepted
    call_count = 0

    def pause_third_publish(db, boundary, accepted):
        nonlocal call_count
        call_count += 1
        # Calls 1 and 2 are initial build + accepted queue publish; call 3 is concurrent append.
        if call_count == 3:
            assert db.in_transaction
            started.set()
            assert allow_commit.wait(timeout=20.0), "writer commit gate timed out"
        original_publish_accepted(db, boundary, accepted)

    monkeypatch.setattr(offline_index, "_publish_accepted", pause_third_publish)

    def release_writer_after_start():
        timer = threading.Timer(0.25, allow_commit.set)
        timer.daemon = True
        timer.start()

    try:
        report = fixture.run_six_reader_benchmark(
            tmp_path,
            filler_rows=200,
            concurrent_append=True,
            on_before_release=release_writer_after_start,
        )
    finally:
        allow_commit.set()

    assert started.is_set()
    assert report["fixture_lookup_passed"] is True
    assert report["roster"]["distinct_reader_pids"] == 6
    assert report["index_construction"]["concurrent_append"]["post_append_all_closed"] is True


def test_closed_wal_cold_barrier_reports_pass_or_explicit_lock_failure(tmp_path):
    """Unmodified cold barrier against a freshly closed WAL index never hides failures."""
    report = fixture.run_six_reader_benchmark(
        tmp_path,
        filler_rows=50,
        concurrent_append=False,
    )
    assert len(report["per_lane"]) == 6
    assert report["roster"]["distinct_reader_pids"] == 6
    failed_lanes = [obs for obs in report["per_lane"] if obs["error"] is not None]
    if not failed_lanes:
        assert report["fixture_lookup_passed"] is True
        assert report["failures"] == []
    else:
        assert report["fixture_lookup_passed"] is False
        assert len(report["failures"]) >= len(failed_lanes)
        for obs in failed_lanes:
            assert obs["reference_match"] is False
            assert "CoverageUnknown" in obs["error"]


def test_partial_roster_marks_six_lane_acceptance_unmeasured(tmp_path):
    with _hold_readonly_wal_shm(tmp_path / "index.sqlite") as open_shm:
        report = fixture.run_six_reader_benchmark(
            tmp_path,
            unavailable_lanes=("gemini-build-1",),
            filler_rows=50,
            concurrent_append=False,
            on_before_release=open_shm,
        )
    assert report["six_lane_acceptance_status"] == "unmeasured_partial_roster"
    assert report["fixture_lookup_passed"] is False
    assert report["roster"]["unavailable_lanes"] == ["gemini-build-1"]
    assert report["roster"]["eligible_count"] == 5
    assert len(report["per_lane"]) == 5
    assert all(obs["reference_match"] is True for obs in report["per_lane"])


def test_replaced_log_before_barrier_records_all_six_reader_failures(tmp_path):
    six_dir = tmp_path / "swapped_before_release"

    def swap_log_before_release():
        log_path = six_dir / "events.jsonl"
        swapped = six_dir / "swapped.jsonl"
        swapped.write_bytes(log_path.read_bytes())
        os.replace(swapped, log_path)

    report = fixture.run_six_reader_benchmark(
        six_dir,
        filler_rows=20,
        concurrent_append=False,
        on_before_release=swap_log_before_release,
    )
    assert report["fixture_lookup_passed"] is False
    assert len(report["per_lane"]) == 6
    assert all(obs["error"] is not None for obs in report["per_lane"])
    assert all(obs["reference_match"] is False for obs in report["per_lane"])
    assert all("CoverageUnknown" in obs["error"] for obs in report["per_lane"])
    assert len(report["failures"]) >= 6


def test_reference_mismatch_and_wrong_answer_prevent_pass():
    req = fixture.make_bound_request("gemini-build-1", suffix="mismatch", revision=1)
    expected_answer = fixture.compute_deterministic_answer(
        request_id=req["request_id"],
        revision=1,
        responder="gemini-build-1",
        challenge=req["payload"]["challenge"],
    )
    ref = fixture.ExpectedLaneReference(
        lane="gemini-build-1",
        request_id=req["request_id"],
        revision=1,
        delivery_id=req["payload"]["delivery_id"],
        request_event=req,
        controls=(),
        reply_candidates=(),
        closed=False,
        accepted_pending=(),
        expected_answer=expected_answer,
    )
    bad_raw = {
        "lane": "gemini-build-1",
        "pid": 12345,
        "request_id": req["request_id"],
        "revision": 1,
        "delivery_id": req["payload"]["delivery_id"],
        "cold_read_ms": 1.0,
        "warm_read_ms": 0.5,
        "first_task_op_ms": 0.1,
        "cold_end_ns": 2_000_000,
        "op_end_ns": 2_100_000,
        "cold_read_utc": "2026-12-03T12:00:00Z",
        "warm_read_utc": "2026-12-03T12:00:00Z",
        "first_task_op_utc": "2026-12-03T12:00:00Z",
        "canonical_bytes_read": 512,
        "peak_rss_bytes": 10_000_000,
        "request_event": req,
        "controls": [],
        "reply_candidates": [],
        "closed": True,  # wrong closed flag
        "accepted_pending": [],
        "computed_answer": "0000000000000000",  # wrong deterministic answer
        "error": None,
    }
    obs = fixture._compare_observation_against_reference(bad_raw, ref, release_ns=0)
    assert obs.answer_match is False
    assert obs.reference_match is False
    assert any(m.startswith("closed:") for m in obs.reference_mismatches)
    assert any(m.startswith("answer:") for m in obs.reference_mismatches)


def test_cli_entrypoint_writes_json_report_and_matches_exit_code(tmp_path, capsys):
    out_path = tmp_path / "six_reader_report.json"
    code = fixture.main(
        ["--filler-rows", "50", "--no-concurrent-append", "--out", str(out_path)]
    )
    stdout_doc = json.loads(capsys.readouterr().out)
    file_doc = json.loads(out_path.read_text(encoding="utf-8"))
    assert stdout_doc == file_doc
    assert file_doc["schema"] == fixture.SCHEMA
    assert file_doc["live_six_lane_acceptance"] == "unknown_offline_fixture_only"
    assert file_doc["control_and_failure_suite"]["all_passed"] is True
    assert code == (0 if file_doc["fixture_lookup_passed"] else 1)

    partial_out = tmp_path / "partial_report.json"
    partial_code = fixture.main(
        [
            "--filler-rows",
            "10",
            "--no-concurrent-append",
            "--skip-controls",
            "--unavailable-lane",
            "gemini-build-1",
            "--out",
            str(partial_out),
        ]
    )
    assert partial_code == 1
    partial_doc = json.loads(partial_out.read_text(encoding="utf-8"))
    assert partial_doc["six_lane_acceptance_status"] == "unmeasured_partial_roster"


def test_rejects_duplicate_lanes_and_negative_filler(tmp_path):
    with pytest.raises(ValueError, match="distinct"):
        fixture.run_six_reader_benchmark(
            tmp_path,
            lanes=("codex-lead-1", "codex-lead-1"),
            filler_rows=0,
            concurrent_append=False,
        )
    with pytest.raises(ValueError, match="non-negative"):
        fixture.run_six_reader_benchmark(
            tmp_path,
            filler_rows=-1,
            concurrent_append=False,
        )


def test_fixture_module_has_no_runtime_wiring_or_network_imports():
    source_path = Path(fixture.__file__).resolve()
    source_text = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source_text, filename=str(source_path))
    forbidden_modules = {"subprocess", "socket", "urllib", "http", "shutil", "requests"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(forbidden_modules), imported & forbidden_modules
    assert "AGENT_BRIDGE_RUNTIME_ROOT" not in source_text
    assert "WD_BRIDGE_BIN" not in source_text
