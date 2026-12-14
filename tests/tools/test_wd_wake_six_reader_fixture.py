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


def test_first_publication_only_becomes_ready_after_commit(tmp_path):
    paths = fixture.make_fixture_paths(tmp_path)
    paths.log.write_bytes(b'{"type":"liveness"}\n')
    publication = offline_index.publish(paths.index, paths.log, paths.generation)
    assert fixture.confirm_published_boundary(paths, publication.boundary) == publication.boundary

    with sqlite3.connect(paths.index) as writer:
        writer.execute("BEGIN IMMEDIATE")
        cursor = writer.execute(
            "INSERT INTO boundaries (file_identity, generation, offset, prefix_sha256, accepted_known) "
            "SELECT file_identity, generation, offset, prefix_sha256, accepted_known FROM boundaries "
            "WHERE snapshot_id=?", (publication.boundary.snapshot_id,),
        )
        pending = offline_index.Boundary(cursor.lastrowid, publication.boundary.log)
        with pytest.raises(offline_index.CoverageUnknown):
            fixture.confirm_published_boundary(paths, pending)
        assert fixture.confirm_published_boundary(paths, publication.boundary) == publication.boundary
        writer.commit()
    assert fixture.confirm_published_boundary(paths, pending) == pending
    paths.generation.write_text('{"generation":"next-run"}')
    with pytest.raises(offline_index.CoverageUnknown):
        fixture.confirm_published_boundary(paths, pending)


