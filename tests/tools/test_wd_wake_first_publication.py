# SPDX-License-Identifier: BUSL-1.1
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from tools import wd_wake_first_publication as boot
from tools.wd_wake_dispatch_read import _boundary
from tools.wd_wake_offline_index import CoverageUnknown, lookup


def fleet(tmp_path):
    run = tmp_path / "run-one"
    run.mkdir()
    (run / "wake-fleet.json").write_text(json.dumps({
        "schema": "wd.wake-fleet.v1", "fleet_run_id": run.name,
    }))
    (run / "wake-log-generation.json").write_text(json.dumps({"generation": "d" * 32}))
    log = tmp_path / "fixture.jsonl"
    log.write_bytes(b'{"type":"liveness"}\n')
    return run, log


def test_ready_boundary_is_committed_and_single_owner(tmp_path):
    run, log = fleet(tmp_path)
    record = boot.publish_first(run, log)
    state = run / "wake-index" / "state.json"
    assert json.loads(state.read_bytes()) == record
    assert record["state"] == "ready"
    assert record["boundary"]["log"]["offset"] == log.stat().st_size
    assert record["boundary"]["log"]["generation"] == "d" * 32
    with pytest.raises(FileExistsError):
        boot.publish_first(run, log)
    assert json.loads(state.read_bytes()) == record


def test_missing_log_records_failure_for_verified_run(tmp_path):
    run, _ = fleet(tmp_path)
    with pytest.raises(FileNotFoundError):
        boot.publish_first(run, tmp_path / "missing.jsonl")
    failed = json.loads((run / "wake-index" / "state.json").read_bytes())
    assert failed["state"] == "failed"
    assert failed["fleet_run_id"] == run.name
    assert failed["generation"] == "d" * 32
    assert failed["publisher_pid"] > 0
    assert "boundary" not in failed


def test_invalid_run_identity_creates_no_index_directory(tmp_path):
    run, log = fleet(tmp_path)
    (run / "wake-log-generation.json").write_text('{"generation":"invalid"}')
    with pytest.raises(ValueError, match="invalid run identity"):
        boot.publish_first(run, log)
    assert not (run / "wake-index").exists()


@pytest.mark.parametrize("record_name", ["wake-fleet.json", "wake-log-generation.json"])
def test_private_launcher_records_failure_before_index_build(tmp_path, record_name):
    run, log = fleet(tmp_path)
    (run / record_name).unlink()
    result = subprocess.run(
        [sys.executable, boot.__file__, "--follow", "--run-directory", str(run), "--log", str(log)],
        env={**os.environ, "WD_WAKE_PUBLISHER_RUN": str(run), "WD_WAKE_PUBLISHER_RUN_ID": run.name,
             "WD_WAKE_PUBLISHER_GENERATION": "d" * 32},
        capture_output=True, timeout=15,
    )
    assert result.returncode == 1
    state = json.loads((run / "wake-index/state.json").read_bytes())
    assert (state["state"], state["fleet_run_id"], state["generation"]) == ("failed", run.name, "d" * 32)
    assert state["publisher_pid"] > 0
    assert "boundary" not in state


def test_stale_launcher_identity_cannot_create_index(tmp_path, monkeypatch):
    run, log = fleet(tmp_path)
    monkeypatch.setenv("WD_WAKE_PUBLISHER_RUN", str(run))
    monkeypatch.setenv("WD_WAKE_PUBLISHER_RUN_ID", "older-run")
    monkeypatch.setenv("WD_WAKE_PUBLISHER_GENERATION", "d" * 32)
    with pytest.raises(ValueError, match="launch identity"):
        boot.publish_first(run, log, follow=True)
    assert not (run / "wake-index").exists()


def test_generation_changed_after_launch_records_failure(tmp_path, monkeypatch):
    run, log = fleet(tmp_path)
    monkeypatch.setenv("WD_WAKE_PUBLISHER_RUN", str(run))
    monkeypatch.setenv("WD_WAKE_PUBLISHER_RUN_ID", run.name)
    monkeypatch.setenv("WD_WAKE_PUBLISHER_GENERATION", "a" * 32)
    with pytest.raises(ValueError, match="generation changed"):
        boot.publish_first(run, log, follow=True)
    state = json.loads((run / "wake-index/state.json").read_bytes())
    assert (state["state"], state["generation"]) == ("failed", "a" * 32)
    assert "boundary" not in state


def test_unfinished_build_cannot_publish_ready(tmp_path, monkeypatch):
    run, log = fleet(tmp_path)
    state = run / "wake-index" / "state.json"

    def interrupted(*args):
        assert json.loads(state.read_bytes())["state"] == "building"
        raise OSError("fixture disk unavailable")

    monkeypatch.setattr(boot, "publish", interrupted)
    with pytest.raises(OSError, match="fixture disk unavailable"):
        boot.publish_first(run, log)
    failed = json.loads(state.read_bytes())
    assert failed["state"] == "failed"
    assert "boundary" not in failed


