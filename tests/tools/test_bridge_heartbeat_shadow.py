# SPDX-License-Identifier: BUSL-1.1
"""Tests for standalone opt-in non-decision heartbeat/status shadow reporter."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import bridge_heartbeat_shadow as shadow  # noqa: E402

GEN_A = "9961be3dc783c82223402124d7a8376d191e2d87"
GEN_B = "409d18e2ddccc725b30496d1a51176d735dfe42b"
GEMINI_UUID = "f0be0916-682b-4778-b58a-444d20d82f57"
FABLE_UUID = "f8b1e5c0-3d2a-4e6b-9c1f-7a0d5e2b4c80"
RCO1_UUID = "2b2f6ff9-06c2-4ec8-b526-f10071ce7103"
NOW_STR = "2026-12-20T15:40:00.0000000Z"


def _liveness_event(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "ts_utc": "2026-12-20T15:39:30.1234567Z",
        "agent": "gemini-build-1",
        "type": "heartbeat",
        "task_id": "gemini-build-1-heartbeat-2026-12-20",
        "status": "active",
        "severity": "",
        "to": "",
        "message": "gemini-build-1 active heartbeat",
        "paths": [],
        "write_scope": [],
        "run_id": "wd-worker-gemini-build-1-20261219T190947Z",
        "role": "worker",
        "agent_uuid": GEMINI_UUID,
        "session_id": "wd-worker-gemini-build-1-20261219T190947Z",
        "capabilities": ["implementation", "tests", "bridge_event"],
        "pid": 4242,
        "cwd": "C:\\Python\\waggledance-agent-worktrees\\gemini-build-1",
        "payload": {},
    }
    base.update(overrides)
    return base


# --- 1. Static purity, opt-in & live-namespace isolation ----------------------


def test_module_is_pure_stdlib_and_reads_no_environment_variables() -> None:
    source = Path(shadow.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Attribute):
            assert node.attr not in {"environ", "getenv"}, "must not read os.environ"
    assert "waggledance" not in imported
    assert "tools" not in imported


def test_mirror_and_audit_require_explicit_opt_in_and_touch_nothing_by_default(
    tmp_path: Path,
) -> None:
    shadow_dir = tmp_path / "isolated-shadow"
    with pytest.raises(shadow.ShadowNotOptedInError) as exc_info:
        shadow.mirror_liveness_event(
            _liveness_event(),
            shadow_dir=shadow_dir,
            expected_generation=GEN_A,
            writer_generation=GEN_A,
            now_utc=NOW_STR,
        )
    assert exc_info.value.reason == "opt_in_required"
    assert not shadow_dir.exists()

    source_jsonl = tmp_path / "sample.jsonl"
    source_jsonl.write_text(json.dumps(_liveness_event()) + "\n", encoding="utf-8")
    with pytest.raises(shadow.ShadowNotOptedInError):
        shadow.audit_jsonl_to_shadow(
            source_jsonl=source_jsonl,
            shadow_dir=shadow_dir,
            expected_generation=GEN_A,
            now_utc=NOW_STR,
        )
    assert not shadow_dir.exists()


@pytest.mark.parametrize("reserved", sorted(shadow.FORBIDDEN_SHADOW_LEAF_NAMES))
def test_refuse_reserved_ancestor(tmp_path: Path, reserved: str) -> None:
    target = tmp_path / "custom" / reserved.upper() / "data" / "shadow"
    with pytest.raises(shadow.ShadowNamespaceError, match="shadow_dir_reserved_bridge"):
        shadow.validate_shadow_dir(target)
    assert not target.exists()


def test_integration_contract_requires_external_shadow_root() -> None:
    contract = shadow.writer_integration_contract()
    assert contract["target_runtime_subdir_when_approved"] == "lanes/<lane>.json"
    assert contract["target_root"] == "explicit_external_shadow_dir"


@pytest.mark.parametrize(
    ("bad_rel", "expected_reason"),
    [
        (".agent-bridge/state/liveness-shadow", "shadow_dir_inside_live_namespace"),
        ("wd-reboot-bundles/9961be3d/shadow", "shadow_dir_inside_live_namespace"),
        ("custom/shared", "shadow_dir_reserved_bridge_leaf"),
        ("custom/spool", "shadow_dir_reserved_bridge_leaf"),
        ("custom/work_queue", "shadow_dir_reserved_bridge_leaf"),
        ("custom/claims", "shadow_dir_reserved_bridge_leaf"),
        ("custom/heartbeats", "shadow_dir_reserved_bridge_leaf"),
        ("custom/accepted-v1", "shadow_dir_reserved_bridge_leaf"),
    ],
)
def test_validate_shadow_dir_refuses_live_and_reserved_bridge_namespaces(
    tmp_path: Path, bad_rel: str, expected_reason: str
) -> None:
    target = tmp_path / bad_rel
    with pytest.raises(shadow.ShadowNamespaceError) as exc_info:
        shadow.validate_shadow_dir(target)
    assert exc_info.value.reason == expected_reason


def test_validate_shadow_dir_refuses_relative_unc_and_canonical_artifact_dirs(
    tmp_path: Path,
) -> None:
    with pytest.raises(shadow.ShadowNamespaceError) as rel_exc:
        shadow.validate_shadow_dir("relative/shadow-dir")
    assert rel_exc.value.reason == "shadow_dir_not_local_absolute"

    if os.name == "nt":
        with pytest.raises(shadow.ShadowNamespaceError) as unc_exc:
            shadow.validate_shadow_dir(r"\\server\share\shadow-dir")
        assert unc_exc.value.reason == "shadow_dir_not_local_absolute"

    polluted = tmp_path / "polluted-dir"
    polluted.mkdir()
    (polluted / "events.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(shadow.ShadowNamespaceError) as art_exc:
        shadow.validate_shadow_dir(polluted)
    assert art_exc.value.reason == "shadow_dir_contains_canonical_artifacts"


def test_validate_shadow_dir_refuses_junction_or_symlink(tmp_path: Path) -> None:
    real_target = tmp_path / "real-target"
    real_target.mkdir()
    link_path = tmp_path / "link-shadow"
    created = False
    try:
        os.symlink(real_target, link_path, target_is_directory=True)
        created = True
    except OSError:
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(real_target)],
                capture_output=True,
                text=True,
                check=False,
            )
            created = proc.returncode == 0
    if not created:
        pytest.skip("Filesystem does not permit symlink or junction creation")

    with pytest.raises(shadow.ShadowNamespaceError) as exc_info:
        shadow.validate_shadow_dir(link_path)
    assert exc_info.value.reason == "shadow_dir_reparse_or_symlink"


# --- 2. Admitted strictly typed liveness & per-lane monotonic mirroring -------


@pytest.mark.parametrize(
    ("ev_type", "ev_status", "expected_canonical"),
    [
        ("heartbeat", "active", "active"),
        ("heartbeat", "idle", "idle"),
        ("heartbeat", "ok", "active"),
        ("liveness", "active", "active"),
        ("liveness", "sleeping", "sleeping"),
        ("liveness", "idle", "idle"),
        ("consumer_tick", "active", "polling"),
        ("consumer_tick", "polling", "polling"),
        ("consumer_tick", "tick", "polling"),
        ("status", "active", "active"),
        ("status", "idle", "idle"),
        ("status", "sleeping", "sleeping"),
        ("status", "polling", "polling"),
        ("status", "monitoring", "polling"),
        ("status", "ready_for_work", "idle"),
    ],
)
def test_admits_closed_non_decision_liveness_pairs_and_reports_per_lane(
    tmp_path: Path, ev_type: str, ev_status: str, expected_canonical: str
) -> None:
    shadow_dir = tmp_path / "shadow-store"
    event = _liveness_event(
        type=ev_type,
        status=ev_status,
        task_id="",
        message="",
        payload={
            "schema": shadow.PAYLOAD_SCHEMA,
            "generation": GEN_A,
            "ttl_seconds": 120,
            "sequence": 7,
            "poll_interval_seconds": 30,
            "watcher_state": "listening",
        },
    )
    outcome = shadow.mirror_liveness_event(
        event,
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_lane="gemini-build-1",
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        expected_lane_uuids={"gemini-build-1": GEMINI_UUID},
        now_utc=NOW_STR,
    )
    assert outcome.mirrored is True
    assert outcome.status == "mirrored"
    assert outcome.lane_path == shadow_dir / "lanes" / "gemini-build-1.json"

    report = shadow.build_shadow_liveness_report(
        shadow_dir=shadow_dir,
        expected_generation=GEN_A,
        now_utc=NOW_STR,
        expected_lane_uuids={"gemini-build-1": GEMINI_UUID},
    )
    assert report["authority"] == "none"
    assert report["decision_authority"] is False
    assert report["shadow_only"] is True
    assert report["counts"]["fresh_usable_lanes"] == 1
    assert report["counts"]["absent_lanes"] == len(shadow.DEFAULT_ALLOWED_LANES) - 1

    gem = next(row for row in report["lanes"] if row["lane"] == "gemini-build-1")
    assert gem["usable"] is True
    assert gem["fresh"] is True
    assert gem["effective_state"] == expected_canonical
    assert gem["gate_reason"] == "ok"
    assert gem["sequence"] == 7
    assert gem["effective_ttl_seconds"] == 120


def test_duplicate_is_idempotent_and_monotonic_timestamps_prevent_regression(
    tmp_path: Path,
) -> None:
    shadow_dir = tmp_path / "shadow-monotonic"
    newer = _liveness_event(
        ts_utc="2026-12-20T15:39:50.0000005Z",
        type="liveness",
        status="sleeping",
        message="gemini-build-1 sleeping",
        payload={"schema": shadow.PAYLOAD_SCHEMA, "sequence": 10},
    )
    first = shadow.mirror_liveness_event(
        newer,
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert first.mirrored is True

    dup = shadow.mirror_liveness_event(
        newer,
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert dup.mirrored is False
    assert dup.status == "duplicate_noop"

    # Older by only 400 nanoseconds (7th fractional digit) must still be refused!
    older_ns = _liveness_event(
        ts_utc="2026-12-20T15:39:50.0000001Z",
        type="liveness",
        status="active",
        message="gemini-build-1 active",
        payload={"schema": shadow.PAYLOAD_SCHEMA, "sequence": 11},
    )
    reg_time = shadow.mirror_liveness_event(
        older_ns,
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert reg_time.mirrored is False
    assert reg_time.reason == "stale_regression"

    # Newer timestamp but regressed sequence in same generation is also refused.
    reg_seq = _liveness_event(
        ts_utc="2026-12-20T15:39:55.0000000Z",
        type="liveness",
        status="active",
        message="gemini-build-1 active",
        payload={"schema": shadow.PAYLOAD_SCHEMA, "sequence": 9},
    )
    out_seq = shadow.mirror_liveness_event(
        reg_seq,
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert out_seq.mirrored is False
    assert out_seq.reason == "sequence_regression"

    # Stored state remains 'sleeping' at sequence 10.
    report = shadow.build_shadow_liveness_report(
        shadow_dir=shadow_dir,
        expected_generation=GEN_A,
        now_utc=NOW_STR,
    )
    gem = next(row for row in report["lanes"] if row["lane"] == "gemini-build-1")
    assert gem["effective_state"] == "sleeping"
    assert gem["sequence"] == 10


# --- 3. Refusal matrix: decisions, requests, ACKs, held work, mixed payloads --


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        # Decisions & gate signals
        ({"type": "decision", "status": "rco_pass"}, "decision_event_refused"),
        ({"type": "finding", "status": "open"}, "decision_event_refused"),
        ({"type": "blocked", "status": "active"}, "decision_event_refused"),
        ({"type": "test", "status": "pass"}, "decision_event_refused"),
        ({"type": "done", "status": "active"}, "decision_event_refused"),
        ({"type": "handoff", "status": "active"}, "decision_event_refused"),
        ({"type": "triage_disposition", "status": "active"}, "decision_event_refused"),
        ({"type": "status", "status": "rco_pass"}, "decision_event_refused"),
        ({"type": "status", "status": "changes_requested"}, "decision_event_refused"),
        ({"type": "status", "status": "build_consensus_pass"}, "decision_event_refused"),
        ({"type": "status", "status": "operator_sign"}, "decision_event_refused"),
        ({"type": "status", "status": "merged"}, "decision_event_refused"),
        ({"type": "status", "status": "pushed"}, "decision_event_refused"),
        ({"payload": {"head_sha": "a" * 40}}, "decision_event_refused"),
        ({"payload": {"decision_status": "rco_pass"}}, "decision_event_refused"),
        ({"payload": {"pr_number": 2325}}, "decision_event_refused"),
        ({"payload": {"result": {"verdict": "ok"}}}, "decision_event_refused"),
        # ACKs & reply-bound events
        ({"type": "status", "status": "received"}, "ack_or_reply_refused"),
        ({"type": "status", "status": "seen"}, "ack_or_reply_refused"),
        ({"type": "status", "status": "acknowledged"}, "ack_or_reply_refused"),
        ({"type": "message", "status": "received"}, "ack_or_reply_refused"),
        ({"type": "message", "status": "answered"}, "ack_or_reply_refused"),
        ({"in_reply_to_request_id": "req-123"}, "ack_or_reply_refused"),
        ({"in_reply_to_request_digest": "b" * 64}, "ack_or_reply_refused"),
        ({"payload": {"in_reply_to_request_id": "req-123"}}, "ack_or_reply_refused"),
        # Requests & addressed traffic
        ({"type": "wake_request", "to": "fable-5", "status": "open"}, "request_event_refused"),
        ({"to": "codex-lead-1"}, "request_event_refused"),
        ({"to": "github/main"}, "request_event_refused"),
        ({"request_id": "zw-req-1"}, "request_event_refused"),
        ({"expected_responders": {"fable-5": {}}}, "request_event_refused"),
        ({"type": "status", "status": "open"}, "request_event_refused"),
        ({"type": "status", "status": "review_requested"}, "request_event_refused"),
        ({"payload": {"requires_reply": True}}, "request_event_refused"),
        ({"payload": {"schema": "wd.role-request.v1"}}, "request_event_refused"),
        # Held work, claims, paths, write_scope, task bindings
        ({"type": "claim", "status": "active"}, "held_work_refused"),
        ({"type": "release", "status": "active"}, "held_work_refused"),
        ({"type": "intent", "status": "active"}, "held_work_refused"),
        ({"type": "status", "status": "hold"}, "held_work_refused"),
        ({"type": "status", "status": "in_progress"}, "held_work_refused"),
        ({"type": "status", "status": "working"}, "held_work_refused"),
        ({"write_scope": ["tools/foo.py"]}, "held_work_refused"),
        ({"paths": ["tools/foo.py"]}, "held_work_refused"),
        ({"severity": "high"}, "held_work_refused"),
        ({"task_id": "zero-wait-603d6bd3"}, "held_work_refused"),
        ({"task_id": "fable-5-heartbeat-2026-12-20"}, "held_work_refused"),
        ({"payload": {"held_work": True}}, "held_work_refused"),
        ({"payload": {"active_claim_count": 1}}, "held_work_refused"),
        # Unsupported types/statuses & unknown/mixed payloads/messages
        ({"type": "message", "status": "active", "task_id": ""}, "unsupported_liveness_type_or_status"),
        ({"type": "custom_ping", "status": "active", "task_id": ""}, "unsupported_liveness_type_or_status"),
        ({"type": "heartbeat", "status": "custom_state"}, "unsupported_liveness_type_or_status"),
        ({"payload": ["not-an-object"]}, "unknown_or_mixed_payload"),
        ({"payload": {"unknown_extra": 1}}, "unknown_or_mixed_payload"),
        ({"payload": {"Ttl_Seconds": 60}}, "unknown_or_mixed_payload"),
        ({"payload": {"ttl_seconds": True}}, "unknown_or_mixed_payload"),
        ({"payload": {"ttl_seconds": 0}}, "unknown_or_mixed_payload"),
        ({"payload": {"ttl_seconds": 901}}, "unknown_or_mixed_payload"),
        ({"payload": {"schema": "wd.other.v1"}}, "unknown_or_mixed_payload"),
        ({"message": "Turn done; PR #2325 pushed"}, "unknown_or_mixed_payload"),
        ({"message": "RCO_PASS verified"}, "unknown_or_mixed_payload"),
        ({"message": "still on HOLD for study"}, "unknown_or_mixed_payload"),
        ({"message": "ACK request_id=abc"}, "unknown_or_mixed_payload"),
        ({"extra_top_key": "nope"}, "unknown_or_mixed_envelope_key"),
        ({"Agent": "gemini-build-1"}, "envelope_duplicate_key"),
        ({"message": "leak " + "PRIVATE" + "_MARKER"}, "private_marker_refused"),
        ({"message": "leak " + "_DO" + "_NOT" + "_LEAK"}, "private_marker_refused"),
    ],
)
def test_refuses_decisions_requests_acks_held_work_and_mixed_payloads(
    tmp_path: Path, overrides: dict[str, object], expected_reason: str
) -> None:
    shadow_dir = tmp_path / "shadow-refusals"
    candidate = _liveness_event(**overrides)
    outcome = shadow.mirror_liveness_event(
        candidate,
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert outcome.mirrored is False
    assert outcome.status == "refused"
    assert outcome.reason == expected_reason
    assert not (shadow_dir / "lanes" / "gemini-build-1.json").exists()


def test_caller_holds_work_flag_refuses_mirroring(tmp_path: Path) -> None:
    shadow_dir = tmp_path / "shadow-held"
    outcome = shadow.mirror_liveness_event(
        _liveness_event(),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
        caller_holds_work=True,
    )
    assert outcome.mirrored is False
    assert outcome.reason == "held_work_refused"


def test_raw_json_parser_refuses_duplicate_keys_and_nan() -> None:
    dup_line = (
        '{"ts_utc":"2026-12-20T15:39:30Z","agent":"gemini-build-1",'
        '"type":"heartbeat","status":"active","status":"rco_pass"}'
    )
    dup_res = shadow.parse_event_json_line(dup_line)
    assert isinstance(dup_res, shadow.CandidateClassification)
    assert dup_res.admitted is False
    assert dup_res.reason == "envelope_duplicate_key"

    nan_line = (
        '{"ts_utc":"2026-12-20T15:39:30Z","agent":"gemini-build-1",'
        '"type":"heartbeat","status":"active","payload":{"sequence":NaN}}'
    )
    nan_res = shadow.parse_event_json_line(nan_line)
    assert isinstance(nan_res, shadow.CandidateClassification)
    assert nan_res.admitted is False
    assert nan_res.reason == "envelope_non_finite_constant"


# --- 4. Lane, identity, generation & freshness gates --------------------------


def test_gates_on_lane_enrollment_writer_lane_uuid_generation_and_freshness(
    tmp_path: Path,
) -> None:
    shadow_dir = tmp_path / "shadow-gates"

    # Legacy alias 'claude' / 'operator' is not an enrolled fleet lane.
    legacy = shadow.mirror_liveness_event(
        _liveness_event(agent="operator", task_id=""),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert not legacy.mirrored and legacy.reason == "lane_not_enrolled"

    # Cross-lane spoofing refused when expected_lane is bound.
    spoof = shadow.mirror_liveness_event(
        _liveness_event(agent="fable-5", task_id="", agent_uuid=FABLE_UUID),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_lane="gemini-build-1",
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert not spoof.mirrored and spoof.reason == "lane_mismatch"

    # Wrong UUID for enrolled lane refused.
    bad_uuid = shadow.mirror_liveness_event(
        _liveness_event(agent_uuid=FABLE_UUID),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        expected_lane_uuids={"gemini-build-1": GEMINI_UUID},
        now_utc=NOW_STR,
    )
    assert not bad_uuid.mirrored and bad_uuid.reason == "lane_identity_mismatch"

    # Generation conflict / mismatch refused.
    gen_conflict = shadow.mirror_liveness_event(
        _liveness_event(payload={"generation": GEN_B}),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert not gen_conflict.mirrored and gen_conflict.reason == "generation_conflict"

    # Future timestamp (>60s ahead of now_utc) refused.
    future_ev = shadow.mirror_liveness_event(
        _liveness_event(ts_utc="2026-12-20T15:42:05Z"),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert not future_ev.mirrored and future_ev.reason == "future_timestamp"

    # Stale timestamp on arrival refused when require_fresh_on_mirror=True.
    stale_ev = shadow.mirror_liveness_event(
        _liveness_event(ts_utc="2026-12-20T15:30:00Z"),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )
    assert not stale_ev.mirrored and stale_ev.reason == "stale_heartbeat"


def test_report_gates_out_prior_generation_stale_and_tampered_sidecars(
    tmp_path: Path,
) -> None:
    shadow_dir = tmp_path / "shadow-report-gates"

    # 1. gemini-build-1 mirrored in GEN_A (will become generation_mismatch under GEN_B).
    assert shadow.mirror_liveness_event(
        _liveness_event(ts_utc="2026-12-20T15:39:50Z"),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    ).mirrored

    # 2. fable-5 mirrored in GEN_B, fresh.
    assert shadow.mirror_liveness_event(
        _liveness_event(
            agent="fable-5",
            task_id="fable-5-liveness-2026-12-20",
            type="liveness",
            status="active",
            message="fable-5 active",
            agent_uuid=FABLE_UUID,
            ts_utc="2026-12-20T15:39:55Z",
        ),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_B,
        writer_generation=GEN_B,
        now_utc=NOW_STR,
    ).mirrored

    # 3. claude-rco-1 mirrored in GEN_B at 15:39:00 with ttl=30 -> stale at 15:40:00!
    assert shadow.mirror_liveness_event(
        _liveness_event(
            agent="claude-rco-1",
            task_id="",
            message="",
            agent_uuid=RCO1_UUID,
            ts_utc="2026-12-20T15:39:00Z",
            payload={"ttl_seconds": 30},
        ),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_B,
        writer_generation=GEN_B,
        now_utc="2026-12-20T15:39:10Z",
    ).mirrored

    # 4. Tamper codex-tools-1 sidecar to claim authority='gate' & add rogue file.
    lanes_dir = shadow_dir / "lanes"
    bad_record = json.loads((lanes_dir / "fable-5.json").read_text(encoding="utf-8"))
    bad_record["lane"] = "codex-tools-1"
    bad_record["authority"] = "gate"
    (lanes_dir / "codex-tools-1.json").write_text(
        json.dumps(bad_record), encoding="utf-8"
    )
    (lanes_dir / "operator.json").write_text("{}", encoding="utf-8")
    (lanes_dir / "unexpected.txt").write_text("noise", encoding="utf-8")

    report = shadow.build_shadow_liveness_report(
        shadow_dir=shadow_dir,
        expected_generation=GEN_B,
        now_utc=NOW_STR,
    )
    by_lane = {row["lane"]: row for row in report["lanes"]}

    assert by_lane["fable-5"]["usable"] is True
    assert by_lane["fable-5"]["effective_state"] == "active"

    assert by_lane["gemini-build-1"]["usable"] is False
    assert by_lane["gemini-build-1"]["effective_state"] == "unknown"
    assert by_lane["gemini-build-1"]["gate_reason"] == "generation_mismatch"

    assert by_lane["claude-rco-1"]["usable"] is False
    assert by_lane["claude-rco-1"]["effective_state"] == "stale"
    assert by_lane["claude-rco-1"]["gate_reason"] == "stale_heartbeat"

    assert by_lane["codex-tools-1"]["usable"] is False
    assert by_lane["codex-tools-1"]["effective_state"] == "unknown"
    assert by_lane["codex-tools-1"]["gate_reason"] == "authority_claimed"

    reasons = {(r["entry"], r["reason"]) for r in report["refused_sidecars"]}
    assert ("gemini-build-1.json", "generation_mismatch") in reasons
    assert ("codex-tools-1.json", "authority_claimed") in reasons
    assert ("operator.json", "lane_not_enrolled") in reasons
    assert ("unexpected.txt", "unexpected_file") in reasons


# --- 5. Read-only JSONL stream audit & CLI end-to-end verification ------------


def test_audit_jsonl_leaves_source_byte_identical_and_quantifies_savings(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "source-logs"
    source_dir.mkdir()
    source_jsonl = source_dir / "sample-events.jsonl"
    shadow_dir = tmp_path / "shadow-audit"

    rows = [
        _liveness_event(ts_utc="2026-12-20T15:39:10Z"),
        _liveness_event(
            agent="fable-5",
            task_id="fable-5-liveness-2026-12-20",
            type="liveness",
            status="sleeping",
            message="fable-5 sleeping",
            agent_uuid=FABLE_UUID,
            ts_utc="2026-12-20T15:39:20Z",
        ),
        _liveness_event(ts_utc="2026-12-20T15:39:45Z"),
        # Decision row -> refused
        _liveness_event(
            agent="claude-rco-1",
            type="decision",
            status="rco_pass",
            task_id="pr-2325",
            message="RCO_PASS at head",
            payload={"head_sha": "a" * 40},
        ),
        # Request row -> refused
        _liveness_event(
            agent="codex-lead-1",
            type="message",
            status="open",
            to="gemini-build-1",
            task_id="zero-wait-603d6bd3",
            request_id="req-001",
            message="Please review candidate",
        ),
        # ACK row -> refused
        _liveness_event(
            type="message",
            status="received",
            to="codex-lead-1",
            task_id="zero-wait-603d6bd3",
            in_reply_to_request_id="req-001",
            message="received",
        ),
        # Held-work claim row -> refused
        _liveness_event(
            type="claim",
            status="active",
            task_id="zw-status-603d6bd3-gemini-r1",
            write_scope=["tools/bridge_heartbeat_shadow.py"],
            message="claimed write scope",
        ),
        # Mixed payload row -> refused
        _liveness_event(payload={"unexpected": "mixed"}),
    ]
    raw_bytes = (
        "\n".join(json.dumps(r, sort_keys=True, separators=(",", ":")) for r in rows)
        + "\n"
    ).encode("utf-8")
    source_jsonl.write_bytes(raw_bytes)
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()

    # Refuses placing shadow_dir inside source_jsonl.parent!
    with pytest.raises(shadow.ShadowNamespaceError):
        shadow.audit_jsonl_to_shadow(
            source_jsonl=source_jsonl,
            shadow_dir=source_dir / "nested-shadow",
            expected_generation=GEN_A,
            opt_in=True,
            now_utc=NOW_STR,
        )

    audit = shadow.audit_jsonl_to_shadow(
        source_jsonl=source_jsonl,
        shadow_dir=shadow_dir,
        expected_generation=GEN_A,
        opt_in=True,
        now_utc=NOW_STR,
    )
    assert source_jsonl.read_bytes() == raw_bytes
    assert audit["canonical_unchanged"] is True
    assert audit["source_sha256"] == expected_sha
    assert audit["stats"]["total_lines"] == 8
    assert audit["stats"]["admitted_count"] == 3
    assert audit["stats"]["refused_count"] == 5
    assert audit["stats"]["refused_by_reason"] == {
        "ack_or_reply_refused": 1,
        "decision_event_refused": 1,
        "held_work_refused": 1,
        "request_event_refused": 1,
        "unknown_or_mixed_payload": 1,
    }
    assert audit["stats"]["projected_global_lock_acquisitions_saved"] == 3
    assert audit["report"]["counts"]["fresh_usable_lanes"] == 2


def test_cli_subcommands_end_to_end(tmp_path: Path) -> None:
    script = ROOT / "tools" / "bridge_heartbeat_shadow.py"
    shadow_dir = tmp_path / "cli-shadow"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AGENT_BRIDGE_", "WD_"))
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    # 1. integration-plan
    plan_proc = subprocess.run(
        [sys.executable, str(script), "integration-plan"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert plan_proc.returncode == 0, plan_proc.stderr
    plan = json.loads(plan_proc.stdout)
    assert plan["schema"] == shadow.INTEGRATION_PLAN_SCHEMA
    assert plan["current_activation_state"] == "dormant_standalone_opt_in_only"

    # 2. mirror without --opt-in-shadow fails closed with exit 3
    no_opt = subprocess.run(
        [
            sys.executable,
            str(script),
            "mirror",
            "--shadow-dir",
            str(shadow_dir),
            "--generation",
            GEN_A,
            "--event-json",
            json.dumps(_liveness_event()),
            "--now-utc",
            NOW_STR,
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert no_opt.returncode == 3
    assert "opt_in_required" in no_opt.stderr

    # 3. mirror with --opt-in-shadow succeeds (exit 0)
    ok_mir = subprocess.run(
        [
            sys.executable,
            str(script),
            "mirror",
            "--opt-in-shadow",
            "--shadow-dir",
            str(shadow_dir),
            "--generation",
            GEN_A,
            "--expected-lane",
            "gemini-build-1",
            "--event-json",
            json.dumps(_liveness_event()),
            "--now-utc",
            NOW_STR,
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert ok_mir.returncode == 0, ok_mir.stderr
    assert json.loads(ok_mir.stdout)["status"] == "mirrored"

    # 4. mirror of a decision event exits 2 (refused)
    ref_mir = subprocess.run(
        [
            sys.executable,
            str(script),
            "mirror",
            "--opt-in-shadow",
            "--shadow-dir",
            str(shadow_dir),
            "--generation",
            GEN_A,
            "--event-json",
            json.dumps(_liveness_event(type="decision", status="rco_pass")),
            "--now-utc",
            NOW_STR,
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert ref_mir.returncode == 2
    assert json.loads(ref_mir.stdout)["reason"] == "decision_event_refused"

    # 5. report reads back fresh gemini-build-1 state
    rep_proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "report",
            "--shadow-dir",
            str(shadow_dir),
            "--generation",
            GEN_A,
            "--now-utc",
            NOW_STR,
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert rep_proc.returncode == 0, rep_proc.stderr
    rep = json.loads(rep_proc.stdout)
    assert rep["counts"]["fresh_usable_lanes"] == 1


def test_audit_jsonl_refuses_populated_shadow_dir_and_is_repeatable_on_fresh_dirs(
    tmp_path: Path,
) -> None:
    """Rerunning audit_jsonl_to_shadow into a populated dir fails closed; fresh dirs match identically."""
    source_jsonl = tmp_path / "input" / "copy.jsonl"
    source_jsonl.parent.mkdir()
    rows = [
        _liveness_event(ts_utc=f"2026-12-20T15:39:{40 + i}.0000000Z")
        for i in range(3)
    ]
    source_jsonl.write_bytes(b"".join(json.dumps(row).encode("utf-8") + b"\n" for row in rows))

    first_dir = tmp_path / "shadow-one"
    first = shadow.audit_jsonl_to_shadow(
        source_jsonl=source_jsonl,
        shadow_dir=first_dir,
        expected_generation=GEN_A,
        opt_in=True,
        now_utc=NOW_STR,
    )
    assert first["stats"]["admitted_count"] == 3
    assert first["stats"]["projected_canonical_byte_savings_pct"] == 100.0
    assert first["stats"]["projected_global_lock_acquisitions_saved"] == 3

    # Re-running into the already-populated output dir must fail closed (no 100% -> 33.333% drift).
    with pytest.raises(shadow.ShadowNamespaceError) as exc_info:
        shadow.audit_jsonl_to_shadow(
            source_jsonl=source_jsonl,
            shadow_dir=first_dir,
            expected_generation=GEN_A,
            opt_in=True,
            now_utc=NOW_STR,
        )
    assert exc_info.value.reason == "shadow_dir_not_empty"

    # Pre-existing unrelated file in an existing shadow_dir also fails closed.
    dirty_dir = tmp_path / "shadow-dirty"
    dirty_dir.mkdir()
    (dirty_dir / "leftover.txt").write_text("stale\n", encoding="utf-8")
    with pytest.raises(shadow.ShadowNamespaceError) as dirty_exc:
        shadow.audit_jsonl_to_shadow(
            source_jsonl=source_jsonl,
            shadow_dir=dirty_dir,
            expected_generation=GEN_A,
            opt_in=True,
            now_utc=NOW_STR,
        )
    assert dirty_exc.value.reason == "shadow_dir_not_empty"

    # An existing but empty shadow_dir is accepted and produces identical deterministic stats.
    second_dir = tmp_path / "shadow-two"
    second_dir.mkdir()
    second = shadow.audit_jsonl_to_shadow(
        source_jsonl=source_jsonl,
        shadow_dir=second_dir,
        expected_generation=GEN_A,
        opt_in=True,
        now_utc=NOW_STR,
    )
    assert second["stats"] == first["stats"]


def test_sequence_omitted_after_sequenced_event_refuses_downgrade_and_preserves_high_water(
    tmp_path: Path,
) -> None:
    """In the same generation, seq 10 -> omitted -> 9 refuses both and keeps baseline 10 intact."""
    shadow_dir = tmp_path / "shadow-seq"
    kw = dict(
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_A,
        writer_generation=GEN_A,
        now_utc=NOW_STR,
    )

    def _seq_event(sec_offset: int, seq: int | None) -> dict:
        payload = {} if seq is None else {"schema": shadow.PAYLOAD_SCHEMA, "sequence": seq}
        return _liveness_event(
            ts_utc=f"2026-12-20T15:39:{40 + sec_offset}.0000000Z",
            payload=payload,
        )

    first = shadow.mirror_liveness_event(_seq_event(0, 10), **kw)
    assert first.mirrored is True

    omitted = shadow.mirror_liveness_event(_seq_event(1, None), **kw)
    assert omitted.mirrored is False
    assert omitted.status == "refused"
    assert omitted.reason == "sequence_downgrade"

    lower = shadow.mirror_liveness_event(_seq_event(2, 9), **kw)
    assert lower.mirrored is False
    assert lower.status == "refused"
    assert lower.reason == "sequence_regression"

    # Baseline 10 is still preserved; higher sequence 11 advances cleanly.
    higher = shadow.mirror_liveness_event(_seq_event(3, 11), **kw)
    assert higher.mirrored is True

    # A new generation cleanly resets the sequence baseline.
    new_gen = shadow.mirror_liveness_event(
        _seq_event(4, None),
        shadow_dir=shadow_dir,
        opt_in=True,
        expected_generation=GEN_B,
        writer_generation=GEN_B,
        now_utc=NOW_STR,
    )
    assert new_gen.mirrored is True


def test_cli_audit_jsonl_refuses_populated_shadow_dir_with_exit_3(tmp_path: Path) -> None:
    script = Path(shadow.__file__).resolve()
    source_jsonl = tmp_path / "input" / "copy.jsonl"
    source_jsonl.parent.mkdir()
    source_jsonl.write_bytes((json.dumps(_liveness_event()) + "\n").encode("utf-8"))
    shadow_dir = tmp_path / "shadow-cli-audit"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AGENT_BRIDGE_", "WD_"))
    }
    cmd = [
        sys.executable,
        str(script),
        "audit-jsonl",
        "--opt-in-shadow",
        "--source-jsonl",
        str(source_jsonl),
        "--shadow-dir",
        str(shadow_dir),
        "--generation",
        GEN_A,
        "--now-utc",
        NOW_STR,
    ]
    first = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    assert first.returncode == 0, first.stderr
    second = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    assert second.returncode == 3
    assert json.loads(second.stderr)["error"] == "shadow_dir_not_empty"


def test_audit_jsonl_refuses_in_scan_aba_raw_byte_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ABA swap (A -> B -> A) where before/after hashes match still fails closed via in-scan SHA-256."""
    source_jsonl = tmp_path / "input" / "aba.jsonl"
    source_jsonl.parent.mkdir()
    bytes_a = (json.dumps(_liveness_event(message="alpha")) + "\n").encode("utf-8")
    bytes_b = (json.dumps(_liveness_event(message="bravo")) + "\n").encode("utf-8")
    assert len(bytes_a) == len(bytes_b) and bytes_a != bytes_b
    source_jsonl.write_bytes(bytes_a)

    orig_hash = shadow._hash_readonly_file
    hash_calls = 0

    def aba_hash(path: Path) -> tuple[str, int]:
        nonlocal hash_calls
        hash_calls += 1
        if hash_calls == 1:
            result = orig_hash(path)
            # Swap file contents to B right after the before-hash, before the scan opens it.
            path.write_bytes(bytes_b)
            return result
        # Restore file contents to A right before the after-hash so before == after (ABA).
        path.write_bytes(bytes_a)
        return orig_hash(path)

    monkeypatch.setattr(shadow, "_hash_readonly_file", aba_hash)
    with pytest.raises(shadow.HeartbeatShadowError) as exc_info:
        shadow.audit_jsonl_to_shadow(
            source_jsonl=source_jsonl,
            shadow_dir=tmp_path / "shadow-aba",
            expected_generation=GEN_A,
            opt_in=True,
            now_utc=NOW_STR,
        )
    assert exc_info.value.reason == "source_jsonl_mutated_during_audit"
    assert hash_calls == 2
