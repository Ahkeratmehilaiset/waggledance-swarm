# SPDX-License-Identifier: BUSL-1.1
"""Synthetic observations for the offline acceptance evaluator."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tools import wd_wake_six_timing as timing


LANES = ("codex-lead-1", "codex-tools-1", "fable-5", "claude-rco-1", "claude-rco-2", "gemini-build-1")
ROOT = Path(__file__).resolve().parents[2]


def _identity(lane):
    return {"agent_uuid": f"{lane}-uuid", "session_id": f"{lane}-session", "run_id": f"{lane}-run"}


def _observation(ns):
    return {"clock_run_id": "host-a:fixture-clock-1", "monotonic_ns": ns, "ts_utc": "2026-12-03T11:00:00Z"}


@pytest.fixture
def capture():
    release_ns = 100_000_000_000
    rows = []
    for i, lane in enumerate(LANES):
        binding = {
            "request_id": f"fixture-request-{i}", "revision": 1,
            "responder": lane, "delivery_id": f"fixture-delivery-{i}",
        }
        request = {
            "agent": "operator", **_identity("operator"), "to": lane, "type": "message",
            "status": "requested", "task_id": "fixture/six-timing", "ts_utc": "2026-12-03T10:59:59Z",
            "request_id": binding["request_id"], "request_digest": "a" * 64,
            "expected_responders": {lane: _identity(lane)},
            "payload": {"task_revision": 1, "nonce": f"fixture-nonce-{i}"},
        }
        result = {"sum": i + 2}
        reply = {
            "agent": lane, **_identity(lane), "to": "operator", "type": "message",
            "status": "answered", "task_id": request["task_id"], "ts_utc": "2026-12-03T11:00:01Z",
            "in_reply_to_request_id": binding["request_id"], "in_reply_to_request_digest": request["request_digest"],
            "in_reply_to_requester": {"agent": "operator", **_identity("operator")},
            "payload": {**request["payload"], "result": deepcopy(result)},
        }
        work_ns = release_ns + (i + 1) * 1_000_000_000
        ready_ns = work_ns + 100_000_000
        phases = [
            ("queue", release_ns + 100_000_000, {}),
            ("turn_start", release_ns + 200_000_000, {}),
            ("verified_read", release_ns + 300_000_000, {"request_verified": True, "controls": "clear"}),
            ("first_task_operation", work_ns, {}),
            ("result_ready", ready_ns, {}),
            ("durable_write", ready_ns + (i + 1) * 400_000_000, {
                "reply": reply, "reply_position": 100 + i, "canonical_durable": True,
            }),
        ]
        rows.append({
            "lane": lane, "binding": binding, "request": request, "request_position": i,
            "expected_result": result,
            "observations": [
                {"phase": phase, **_observation(ns), "evidence_ref": f"fixture/{lane}/{phase}",
                 "binding": dict(binding), **extra}
                for phase, ns, extra in phases
            ],
        })
    return {
        "schema": timing.INPUT_SCHEMA, "observation_kind": "fixture", "reader_mode": "cold",
        "expected_roster": list(LANES), "unavailable_lanes": [],
        "release": {**_observation(release_ns), "evidence_ref": "fixture/release"},
        "lanes": rows,
    }


def _codes(report):
    return {issue["code"] for issue in report["issues"]} | {
        issue["code"] for row in report["lanes"] for issue in row["issues"]
    }


def _phase(capture, phase):
    return next(row for row in capture["lanes"][0]["observations"] if row["phase"] == phase)


def test_fixture_reports_every_delay_and_slowest_but_no_live_acceptance(capture):
    report = timing.evaluate(capture)
    assert report["verdict"] == "pass"
    assert report["live_acceptance"] == "unmeasured"
    assert report["observation_kind"] == "fixture"
    phases = report["lanes"][0]["observed_phases"]
    assert tuple(phases) == timing.PHASES
    assert phases["durable_write"]["evidence_ref"].endswith("/durable_write")
    assert [row["delays_ms"]["wake_to_work"] for row in report["lanes"]] == [1000, 2000, 3000, 4000, 5000, 6000]
    assert [row["delays_ms"]["reply_publication"] for row in report["lanes"]] == [400, 800, 1200, 1600, 2000, 2400]
    assert report["slowest_observed"]["end_to_end"] == {"lane": LANES[-1], "ms": 8500}
    assert report["slowest_observed"]["wake_to_work"] == {"lane": LANES[-1], "ms": 6000}
    assert report["slowest_observed"]["reply_publication"] == {"lane": LANES[-1], "ms": 2400}


def test_live_label_is_separate_and_clock_is_independent_of_utc(capture):
    # This fixture exercises label handling only. It adds no live observation.
    capture.update(observation_kind="live", reader_mode="warm")
    _phase(capture, "first_task_operation")["ts_utc"] = "2026-12-03T10:00:00Z"
    report = timing.evaluate(capture)
    assert report["live_acceptance"] == report["verdict"] == "pass"
    assert report["reader_mode"] == "warm"
    assert report["lanes"][0]["delays_ms"]["wake_to_work"] == 1000


@pytest.mark.parametrize("extra,verdict", [(0, "pass"), (1, "fail")])
def test_deadlines_are_inclusive_without_rounding(capture, extra, verdict):
    start = capture["release"]["monotonic_ns"]
    first = start + 10_000_000_000 + extra
    ready = first + 100_000_000
    _phase(capture, "first_task_operation")["monotonic_ns"] = first
    _phase(capture, "result_ready")["monotonic_ns"] = ready
    _phase(capture, "durable_write")["monotonic_ns"] = ready + 5_000_000_000 + extra
    report = timing.evaluate(capture)
    assert report["verdict"] == verdict
    assert ("deadline_missed" in _codes(report)) == bool(extra)


@pytest.mark.parametrize("case,code", [
    ("missing-phase", "missing_phase"),
    ("duplicate-phase", "duplicate_phase"),
    ("wrong-binding", "observation_binding_mismatch"),
    ("missing-binding", "missing_request_binding"),
    ("wrong-revision-type", "observation_binding_mismatch"),
    ("mixed-clock", "mixed_clock_runs"),
    ("non-monotonic", "phase_order"),
    ("unverified-read", "missing_verified_read_evidence"),
    ("control-hold", "controls_not_clear"),
    ("missing-durable", "missing_canonical_durable_evidence"),
    ("bad-reply-position", "reply_binding_mismatch"),
    ("wrong-reply", "reply_binding_mismatch"),
    ("wrong-answer", "wrong_answer"),
    ("missing-answer", "missing_answer_evidence"),
    ("partial", "partial_roster"),
    ("wrong-roster", "wrong_roster"),
    ("duplicate-lane", "duplicate_lane"),
    ("duplicate-request", "duplicate_request_id"),
    ("duplicate-delivery", "duplicate_delivery_id"),
    ("unavailable", "unavailable_lanes"),
])
def test_observation_failures_have_explicit_reasons(capture, case, code):
    row = capture["lanes"][0]
    if case == "missing-phase":
        row["observations"].pop(0)
    elif case == "duplicate-phase":
        row["observations"].append(deepcopy(row["observations"][0]))
    elif case == "wrong-binding":
        _phase(capture, "first_task_operation")["binding"]["delivery_id"] = "other"
    elif case == "missing-binding":
        del row["request"]["expected_responders"]
    elif case == "wrong-revision-type":
        _phase(capture, "first_task_operation")["binding"]["revision"] = True
    elif case == "mixed-clock":
        _phase(capture, "result_ready")["clock_run_id"] = "other-clock"
    elif case == "non-monotonic":
        _phase(capture, "first_task_operation")["monotonic_ns"] = capture["release"]["monotonic_ns"]
    elif case == "unverified-read":
        del _phase(capture, "verified_read")["request_verified"]
    elif case == "control-hold":
        _phase(capture, "verified_read")["controls"] = "hold"
    elif case == "missing-durable":
        del _phase(capture, "durable_write")["canonical_durable"]
    elif case == "bad-reply-position":
        _phase(capture, "durable_write")["reply_position"] = row["request_position"]
    elif case == "wrong-reply":
        _phase(capture, "durable_write")["reply"]["payload"]["nonce"] = "other"
    elif case == "wrong-answer":
        _phase(capture, "durable_write")["reply"]["payload"]["result"] = {"sum": 2.0}
    elif case == "missing-answer":
        del row["expected_result"]
    elif case == "partial":
        capture["lanes"].pop()
    elif case == "wrong-roster":
        capture["expected_roster"][0] = "other"
    elif case == "duplicate-lane":
        capture["lanes"][-1] = deepcopy(row)
    elif case == "duplicate-request":
        capture["lanes"][-1]["binding"]["request_id"] = row["binding"]["request_id"]
    elif case == "duplicate-delivery":
        capture["lanes"][-1]["binding"]["delivery_id"] = row["binding"]["delivery_id"]
    elif case == "unavailable":
        capture["unavailable_lanes"] = [LANES[-1]]
    report = timing.evaluate(capture)
    assert code in _codes(report)
    assert report["verdict"] == ("fail" if case == "wrong-answer" else "unmeasured")
    if case in {"wrong-binding", "wrong-revision-type", "control-hold", "unverified-read", "non-monotonic"}:
        assert report["lanes"][0]["delays_ms"]["wake_to_work"] is None
    if case in {"mixed-clock", "missing-durable", "bad-reply-position", "wrong-reply", "wrong-answer"}:
        assert report["lanes"][0]["delays_ms"]["reply_publication"] is None


def test_cli_evaluates_only_the_supplied_fixture(capture, tmp_path):
    path = tmp_path / "timing.json"
    original = json.dumps(capture).encode("utf-8")
    path.write_bytes(original)
    completed = subprocess.run(
        [sys.executable, "-B", str(ROOT / "tools" / "wd_wake_six_timing.py"), str(path)],
        cwd=ROOT, capture_output=True, encoding="utf-8", timeout=15, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == timing.evaluate(capture)
    assert path.read_bytes() == original