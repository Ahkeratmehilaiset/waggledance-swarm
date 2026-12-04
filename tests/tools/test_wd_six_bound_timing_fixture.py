"""Time six local worker substitutes against an isolated Bridge runtime."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Event, Lock
from time import perf_counter_ns
from uuid import NAMESPACE_URL, uuid5

import pytest

from tools import wd_wake_offline_index as index
from tools import wd_wake_six_timing as timing
from tools.bridge_event_writer import _PortableTestBackend, write_bridge_event
from tools.bridge_next_action import _open_requests_for_agent
from tools.wd_wake_six_reader_fixture import (
    DEFAULT_LANES,
    FixturePaths,
    compute_deterministic_answer,
    confirm_published_boundary,
    make_bound_reply,
    make_bound_request,
    make_fixture_paths,
)
from waggledance.core.bridge_log_reader import BridgeReadStatus, read_bridge_log
from waggledance.core.bridge_request_contract import reply_matches_request


ROOT = Path(__file__).resolve().parents[2]


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _clock(run, evidence):
    return {"clock_run_id": run, "monotonic_ns": perf_counter_ns(),
            "ts_utc": _utc(), "evidence_ref": evidence}


def _binding(request):
    return {
        "request_id": request["request_id"],
        "revision": request["payload"]["task_revision"],
        "responder": request["to"],
        "delivery_id": request["payload"]["delivery_id"],
    }


def _answer(request):
    return compute_deterministic_answer(
        request_id=request["request_id"],
        revision=request["payload"]["task_revision"],
        responder=request["to"],
        challenge=request["payload"]["challenge"],
    )


def _wire_event(event, cwd):
    event.update(pid=os.getpid(), cwd=str(cwd))
    identities = [event, *event.get("expected_responders", {}).values()]
    if "in_reply_to_requester" in event:
        identities.append(event["in_reply_to_requester"])
    for identity in identities:
        identity["agent_uuid"] = str(uuid5(NAMESPACE_URL, "offline-wake/" + identity["agent_uuid"]))
    return event


def _snapshot(path, generation):
    snapshot = read_bridge_log(path, generation_path=generation)
    assert snapshot.status is BridgeReadStatus.OK, snapshot.reason
    return snapshot.rows


def _bound(request, reply, request_position, reply_position):
    return reply_matches_request(
        request, reply, request["to"], require_explicit_correlation=True,
        request_position=request_position, reply_position=reply_position,
    )


def _dispatch_command(paths, log, boundary, binding):
    return [
        sys.executable, "-B", "-m", "tools.wd_wake_dispatch_read",
        "--index", str(paths.index), "--log", str(log),
        "--wake-generation-path", str(paths.generation),
        "--boundary-json", json.dumps(asdict(boundary), separators=(",", ":")),
        "--request-id", binding["request_id"],
        "--revision-json", json.dumps(binding["revision"]),
        "--responder", binding["responder"],
    ]


def _dispatch(command):
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("AGENT_BRIDGE_", "WD_BRIDGE_"))
    }
    result = subprocess.run(
        command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert report["coverage"] == "known"
    return report


def _run_lane(row, *, ready, release, bridge, paths, run, log_lock, writer):
    ready.wait(timeout=20)
    assert release.wait(timeout=20), "fixture release was not observed"

    def observe(phase, evidence, **fields):
        row["observations"].append({
            "phase": phase, "binding": row["binding"], **_clock(run, evidence), **fields,
        })

    observe("turn_start", "local worker observed shared release")
    dispatch = _dispatch(row["dispatch_command"])
    row["indexed_read"] = dispatch
    request = row["request"]
    assert dispatch["result"]["request"]["event"] == request
    assert dispatch["result"]["closed"] is False
    with log_lock:
        rows = _snapshot(bridge / "shared/events.jsonl", paths.generation)
        assert _open_requests_for_agent(agent=row["lane"], events=rows) == [request]
    observe("verified_read", "indexed bytes and current private canonical controls verified",
            request_verified=True, controls="clear")
    observe("first_task_operation", "deterministic fixture computation entered")
    reply = _wire_event(make_bound_reply(request, ts_utc=_utc(), answer=_answer(request)), bridge)
    observe("result_ready", "bound deterministic result constructed")
    with log_lock:
        rows = _snapshot(bridge / "shared/events.jsonl", paths.generation)
        assert _open_requests_for_agent(agent=row["lane"], events=rows) == [request]
        position = len(rows)
        assert _bound(request, reply, row["request_position"], position)
        receipt = write_bridge_event(
            bridge_root=bridge, event=reply, write_sidecars=False, backend=writer,
        )
        observe("durable_write", "transactional writer returned after fsync",
                canonical_durable=receipt.canonical_durable,
                reply_position=position, reply=reply)
        row["writer_receipt"] = {**asdict(receipt), "events_path": str(receipt.events_path)}
        assert receipt.delivery_status == "canonical"
        assert receipt.canonical_durable and receipt.checkpoint_advanced
        stored = _snapshot(receipt.events_path, paths.generation)
        assert len(stored) == position + 1 and stored[position] == reply
        assert _bound(request, stored[position], row["request_position"], position)
        assert not _open_requests_for_agent(agent=row["lane"], events=stored)


def _write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")


@pytest.mark.parametrize("mode", ["cold", "warm"])
def test_six_local_workers_measure_bound_read_and_durable_reply(tmp_path, mode):
    bridge = tmp_path / "bridge"
    log = bridge / "shared/events.jsonl"
    log.parent.mkdir(parents=True)
    paths = make_fixture_paths(tmp_path / "index")
    writer = _PortableTestBackend()
    requests = [_wire_event(make_bound_request(lane, suffix=mode), bridge) for lane in DEFAULT_LANES]
    wrong_reply = _wire_event(make_bound_reply(requests[0], nonce="deliberately-wrong"), bridge)
    for event in [*requests, wrong_reply]:
        receipt = write_bridge_event(
            bridge_root=bridge, event=event, write_sidecars=False, backend=writer,
        )
        assert receipt.canonical_durable
    assert not _bound(requests[0], wrong_reply, 0, len(requests))
    build_start = perf_counter_ns()
    publication = index.publish(paths.index, log, paths.generation)
    boundary = confirm_published_boundary(
        FixturePaths(paths.index, log, paths.generation), publication.boundary,
    )
    build_ms = (perf_counter_ns() - build_start) / 1e6

    lanes = []
    for position, request in enumerate(requests):
        binding = _binding(request)
        command = _dispatch_command(paths, log, boundary, binding)
        if mode == "warm":
            assert _dispatch(command)["result"]["request"]["event"] == request
        lanes.append({
            "lane": request["to"], "binding": binding,
            "request": request, "request_position": position,
            "expected_result": {"answer": _answer(request)}, "observations": [],
            "dispatch_command": command,
        })

    run = f"six-private-{mode}"
    ready = Barrier(len(lanes) + 1)
    release = Event()
    log_lock = Lock()
    with ThreadPoolExecutor(max_workers=len(lanes)) as workers:
        pending = [
            workers.submit(_run_lane, row, ready=ready, release=release,
                           bridge=bridge, paths=paths, run=run, log_lock=log_lock, writer=writer)
            for row in lanes
        ]
        ready.wait(timeout=20)
        release_record = _clock(run, "all six private requests released together")
        for row in lanes:
            row["observations"].append({
                "phase": "queue", "binding": row["binding"],
                **_clock(run, "local fixture queued lane for common release"),
            })
        release.set()
        for task in pending:
            task.result(timeout=30)

    assert len(_snapshot(log, paths.generation)) == 13
    assert wrong_reply in [
        candidate["event"] for candidate in lanes[0]["indexed_read"]["result"]["reply_candidates"]
    ]
    capture = {
        "schema": timing.INPUT_SCHEMA, "reader_mode": mode, "observation_kind": "fixture",
        "release": release_record, "expected_roster": list(DEFAULT_LANES),
        "unavailable_lanes": [], "lanes": lanes, "index_build_ms": build_ms,
        "index_publication": asdict(publication), "canonical_log": str(log),
        "scope": {
            "reader": "six real staged indexed-reader CLI processes",
            "worker": "local fixture scheduler and deterministic compute",
            "writer": "real append transaction and filesystem fsync with process-local test backend",
            "cold": "no earlier fixture lookup; operating-system cache uncontrolled",
            "warm": "one untimed prior lookup per lane; measured readers are new processes",
            "unmeasured": ["native queue and coalescing", "adapter delivery", "model turn",
                           "installed control rechecks", "Windows global mutex and live load"],
        },
    }
    report = timing.evaluate(capture)
    negative = deepcopy(capture)
    forged = negative["lanes"][0]["observations"][-1]
    forged.update(reply=wrong_reply, reply_position=len(requests))
    negative_report = timing.evaluate(negative)
    _write_json(tmp_path / "capture.json", capture)
    _write_json(tmp_path / "timing-report.json", report)
    _write_json(tmp_path / "binding-negative-report.json", negative_report)
    assert report["verdict"] == "pass", report
    assert report["live_acceptance"] == "unmeasured"
    failed_lane = negative_report["lanes"][0]
    assert negative_report["verdict"] == "unmeasured"
    assert {"code": "reply_binding_mismatch", "phase": "durable_write"} in failed_lane["issues"]
    assert failed_lane["delays_ms"]["reply_publication"] is None
