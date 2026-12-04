# SPDX-License-Identifier: BUSL-1.1
"""Run the dispatch reader against synthetic published boundaries."""

from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tools import wd_wake_offline_index as index


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "wd_wake_dispatch_read.py"
REQUEST_ID = "fixture-request"
RESPONDER = "codex-tools-1"


def _identity(lane):
    return {"agent_uuid": f"{lane}-uuid", "session_id": f"{lane}-session", "run_id": f"{lane}-run"}


def _append(log, event):
    with log.open("ab") as stream:
        stream.write(json.dumps(event).encode("utf-8") + b"\n")


@pytest.fixture()
def capture(tmp_path):
    db = tmp_path / "capture.sqlite"
    log = tmp_path / "events.jsonl"
    private = tmp_path / "wake"
    private.mkdir()
    generation = private / "wake-log-generation.json"
    generation.write_text('{"generation":"fixture-g1"}', encoding="utf-8")
    request = {
        "agent": "operator", **_identity("operator"), "to": RESPONDER,
        "type": "message", "status": "requested", "task_id": "fixture/dispatch",
        "ts_utc": "2026-12-03T11:00:00Z", "request_id": REQUEST_ID,
        "request_digest": "a" * 64, "expected_responders": {RESPONDER: _identity(RESPONDER)},
        "payload": {"task_revision": 1, "nonce": "fixture-nonce"},
    }
    _append(log, request)
    paths = (db, log, generation)
    return paths, index.publish(*paths).boundary, request


def _run(paths, boundary, *, request_id=REQUEST_ID, revision_json="1", responder=RESPONDER):
    db, log, generation = paths
    boundary_json = boundary if isinstance(boundary, str) else json.dumps(asdict(boundary))
    completed = subprocess.run(
        [
            sys.executable, "-B", str(SCRIPT),
            "--index", str(db), "--log", str(log),
            "--wake-generation-path", str(generation),
            "--boundary-json", boundary_json, "--request-id", request_id,
            "--revision-json", revision_json, "--responder", responder,
        ],
        cwd=ROOT, capture_output=True, encoding="utf-8", timeout=15, check=False,
    )
    assert not completed.stderr, completed.stderr
    wire = json.loads(completed.stdout)
    assert wire["schema"] == "wd.wake-dispatch-read.v1"
    assert wire["authority_effect"] == "none"
    return completed.returncode, wire


def test_bound_read_preserves_boundary_closure_controls_and_queue(capture):
    paths, boundary, request = capture
    db, log, generation = paths
    control = {
        "agent": "operator", "type": "decision", "status": "hold",
        "task_id": request["task_id"], "ts_utc": "2026-12-03T11:00:10Z",
    }
    reply = {
        "agent": RESPONDER, **_identity(RESPONDER), "to": request["agent"],
        "type": "message", "status": "answered", "task_id": request["task_id"],
        "ts_utc": "2026-12-03T11:00:20Z", "in_reply_to_request_id": REQUEST_ID,
        "in_reply_to_request_digest": request["request_digest"],
        "in_reply_to_requester": {"agent": request["agent"], **_identity("operator")},
        "payload": request["payload"],
    }
    _append(log, control)
    _append(log, reply)
    later = index.publish(*paths).boundary
    captured_queue = index.AcceptedCapture(later.log, ())
    with_queue = index.publish(*paths, accepted=captured_queue).boundary
    input_bytes = {path: path.read_bytes() for path in paths}

    code, old = _run(paths, boundary)
    assert code == 0
    assert old["coverage"] == "known"
    assert old["query"] == {"request_id": REQUEST_ID, "revision": 1, "responder": RESPONDER}
    assert old["result"]["boundary"] == asdict(boundary)
    assert old["result"]["request"]["event"] == request
    assert old["result"]["closed"] is False
    assert old["result"]["controls"] == old["result"]["reply_candidates"] == []
    assert old["result"]["accepted_pending"] is None

    code, current = _run(paths, with_queue)
    assert code == 0
    assert current["coverage"] == "known"
    assert current["result"]["boundary"] == asdict(with_queue)
    assert current["result"]["closed"] is True
    assert [row["event"] for row in current["result"]["controls"]] == [control]
    assert [row["event"] for row in current["result"]["reply_candidates"]] == [reply]
    assert current["result"]["accepted_pending"] == []
    assert 0 < current["result"]["canonical_bytes_read"] <= log.stat().st_size
    assert {path: path.read_bytes() for path in paths} == input_bytes
    assert not log.with_name("events.generation.json").exists()


@pytest.mark.parametrize(
    "change",
    ["request-id", "responder", "revision-type", "revision-invalid", "pin", "duplicate-pin-field",
     "expired-pin", "generation", "missing-generation", "canonical-generation"],
)
def test_unknown_does_not_report_absence_or_open_state(capture, change):
    paths, boundary, _ = capture
    db, log, generation = paths
    options = {}
    if change == "request-id":
        options["request_id"] = "other-request"
    elif change == "responder":
        options["responder"] = "other-agent"
    elif change == "revision-type":
        options["revision_json"] = "true"
    elif change == "revision-invalid":
        options["revision_json"] = "[1]"
    elif change == "pin":
        boundary = replace(boundary, log=replace(boundary.log, prefix_sha256="b" * 64))
    elif change == "duplicate-pin-field":
        encoded = json.dumps(asdict(boundary))
        boundary = '{"snapshot_id":1,' + encoded[1:]
    elif change == "expired-pin":
        for _ in range(index.RETAINED_BOUNDARIES):
            index.publish(*paths)
    elif change == "generation":
        generation.write_text('{"generation":"fixture-g2"}', encoding="utf-8")
    elif change == "missing-generation":
        canonical = log.with_name("events.generation.json")
        canonical.write_bytes(generation.read_bytes())
        paths = (db, log, generation.with_name("missing.json"))
    elif change == "canonical-generation":
        canonical = log.with_name("events.generation.json")
        canonical.write_bytes(generation.read_bytes())
        paths = (db, log, canonical)
    code, wire = _run(paths, boundary, **options)
    assert code == 1
    assert wire["coverage"] == "unknown"
    assert wire["result"] is None
    assert wire["reason"]