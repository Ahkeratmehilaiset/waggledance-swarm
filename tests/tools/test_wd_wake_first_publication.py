# SPDX-License-Identifier: BUSL-1.1
import json
from pathlib import Path

import pytest

from tools import wd_wake_first_publication as boot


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


def test_launcher_orders_publication_after_roster_before_lanes():
    source = (Path(__file__).resolve().parents[2] / "ops/windows/reboot/start-wd-all.ps1").read_text()
    assert source.index("  Initialize-WdFleetWakeGeneration -BundleRoot") < source.index(
        "-Tool 'tools/wd_wake_first_publication.py'"
    ) < source.index("  Write-Host 'Updating Grok Build once")