def test_one_shot_partial_row_remains_failed(tmp_path):
    run, log = fleet(tmp_path)
    with log.open("ab") as stream:
        stream.write(b'{"unfinished":')
    with pytest.raises(CoverageUnknown, match="partial"):
        boot.publish_first(run, log)
    failed = json.loads((run / "wake-index/state.json").read_bytes())
    assert failed["state"] == "failed"
    assert "boundary" not in failed


@pytest.mark.parametrize("tail", [b"x" * 32, b"invalid JSON\n"],
                         ids=["oversized-unterminated", "invalid-complete"])
def test_follow_other_coverage_failures_remain_failed(tmp_path, monkeypatch, tail):
    from tools import wd_wake_offline_index as index

    run, log = fleet(tmp_path)
    monkeypatch.setattr(index, "MAX_ROW_BYTES", 31)
    with log.open("ab") as stream:
        stream.write(tail)
    states = []
    write_state = boot._write_state
    stop = run / ("wake-stop-" + hashlib.sha256(run.name.encode()).hexdigest().upper())

    def observe(directory, record):
        write_state(directory, record)
        states.append(record)
        if record["state"] in {"awaiting_append", "failed"}:
            stop.touch()

    monkeypatch.setattr(boot, "_write_state", observe)
    with pytest.raises(CoverageUnknown):
        boot.publish_first(run, log, follow=True)
    assert [record["state"] for record in states] == ["building", "failed"]
    assert states[1]["failure_kind"] == "unindexable_log"
    assert "boundary" not in states[1]


def test_only_limited_parent_can_start_publisher_after_verified_context():
    reboot = Path(__file__).resolve().parents[2] / "ops/windows/reboot"
    launcher = (reboot / "start-wd-all.ps1").read_text(encoding="utf-8-sig")
    wrapper = (reboot / "Deploy-WdRebootBundle.ps1").read_text(encoding="utf-8-sig")
    assert "wd_wake_first_publication.py" not in launcher
    assert launcher.index("  Initialize-WdFleetWakeGeneration -BundleRoot") < launcher.index(
        "  Write-Host 'Updating Grok Build once")
    assert wrapper.index("$wdContextHash = Receive-WdWakeRestoreChildContext") < wrapper.index(
        "$wdPublisher = Start-WdWakePublisherAfterRetirement") < wrapper.index("Confirm-WdWakeRestoreReady -Channel")


def test_follow_publishes_completed_append_and_observes_run_stop(tmp_path):
    run, log = fleet(tmp_path)
    state = run / "wake-index" / "state.json"
    stop = run / ("wake-stop-" + hashlib.sha256(run.name.encode()).hexdigest().upper())
    process = subprocess.Popen([sys.executable, boot.__file__, "--follow", "--run-directory",
                                str(run), "--log", str(log)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def wait_for(predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail(process.stderr.read().decode())
            if state.exists():
                record = json.loads(state.read_bytes())
                if predicate(record):
                    return record
            time.sleep(0.05)
        pytest.fail("timed out waiting for publisher state")

    try:
        first = wait_for(lambda row: row["state"] == "ready")
        event = {"agent": "operator", "to": "test-lane", "type": "message", "status": "requested",
                 "task_id": "test/wake", "ts_utc": "2026-12-04T11:00:00Z", "request_id": "post-boot",
                 "request_digest": "a" * 64, "payload": {"task_revision": "01"},
                 "expected_responders": {"test-lane": {"agent_uuid": "test", "run_id": "run", "session_id": "s"}}}
        paths = (run / "wake-index" / "index.sqlite", log, run / "wake-log-generation.json")
        query = {"request_id": "post-boot", "revision": "01", "responder": "test-lane"}
        with log.open("ab") as stream:
            stream.write(json.dumps(event).encode())
        partial = wait_for(lambda row: row["state"] == "awaiting_append")
        assert "boundary" not in partial
        with log.open("ab") as stream:
            stream.write(b'\n')
        later = wait_for(lambda row: row["state"] == "ready" and
                         row["boundary"]["log"]["offset"] == log.stat().st_size)
        assert later["boundary"]["snapshot_id"] == first["boundary"]["snapshot_id"] + 1
        with pytest.raises(CoverageUnknown):
            lookup(*paths, _boundary(first["boundary"]), **query)
        assert lookup(*paths, _boundary(later["boundary"]), **query).request.event == event
        stop.touch()
        assert process.wait(timeout=10) == 0
        assert json.loads(state.read_bytes())["state"] == "stopped"
    finally:
        stop.touch(exist_ok=True)
        if process.poll() is None:
            process.wait(timeout=10)