@contextmanager
def _hold_readonly_wal_shm(index_path: Path):
    """Hold a read-only SQLite connection so `-shm` stays mapped across the barrier.

    This runs an explicitly labeled open-connection scenario independently
    of the ordinary closed-database start.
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


@pytest.mark.parametrize(
    ("entry_point", "fixture_dir"),
    [
        (fixture.run_six_reader_benchmark, "."),
        (fixture.run_closed_start_series, "closed_trial_0"),
        (fixture.run_control_and_failure_suite, "controls_and_queue"),
    ],
    ids=("benchmark", "series", "controls"),
)
def test_fixture_refuses_existing_generation_and_log(tmp_path, monkeypatch, entry_point, fixture_dir):
    case_dir = tmp_path / fixture_dir
    case_dir.mkdir(exist_ok=True)
    sentinels = {
        "generation.json": b"existing generation",
        "events.jsonl": b"existing log",
    }
    for name, content in sentinels.items():
        (case_dir / name).write_bytes(content)

    def unexpected_publication(*args, **kwargs):
        pytest.fail("fixture reached index publication with existing input files")

    monkeypatch.setattr(offline_index, "publish", unexpected_publication)
    with pytest.raises(FileExistsError, match="fixture path already exists"):
        entry_point(tmp_path)

    assert {path.name: path.read_bytes() for path in case_dir.iterdir()} == sentinels


@pytest.mark.parametrize(
    "name",
    ["generation.json", "events.jsonl", "index.sqlite", "index.sqlite-journal", "index.sqlite-shm", "index.sqlite-wal"],
)
def test_fixture_refuses_single_conflict_before_creating_other_files(tmp_path, name):
    (tmp_path / name).write_bytes(b"existing file")

    with pytest.raises(FileExistsError, match="fixture path already exists"):
        fixture.make_fixture_paths(tmp_path)

    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        name: b"existing file"
    }


@pytest.mark.parametrize(
    "name",
    [
        "swapped.jsonl",
        "index_recovered.sqlite",
        "index_recovered.sqlite-journal",
        "index_recovered.sqlite-shm",
        "index_recovered.sqlite-wal",
    ],
)
def test_control_suite_refuses_existing_scenario_scratch(tmp_path, monkeypatch, name):
    scenario = tmp_path / "replaced_log"
    scenario.mkdir()
    existing = scenario / name
    existing.write_bytes(b"existing scenario file")

    def unexpected_publication(*args, **kwargs):
        pytest.fail("published a scenario before claiming all scratch directories")

    monkeypatch.setattr(offline_index, "publish", unexpected_publication)
    with pytest.raises(FileExistsError, match="fixture path already exists"):
        fixture.run_control_and_failure_suite(tmp_path)

    assert list(tmp_path.iterdir()) == [scenario]
    assert list(scenario.iterdir()) == [existing]
    assert existing.read_bytes() == b"existing scenario file"


def test_ordinary_closed_database_start_accounts_for_all_six_reader_outcomes(tmp_path):
    """Ordinary closed-database cold start returns six matching results."""
    report = fixture.run_six_reader_benchmark(
        tmp_path,
        filler_rows=500,
        concurrent_append=False,
    )

    assert report["schema"] == fixture.SCHEMA
    assert report["database_start_mode"] == "closed_database_cold_start"
    assert report["ordinary_closed_start"] is True
    assert report["live_six_lane_acceptance"] == "unknown_offline_fixture_only"
    assert len(report["per_lane"]) == 6
    assert report["roster"]["distinct_reader_pids"] == 6

    summary = report["reader_outcome_summary"]
    assert summary["total_readers"] == 6
    assert summary["observed_readers"] == 6
    assert summary["all_six_accounted_for"] is True
    assert summary["succeeded"] == 6
    assert summary["failed"] == 0
    assert summary["by_outcome_class"] == {"ok": 6}
    assert report["fixture_lookup_passed"] is True
    assert report["failures"] == []
    for obs in report["per_lane"]:
        assert obs["error"] is None
        assert obs["reference_match"] is True
        assert obs["answer_match"] is True


def test_closed_start_series_aggregates_all_trials_and_reader_outcomes(tmp_path):
    """Multi-trial ordinary closed-database series aggregates all 6*N reader outcomes."""
    series = fixture.run_closed_start_series(
        tmp_path,
        trials=2,
        filler_rows=200,
        concurrent_append=False,
    )

    assert series["schema"] == fixture.SCHEMA
    assert series["database_start_mode"] == "closed_database_cold_start"
    assert series["ordinary_closed_start"] is True
    assert series["live_six_lane_acceptance"] == "unknown_offline_fixture_only"
    assert series["trials_run"] == 2
    assert series["trials_passed"] == 2
    assert series["trials_failed"] == 0
    assert series["all_trials_passed"] is True
    assert series["total_reader_attempts"] == 12
    assert series["total_reader_succeeded"] == 12
    assert series["total_reader_failed"] == 0
    assert series["by_outcome_class"] == {"ok": 12}
    assert len(series["per_trial"]) == 2
    for trial in series["per_trial"]:
        assert trial["reader_outcome_summary"]["all_six_accounted_for"] is True


def test_open_readonly_shm_connection_is_explicitly_labeled_and_verifies_full_schema(tmp_path):
    """Open-connection scenario stays explicitly labeled and verifies complete schema/controls."""
    six_dir = tmp_path / "six_reader"
    with _hold_readonly_wal_shm(six_dir / "index.sqlite") as open_shm:
        report = fixture.run_six_reader_benchmark(
            six_dir,
            filler_rows=1_500,
            concurrent_append=True,
            database_start_mode="open_readonly_shm_connection",
            on_before_release=open_shm,
        )
    suite = fixture.run_control_and_failure_suite(tmp_path / "controls")

    assert report["schema"] == fixture.SCHEMA
    assert report["measurement_scope"] == "offline_fixture_lookup_only"
    assert report["database_start_mode"] == "open_readonly_shm_connection"
    assert report["ordinary_closed_start"] is False
    assert report["live_six_lane_acceptance"] == "unknown_offline_fixture_only"
    assert report["six_lane_acceptance_status"] == "complete_six_lanes_offline_only"
    assert report["fixture_lookup_passed"] is True
    assert report["failures"] == []

    summary = report["reader_outcome_summary"]
    assert summary == {
        "total_readers": 6,
        "observed_readers": 6,
        "succeeded": 6,
        "failed": 0,
        "by_outcome_class": {"ok": 6},
        "failed_lanes": [],
        "all_six_accounted_for": True,
    }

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
    assert build["initial_read_ready_ms"] >= build["initial_build_ms"]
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
        assert obs["outcome_class"] == "ok"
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


def test_open_uncommitted_writer_transaction_is_explicitly_labeled(tmp_path, monkeypatch):
    """Deterministically pause the writer inside BEGIN IMMEDIATE while six readers run."""
    started = threading.Event()
    allow_commit = threading.Event()
    original_publish_accepted = offline_index._publish_accepted
    call_count = 0

    def pause_third_publish(db, boundary, accepted):
        nonlocal call_count
        call_count += 1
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
            database_start_mode="open_uncommitted_writer_transaction",
            on_before_release=release_writer_after_start,
        )
    finally:
        allow_commit.set()

    assert started.is_set()
    assert report["database_start_mode"] == "open_uncommitted_writer_transaction"
    assert report["ordinary_closed_start"] is False
    assert report["fixture_lookup_passed"] is True
    assert report["reader_outcome_summary"]["succeeded"] == 6
    assert report["roster"]["distinct_reader_pids"] == 6
    assert report["index_construction"]["concurrent_append"]["post_append_all_closed"] is True


def test_deterministic_error_and_outcome_classification():
    """Verify every deterministic error/outcome classification branch and summary count."""
    assert fixture.classify_reader_error(None) == "ok"
    assert (
        fixture.classify_reader_error(
            "CoverageUnknown('offline index unavailable: database is locked')"
        )
        == "sqlite_busy_locked"
    )
    assert (
        fixture.classify_reader_error(
            "OperationalError('database table is locked')"
        )
        == "sqlite_busy_locked"
    )
    assert (
        fixture.classify_reader_error(
            "TimeoutError('common barrier release not observed')"
        )
        == "barrier_timeout"
    )
    assert (
        fixture.classify_reader_error(
            "CoverageUnknown('canonical file was replaced')"
        )
        == "coverage_unknown_other"
    )
    assert (
        fixture.classify_reader_error("RuntimeError('boom')") == "unexpected_error"
    )

    assert (
        fixture.classify_lane_outcome(
            error=None, reference_match=True, release_to_first_task_op_ms=42.0
        )
        == "ok"
    )
    assert (
        fixture.classify_lane_outcome(
            error=None, reference_match=False, release_to_first_task_op_ms=42.0
        )
        == "reference_mismatch"
    )
    assert (
        fixture.classify_lane_outcome(
            error=None, reference_match=True, release_to_first_task_op_ms=10_001.0
        )
        == "budget_exceeded"
    )
    assert (
        fixture.classify_lane_outcome(
            error="CoverageUnknown('offline index unavailable: database is locked')",
            reference_match=False,
            release_to_first_task_op_ms=None,
        )
        == "sqlite_busy_locked"
    )

    # Summarize a mixed 6-lane roster including ok, sqlite_busy_locked,
    # coverage_unknown_other, reference_mismatch, budget_exceeded, and missing_observation.
    lanes = fixture.DEFAULT_LANES
    statuses = [
        ("ok", None),
        ("sqlite_busy_locked", "CoverageUnknown('offline index unavailable: database is locked')"),
        ("coverage_unknown_other", "CoverageUnknown('canonical file was replaced')"),
        ("reference_mismatch", None),
        ("budget_exceeded", None),
    ]
    observations = [
        fixture.LaneObservation(
            lane=lane,
            pid=100 + idx,
            request_id=f"req-{idx}",
            revision=1,
            responder=lane,
            delivery_id=f"deliv-{idx}",
            cold_read_ms=10.0,
            warm_read_ms=5.0,
            first_task_op_ms=0.1,
            release_to_cold_read_ms=11.0,
            release_to_first_task_op_ms=11.1,
            cold_read_utc="2026-12-03T12:00:00Z",
            warm_read_utc="2026-12-03T12:00:00Z",
            first_task_op_utc="2026-12-03T12:00:00Z",
            canonical_bytes_read=700,
            peak_rss_bytes=1024,
            closed=False,
            controls_count=0,
            reply_candidates_count=0,
            accepted_pending=(),
            computed_answer="abc",
            expected_answer="abc",
            answer_match=True,
            reference_match=(cls == "ok"),
            reference_mismatches=(),
            stage_timings_ms={},
            stage_status={},
            outcome_class=cls,
            error=err,
        )
        for idx, (lane, (cls, err)) in enumerate(zip(lanes[:5], statuses))
    ]
    summary = fixture.summarize_reader_outcomes(observations, expected_lanes=lanes)
    assert summary["total_readers"] == 6
    assert summary["observed_readers"] == 5
    assert summary["succeeded"] == 1
    assert summary["failed"] == 5
    assert summary["all_six_accounted_for"] is True
    assert summary["by_outcome_class"] == {
        "budget_exceeded": 1,
        "coverage_unknown_other": 1,
        "missing_observation": 1,
        "ok": 1,
        "reference_mismatch": 1,
        "sqlite_busy_locked": 1,
    }
    assert summary["failed_lanes"] == list(lanes[1:])


def test_partial_roster_marks_six_lane_acceptance_unmeasured(tmp_path):
    with _hold_readonly_wal_shm(tmp_path / "index.sqlite") as open_shm:
        report = fixture.run_six_reader_benchmark(
            tmp_path,
            unavailable_lanes=("gemini-build-1",),
            filler_rows=50,
            concurrent_append=False,
            database_start_mode="open_readonly_shm_connection",
            on_before_release=open_shm,
        )
    assert report["database_start_mode"] == "open_readonly_shm_connection"
    assert report["ordinary_closed_start"] is False
    assert report["six_lane_acceptance_status"] == "unmeasured_partial_roster"
    assert report["fixture_lookup_passed"] is False
    assert report["reader_outcome_summary"]["all_six_accounted_for"] is False
    assert report["reader_outcome_summary"]["total_readers"] == 5
    assert report["reader_outcome_summary"]["succeeded"] == 5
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
    assert report["database_start_mode"] == "closed_database_cold_start"
    assert report["ordinary_closed_start"] is True
    assert report["fixture_lookup_passed"] is False
    assert len(report["per_lane"]) == 6
    assert report["reader_outcome_summary"]["failed"] == 6
    assert report["reader_outcome_summary"]["succeeded"] == 0
    assert report["reader_outcome_summary"]["all_six_accounted_for"] is True
    errors = [obs["error"] for obs in report["per_lane"]]
    assert all(error and "canonical file was replaced" in error for error in errors), errors
    assert all(obs["reference_match"] is False for obs in report["per_lane"])
    assert all(obs["outcome_class"] == "coverage_unknown_other" for obs in report["per_lane"])
    assert len(report["failures"]) >= 6


def test_append_publish_failure_is_reported_with_reader_outcomes(tmp_path, monkeypatch):
    publish = offline_index.publish
    calls = 0

    def fail_append(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise offline_index.CoverageUnknown("injected append publication failure")
        return publish(*args, **kwargs)

    monkeypatch.setattr(offline_index, "publish", fail_append)
    report = fixture.run_six_reader_benchmark(tmp_path, filler_rows=20)

    assert report["fixture_lookup_passed"] is False
    assert report["reader_outcome_summary"]["succeeded"] == 6
    assert report["failures"] == [
        "append_publish_failed:CoverageUnknown('injected append publication failure')"
    ]
    assert report["index_construction"]["concurrent_append"]["error"] == report["failures"][0]


def _exit_without_observation(*args):
    request_spec = args[4]
    ready_queue = args[6]
    if request_spec["lane"] == fixture.DEFAULT_LANES[0]:
        ready_queue.put(request_spec["lane"])
        return
    fixture._reader_process_entry(*args)


def test_missing_reader_observation_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(fixture, "_reader_process_entry", _exit_without_observation)
    report = fixture.run_six_reader_benchmark(
        tmp_path, filler_rows=20, concurrent_append=False, barrier_timeout_s=5.0
    )

    missing_lane = fixture.DEFAULT_LANES[0]
    assert report["fixture_lookup_passed"] is False
    assert report["reader_outcome_summary"]["by_outcome_class"] == {
        "ok": 5, "missing_observation": 1
    }
    assert f"missing_observation:{missing_lane}" in report["failures"]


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
    assert obs.outcome_class == "reference_mismatch"
    assert any(m.startswith("closed:") for m in obs.reference_mismatches)
    assert any(m.startswith("answer:") for m in obs.reference_mismatches)


def test_cli_entrypoint_single_and_closed_start_series(tmp_path, capsys):
    out_path = tmp_path / "six_reader_report.json"
    code = fixture.main(
        ["--filler-rows", "50", "--no-concurrent-append", "--out", str(out_path)]
    )
    stdout_doc = json.loads(capsys.readouterr().out)
    file_doc = json.loads(out_path.read_text(encoding="utf-8"))
    assert stdout_doc == file_doc
    assert file_doc["schema"] == fixture.SCHEMA
    assert file_doc["database_start_mode"] == "closed_database_cold_start"
    assert file_doc["ordinary_closed_start"] is True
    assert file_doc["reader_outcome_summary"]["all_six_accounted_for"] is True
    assert file_doc["live_six_lane_acceptance"] == "unknown_offline_fixture_only"
    assert file_doc["control_and_failure_suite"]["all_passed"] is True
    assert code == (0 if file_doc["fixture_lookup_passed"] else 1)

    series_out = tmp_path / "series_report.json"
    series_code = fixture.main(
        [
            "--filler-rows",
            "50",
            "--no-concurrent-append",
            "--skip-controls",
            "--closed-start-trials",
            "2",
            "--out",
            str(series_out),
        ]
    )
    series_stdout = json.loads(capsys.readouterr().out)
    series_file = json.loads(series_out.read_text(encoding="utf-8"))
    assert series_stdout == series_file
    assert series_file["trials_run"] == 2
    assert series_file["total_reader_attempts"] == 12
    assert series_file["ordinary_closed_start"] is True
    assert series_code == (0 if series_file["all_trials_passed"] else 1)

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


def test_rejects_invalid_inputs(tmp_path):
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
    with pytest.raises(ValueError, match="database_start_mode"):
        fixture.run_six_reader_benchmark(
            tmp_path,
            filler_rows=0,
            concurrent_append=False,
            database_start_mode="unknown_mode",
        )
    with pytest.raises(ValueError, match="trials"):
        fixture.run_closed_start_series(tmp_path, trials=0)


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
