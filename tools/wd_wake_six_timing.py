# SPDX-License-Identifier: BUSL-1.1
"""Evaluate one offline capture under the six-lane wake acceptance specification.

Input is wd.wake-six-timing-input.v1 JSON with observation_kind (fixture/live),
reader_mode (cold/warm), expected_roster, unavailable_lanes, release and lanes.
Release and observation records carry clock_run_id (host/clock epoch),
monotonic_ns, ts_utc (UTC correlation only) and evidence_ref. Each lane carries
lane, binding, canonical request, request_position and expected_result.
Repeat the binding (request_id, revision, responder, delivery_id) at queue,
turn_start, verified_read, first_task_operation, result_ready and durable_write.
Positions come from the canonical log observer, not payloads. A verified_read
includes request_verified=true and controls="clear". A durable_write includes
canonical_durable=true, reply and reply_position. Declare expected_result in the
test plan before release; compare it to the canonical reply's payload.result.
References and custody assertions are supplied by the observer; this tool does
not fetch references, read the Bridge, or turn a fixture into live evidence.

Usage: python -m tools.wd_wake_six_timing <capture.json>
Exit 0 is pass for this capture, 1 is measured failure, 2 is unmeasured or usage.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import timedelta
import json
from pathlib import Path
import re
import sys
from typing import Any, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.bridge_next_action import _is_answer_like, _is_request_like  # noqa: E402
from waggledance.core.bridge_log_reader import parse_bridge_json_object  # noqa: E402
from waggledance.core.bridge_request_contract import field, reply_matches_request, timestamp  # noqa: E402


INPUT_SCHEMA = "wd.wake-six-timing-input.v1"
REPORT_SCHEMA = "wd.wake-six-timing-report.v1"
PHASES = ("queue", "turn_start", "verified_read", "first_task_operation", "result_ready", "durable_write")
MEASURES = ("wake_to_work", "reply_publication", "end_to_end")
LIMIT_NS = {"wake_to_work": 10_000_000_000, "reply_publication": 5_000_000_000}
BINDING_FIELDS = {"request_id", "revision", "responder", "delivery_id"}
IDENTITY_FIELDS = ("agent_uuid", "session_id", "run_id")
FAILURE_CODES = {"wrong_answer", "deadline_missed"}


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _position(value: object) -> bool:
    return type(value) is int and value >= 0


def _clock(record: object) -> bool:
    if not isinstance(record, dict):
        return False
    utc = timestamp(record.get("ts_utc")) if isinstance(record.get("ts_utc"), str) else None
    return (
        _text(record.get("clock_run_id"))
        and _position(record.get("monotonic_ns"))
        and utc is not None
        and utc.utcoffset() == timedelta(0)
        and _text(record.get("evidence_ref"))
    )


def _same_json(left: Any, right: Any) -> bool:
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)


def _revision_matches(value: Any, expected: Any) -> bool:
    return type(value) is type(expected) and value == expected


def _request_problem(row: dict, lane: str) -> str | None:
    binding, request = row.get("binding"), row.get("request")
    if (
        not isinstance(binding, dict) or set(binding) != BINDING_FIELDS
        or not all(_text(binding[key]) for key in ("request_id", "responder", "delivery_id"))
        or (binding["revision"] is not None and type(binding["revision"]) not in (str, int, bool))
        or not isinstance(request, dict) or not _position(row.get("request_position"))
    ):
        return "missing_request_binding"
    responders = field(request, "expected_responders")
    identity = responders.get(lane) if isinstance(responders, dict) else None
    digest = field(request, "request_digest")
    if (
        not all(_text(request.get(key)) for key in ("agent", "task_id", *IDENTITY_FIELDS))
        or not isinstance(identity, dict) or not all(_text(identity.get(key)) for key in IDENTITY_FIELDS)
        or not isinstance(digest, str) or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None
        or timestamp(request.get("ts_utc")) is None
    ):
        return "missing_request_binding"
    if (
        binding["responder"] != lane or request.get("to") != lane or set(responders) != {lane}
        or field(request, "request_id") != binding["request_id"]
        or not _revision_matches(field(request, "task_revision"), binding["revision"])
        or request.get("request_binding_conflict") or not _is_request_like(request)
    ):
        return "request_binding_mismatch"
    return None


def _phase_records(
    row: dict, release: dict | None, binding: dict | None, issues: list[dict],
) -> dict[str, dict]:
    records: dict[str, list[dict]] = {phase: [] for phase in PHASES}
    observations = row.get("observations")
    if not isinstance(observations, list):
        issues.append({"code": "invalid_observations"})
        observations = []
    for observation in observations:
        phase = observation.get("phase") if isinstance(observation, dict) else None
        if not isinstance(phase, str) or phase not in records:
            issues.append({"code": "invalid_phase"})
        else:
            records[phase].append(observation)

    valid = {}
    for phase, entries in records.items():
        problem = None
        if not entries:
            problem = "missing_phase"
        elif len(entries) != 1:
            problem = "duplicate_phase"
        else:
            observation = entries[0]
            if not _clock(observation):
                problem = "invalid_phase_evidence"
            elif release is None or observation["clock_run_id"] != release["clock_run_id"]:
                problem = "mixed_clock_runs" if release is not None else "missing_common_release"
            elif binding is None or not _same_json(observation.get("binding"), binding):
                problem = "observation_binding_mismatch"
            else:
                valid[phase] = observation
        if problem:
            issues.append({"code": problem, "phase": phase})

    if release is not None:
        times = [release["monotonic_ns"], *(event["monotonic_ns"] for event in valid.values())]
        if times != sorted(times):
            issues.append({"code": "phase_order"})
            return {}
    return valid


def _reply_problem(row: dict, phase: dict, lane: str) -> str | None:
    reply = phase.get("reply")
    if phase.get("canonical_durable") is not True or not isinstance(reply, dict):
        return "missing_canonical_durable_evidence"
    if (
        not _position(phase.get("reply_position"))
        or not _is_answer_like(reply)
        or not _revision_matches(field(reply, "task_revision"), row["binding"]["revision"])
        or not reply_matches_request(
            row["request"], reply, lane, require_explicit_correlation=True,
            request_position=row["request_position"], reply_position=phase["reply_position"],
        )
    ):
        return "reply_binding_mismatch"
    payload = reply.get("payload")
    if not isinstance(payload, dict) or "result" not in payload or "expected_result" not in row:
        return "missing_answer_evidence"
    if not _same_json(row["expected_result"], payload["result"]):
        return "wrong_answer"
    return None


def _evaluate_lane(row: dict, release: dict | None) -> dict:
    lane = row["lane"]
    issues = []
    binding_problem = _request_problem(row, lane)
    if binding_problem:
        issues.append({"code": binding_problem})
    binding = row["binding"] if not binding_problem else None
    phases = _phase_records(row, release, binding, issues)

    first = phases.get("first_task_operation")
    read = phases.get("verified_read", {})
    if first is not None and read.get("request_verified") is not True:
        issues.append({"code": "missing_verified_read_evidence", "phase": "verified_read"})
        first = None
    elif first is not None and read.get("controls") != "clear":
        issues.append({"code": "controls_not_clear", "phase": "verified_read"})
        first = None

    durable = phases.get("durable_write")
    if durable is not None:
        problem = _reply_problem(row, durable, lane)
        if problem:
            issues.append({"code": problem, "phase": "durable_write"})
            durable = None
    ready = phases.get("result_ready")
    delays = dict.fromkeys(MEASURES)
    if first is not None:
        delays["wake_to_work"] = first["monotonic_ns"] - release["monotonic_ns"]
    if durable is not None:
        delays["end_to_end"] = durable["monotonic_ns"] - release["monotonic_ns"]
        if ready is not None:
            delays["reply_publication"] = durable["monotonic_ns"] - ready["monotonic_ns"]
    for measure, limit in LIMIT_NS.items():
        if delays[measure] is not None and delays[measure] > limit:
            issues.append({"code": "deadline_missed", "measure": measure})
    return {
        "lane": lane, "binding": binding,
        "observed_phases": {
            name: {key: phase[key] for key in ("clock_run_id", "monotonic_ns", "ts_utc", "evidence_ref")}
            for name, phase in phases.items()
        },
        "delays_ms": {key: None if value is None else value / 1_000_000 for key, value in delays.items()},
        "issues": issues,
    }


def _roster(whole: dict, rows: list[dict], issues: list[dict]) -> None:
    expected = whole.get("expected_roster")
    if not isinstance(expected, list) or not all(_text(lane) for lane in expected) or len(set(expected)) != 6 or len(expected) != 6:
        issues.append({"code": "invalid_expected_roster"})
        expected = []
    seen = Counter(row["lane"] for row in rows)
    if any(count != 1 for count in seen.values()):
        issues.append({"code": "duplicate_lane"})
    missing, unexpected = set(expected) - seen.keys(), seen.keys() - set(expected)
    if missing:
        issues.append({"code": "partial_roster", "missing_lanes": sorted(missing)})
    if expected and unexpected:
        issues.append({"code": "wrong_roster", "unexpected_lanes": sorted(unexpected)})
    unavailable = whole.get("unavailable_lanes")
    if not isinstance(unavailable, list) or not all(_text(lane) and lane in expected for lane in unavailable):
        issues.append({"code": "invalid_unavailable_roster"})
    elif unavailable:
        issues.append({"code": "unavailable_lanes", "lanes": unavailable})
    for key in ("request_id", "delivery_id"):
        candidates = [
            row["binding"][key] for row in rows
            if isinstance(row.get("binding"), dict) and _text(row["binding"].get(key))
        ]
        if len(set(candidates)) != len(candidates):
            issues.append({"code": f"duplicate_{key}"})


def evaluate(capture: dict) -> dict:
    """Evaluate JSON evidence only; an observation label is not authentication."""
    issues = []
    if capture.get("schema") != INPUT_SCHEMA:
        issues.append({"code": "unsupported_schema"})
    kind, mode = capture.get("observation_kind"), capture.get("reader_mode")
    if kind not in ("fixture", "live"):
        issues.append({"code": "invalid_observation_kind"})
        kind = None
    if mode not in ("cold", "warm"):
        issues.append({"code": "invalid_reader_mode"})
        mode = None
    release = capture.get("release")
    if not _clock(release):
        issues.append({"code": "invalid_common_release"})
        release = None
    candidates = capture.get("lanes")
    rows = []
    if not isinstance(candidates, list):
        issues.append({"code": "invalid_lane_records"})
    else:
        for row in candidates:
            if isinstance(row, dict) and _text(row.get("lane")):
                rows.append(row)
            else:
                issues.append({"code": "invalid_lane_record"})
    _roster(capture, rows, issues)
    lanes = [_evaluate_lane(row, release) for row in rows]
    slowest = {}
    for measure in MEASURES:
        observed = [row for row in lanes if row["delays_ms"][measure] is not None]
        worst = max(observed, key=lambda row: row["delays_ms"][measure], default=None)
        slowest[measure] = None if worst is None else {"lane": worst["lane"], "ms": worst["delays_ms"][measure]}
    codes = {issue["code"] for row in lanes for issue in row["issues"]}
    verdict = "unmeasured" if issues or codes - FAILURE_CODES else ("fail" if codes else "pass")
    return {
        "schema": REPORT_SCHEMA, "observation_kind": kind, "reader_mode": mode, "release": release,
        "expected_roster": capture.get("expected_roster"), "verdict": verdict,
        "live_acceptance": verdict if kind == "live" else "unmeasured",
        "limits_ms": {measure: ns // 1_000_000 for measure, ns in LIMIT_NS.items()},
        "slowest_observed": slowest, "lanes": lanes, "issues": issues,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("capture", type=Path)
    args = parser.parse_args(argv)
    try:
        capture = parse_bridge_json_object(args.capture.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        report = evaluate({})
        report["issues"].append({"code": "capture_unreadable", "detail": str(exc)})
    else:
        report = evaluate(capture)
    print(json.dumps(report, allow_nan=False))
    return {"pass": 0, "fail": 1, "unmeasured": 2}[report["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())