# SPDX-License-Identifier: BUSL-1.1
"""Tests for tools/check_bridge_changes_requested.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "check_bridge_changes_requested.py"

sys.path.insert(0, str(ROOT))

from tools.check_bridge_changes_requested import (  # noqa: E402
    check_bridge_clear_to_merge,
    _read_events,
)
import tools.check_bridge_changes_requested as bridge_check_tool  # noqa: E402
import waggledance.core.bridge_identity_registry as identity_registry_module  # noqa: E402

AGENT_UUIDS = {
    "claude-rco-1": "2b2f6ff9-06c2-4ec8-b526-f10071ce7103",
    "claude-rco-2": "76739997-0058-41a2-8514-78ff295537aa",
    "codex-lead-1": "d3c9d1d1-96a9-4eb8-a8e2-6f05f9d1a101",
    "codex-tools-1": "7a8af68d-20bc-4598-9953-23c5dd98b102",
    "fable-5": "f8b1e5c0-3d2a-4e6b-9c1f-7a0d5e2b4c80",
}


def _seed_bridge(tmp_path: Path, events: list[dict]) -> Path:
    bridge_root = tmp_path / ".agent-bridge"
    shared = bridge_root / "shared"
    shared.mkdir(parents=True)
    events_path = shared / "events.jsonl"
    with events_path.open("w", encoding="utf-8", newline="\n") as fh:
        for event in events:
            fh.write(json.dumps(event) + "\n")
    return bridge_root


def test_read_events_skips_bare_null_event_line(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    event = _event("2026-06-20T13:12:00Z", "codex-lead-1", "message", "seen")
    events_path.write_text(
        "\n".join(["null", json.dumps(event)]),
        encoding="utf-8",
    )

    assert _read_events(events_path) == [event]


def _event(ts_utc: str, agent: str, type_: str, status: str, task_id: str = "T") -> dict:
    event = {
        "ts_utc": ts_utc,
        "agent": agent,
        "type": type_,
        "task_id": task_id,
        "status": status,
        "severity": "",
        "to": "",
        "message": "",
        "paths": [],
        "write_scope": [],
        "run_id": "",
        "pid": 0,
        "cwd": "",
    }
    if agent in AGENT_UUIDS:
        event["agent_uuid"] = AGENT_UUIDS[agent]
    return event


def test_clear_when_no_peer_signal_for_task() -> None:
    events = [_event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested")]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None


@pytest.mark.parametrize("status", ["cleared", "rco_pass"])
def test_unenrolled_third_rco_positive_never_retracts_its_veto(status):
    def third(type_, status_, ts):
        return _event(ts, "claude-rco-3", type_, status_) | {
            "agent_uuid": "3c7f49d1-5ac4-4ca3-8ff5-6c97c07bcd50",
        }
    result = check_bridge_clear_to_merge(
        events=[third("finding", "info", "2026-10-21T10:00:00Z"),
                third("decision", status, "2026-10-21T10:01:00Z")],
        task_id="T", merging_agent="codex-lead-1",
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-3"


def test_missing_default_identity_registry_refuses_peer_gate(
    monkeypatch,
    tmp_path: Path,
) -> None:
    missing_registry = tmp_path / "missing_bridge_identity_registry.json"
    monkeypatch.setattr(
        identity_registry_module,
        "DEFAULT_BRIDGE_IDENTITY_REGISTRY_PATH",
        missing_registry,
    )

    result = check_bridge_clear_to_merge(
        events=[_event("2026-06-11T16:28:40Z", "codex", "decision", "rco_pass")],
        task_id="T",
        merging_agent="claude",
    )

    assert result["ok"] is False
    assert result["clear_to_merge"] is False
    assert result["decision"] == "invalid_identity_registry"
    assert "bridge identity registry not found" in result["error"]


def test_blocked_when_peer_changes_requested_is_latest() -> None:
    events = [
        _event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested"),
        _event("2026-05-21T10:05:00Z", "codex", "decision", "changes_requested"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "codex"
    assert result["latest_blocking_event"]["status"] == "changes_requested"


def test_triage_disposition_cannot_clear_changes_requested_veto() -> None:
    events = [
        _event(
            "2026-08-26T10:00:00Z",
            "claude-rco-1",
            "decision",
            "changes_requested",
        ),
        _event(
            "2026-08-26T10:01:00Z",
            "codex-lead-1",
            "triage_disposition",
            "recorded",
        ),
    ]
    events[1]["payload"] = {
        "disposition": "ack_dispatch",
        "target_event_id": "event:1",
    }

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="fable-5",
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["status"] == "changes_requested"
    assert "triage_disposition" not in bridge_check_tool.CLEAR_EVENT_TYPES
    assert "triage_disposition" not in bridge_check_tool.BLOCKING_EVENT_TYPES


def test_recognized_rco_uuid_mismatch_block_latches_fail_closed() -> None:
    # Contract fix (bridge audit 2026-07-02): identity binding stops FORGED
    # approvals; silently dropping an unverified VETO from a recognized-RCO
    # NAME inverted "veto outranks pass" under registry drift. Block-shaped
    # events from recognized RCO names now latch even when unverified.
    events = [
        _event(
            "2026-06-11T16:28:40Z",
            "claude-rco-2",
            "decision",
            "changes_requested",
        )
        | {"agent_uuid": AGENT_UUIDS["fable-5"]},
    ]

    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )

    assert result["clear_to_merge"] is False
    assert result["unverified_rco_block_events"][0]["agent"] == "claude-rco-2"
    assert (
        result["unverified_rco_block_events"][0]["identity_binding_status"]
        == "mismatch_uuid"
    )
    assert result["unverified_rco_block_events"][0][
        "unverified_veto_fail_closed"
    ] is True


def test_cross_identity_drift_cannot_bypass_rco_veto() -> None:
    # The re-analysis scenario: rco-1's veto with drifted uuid + rco-2's
    # VERIFIED pass. Before the fix the drifted veto was dropped and the
    # verified pass carried the merge past an "absolute" veto.
    events = [
        _event("2026-06-11T16:00:00Z", "claude-rco-1", "finding", "blocking")
        | {"agent_uuid": "00000000-dead-beef-0000-000000000000"},
        _event("2026-06-11T16:10:00Z", "claude-rco-2", "decision", "rco_pass"),
    ]

    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )

    assert result["clear_to_merge"] is False
    assert result["unverified_rco_block_events"][0]["agent"] == "claude-rco-1"


def test_unverified_rco_pass_still_gets_no_credit() -> None:
    # Asymmetry: an unverified APPROVAL stays ignored (forge resistance).
    events = [
        _event("2026-06-11T16:00:00Z", "claude-rco-2", "decision", "rco_pass")
        | {"agent_uuid": AGENT_UUIDS["fable-5"]},
    ]

    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )

    assert result["clear_to_merge"] is True
    assert result["latest_approval_event"] is None
    assert result["ignored_identity_mismatch_events"][0]["agent"] == "claude-rco-2"


def test_unverified_clear_cannot_lift_verified_rco_veto() -> None:
    # Asymmetry: an unverified CLEAR must never lift a real veto.
    events = [
        _event("2026-06-11T16:00:00Z", "claude-rco-2", "finding", "blocking"),
        _event("2026-06-11T16:10:00Z", "claude-rco-2", "decision", "approved")
        | {"agent_uuid": AGENT_UUIDS["fable-5"]},
    ]

    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )

    assert result["clear_to_merge"] is False


def test_later_verified_pass_clears_own_unverified_veto() -> None:
    # Recoverability: after registry drift is fixed, the SAME identity's
    # later VERIFIED signal supersedes its unverified veto (latest wins).
    events = [
        _event("2026-06-11T16:00:00Z", "claude-rco-2", "finding", "blocking")
        | {"agent_uuid": AGENT_UUIDS["fable-5"]},
        _event("2026-06-11T16:10:00Z", "claude-rco-2", "decision", "rco_pass"),
    ]

    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )

    assert result["clear_to_merge"] is True


def test_non_rco_peer_uuid_mismatch_block_stays_ignored() -> None:
    # Scoping: the fail-closed latch is only for the recognized-RCO names
    # whose veto the contract calls absolute; other peers' unverified blocks
    # remain ignored as before.
    events = [
        _event(
            "2026-06-11T16:28:40Z",
            "codex-tools-1",
            "decision",
            "changes_requested",
        )
        | {"agent_uuid": AGENT_UUIDS["fable-5"]},
    ]

    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )

    assert result["clear_to_merge"] is True
    assert result["ignored_identity_mismatch_events"][0]["agent"] == "codex-tools-1"


def test_author_rco_veto_still_blocks_when_author_agent_supplied() -> None:
    events = [
        _event(
            "2026-07-01T01:00:00Z",
            "claude-rco-2",
            "finding",
            "changes_requested",
        ),
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-lead-1",
        author_agent="claude-rco-2",
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-2"
    assert result["latest_blocking_event"]["status"] == "changes_requested"
    assert result["ignored_author_events"] == []


def test_author_rco_clear_can_clear_own_prior_veto() -> None:
    events = [
        _event(
            "2026-07-01T01:00:00Z",
            "claude-rco-2",
            "finding",
            "changes_requested",
        ),
        _event(
            "2026-07-01T01:05:00Z",
            "claude-rco-2",
            "decision",
            "changes_requested_resolved",
        ),
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-lead-1",
        author_agent="claude-rco-2",
    )

    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"] is None
    assert result["ignored_author_events"] == []


def test_author_rco_approval_is_ignored_when_author_agent_supplied() -> None:
    events = [
        _event(
            "2026-07-01T01:00:00Z",
            "claude-rco-2",
            "decision",
            "rco_pass",
        ),
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-lead-1",
        author_agent="claude-rco-2",
    )

    assert result["clear_to_merge"] is True
    assert result["latest_approval_event"] is None
    assert result["ignored_author_events"][0]["agent"] == "claude-rco-2"
    assert result["ignored_author_events"][0]["status"] == "rco_pass"


def test_non_author_rco_signal_still_blocks_when_author_agent_supplied() -> None:
    events = [
        _event(
            "2026-07-01T01:00:00Z",
            "claude-rco-1",
            "finding",
            "content_pass_but_type_finding",
        ),
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-lead-1",
        author_agent="claude-rco-2",
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-1"
    assert result["latest_blocking_event"]["type"] == "finding"


def test_recognized_rco_veto_type_latches_before_clear_text() -> None:
    for agent in ["claude-rco-1", "claude-rco-2"]:
        for event_type in ["finding", "blocked"]:
            for status in [
                "changes_requested_retracted",
                "changes_requested_resolved",
                "changes_requested_cleared",
            ]:
                result = check_bridge_clear_to_merge(
                    events=[
                        _event(
                            "2026-08-26T07:00:00Z",
                            agent,
                            event_type,
                            status,
                        )
                    ],
                    task_id="T",
                    merging_agent="codex-lead-1",
                )

                assert result["clear_to_merge"] is False
                assert result["latest_blocking_event"]["agent"] == agent
                assert result["latest_blocking_event"]["type"] == event_type
                assert result["latest_blocking_event"]["status"] == status


def test_non_rco_finding_with_clear_text_does_not_phantom_block() -> None:
    for status in [
        "changes_requested_retracted",
        "changes_requested_resolved",
        "changes_requested_cleared",
    ]:
        result = check_bridge_clear_to_merge(
            events=[_event("2026-08-26T07:00:00Z", "fable-5", "finding", status)],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is True
        assert result["latest_blocking_event"] is None


def test_verified_rco_retraction_can_clear_type_latched_finding() -> None:
    for event_type, status in [
        ("decision", "changes_requested_resolved"),
        ("rco_review", "rco_pass"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-08-26T07:00:00Z",
                    "claude-rco-1",
                    "finding",
                    "changes_requested_retracted",
                ),
                _event(
                    "2026-08-26T07:01:00Z",
                    "claude-rco-1",
                    event_type,
                    status,
                ),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is True
        assert result["latest_blocking_event"] is None


def test_other_rco_pass_cannot_clear_type_latched_finding() -> None:
    result = check_bridge_clear_to_merge(
        events=[
            _event(
                "2026-08-26T07:00:00Z",
                "claude-rco-1",
                "finding",
                "changes_requested_retracted",
            ),
            _event(
                "2026-08-26T07:01:00Z",
                "claude-rco-2",
                "rco_review",
                "rco_pass",
            ),
        ],
        task_id="T",
        merging_agent="codex-lead-1",
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-1"


def test_rco_operational_event_cannot_clear_type_latched_finding() -> None:
    for event_type, status in [
        ("test", "changes_requested_resolved"),
        ("done", "approved_ci_green"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-08-26T07:00:00Z",
                    "claude-rco-1",
                    "finding",
                    "hold",
                ),
                _event(
                    "2026-08-26T07:01:00Z",
                    "claude-rco-1",
                    event_type,
                    status,
                ),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["agent"] == "claude-rco-1"
        assert result["latest_blocking_event"]["type"] == "finding"


def test_empty_rco_extension_cannot_drop_canonical_retraction_restriction() -> None:
    for event_type, status in [
        ("test", "changes_requested_resolved"),
        ("done", "approved_ci_green"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-08-26T07:00:00Z",
                    "claude-rco-1",
                    "finding",
                    "hold",
                ),
                _event(
                    "2026-08-26T07:01:00Z",
                    "claude-rco-1",
                    event_type,
                    status,
                ),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
            recognized_rco_agents=(),
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["agent"] == "claude-rco-1"


def test_non_rco_operational_event_preserves_existing_clear_semantics() -> None:
    for event_type, status in [
        ("test", "changes_requested_resolved"),
        ("done", "approved_ci_green"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-08-26T07:00:00Z",
                    "codex-tools-1",
                    "decision",
                    "changes_requested",
                ),
                _event(
                    "2026-08-26T07:01:00Z",
                    "codex-tools-1",
                    event_type,
                    status,
                ),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is True
        assert result["latest_blocking_event"] is None


def test_rco_test_event_with_blocking_status_still_blocks() -> None:
    for status in ["changes_requested", "rco_block"]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-08-26T07:00:00Z",
                    "claude-rco-1",
                    "test",
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["status"] == status


def test_rco_decision_pass_can_clear_type_latched_finding() -> None:
    result = check_bridge_clear_to_merge(
        events=[
            _event(
                "2026-08-26T07:00:00Z",
                "claude-rco-1",
                "finding",
                "hold",
            ),
            _event(
                "2026-08-26T07:01:00Z",
                "claude-rco-1",
                "decision",
                "rco_pass",
            ),
        ],
        task_id="T",
        merging_agent="codex-lead-1",
    )

    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"]["status"] == "rco_pass"


def test_cleared_when_peer_approves_after_earlier_block() -> None:
    events = [
        _event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested"),
        _event("2026-05-21T10:05:00Z", "codex", "decision", "changes_requested"),
        _event("2026-05-21T10:30:00Z", "codex", "decision", "rco_pass"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_approval_event"]["status"] == "rco_pass"


def test_build_consensus_pass_clears_same_peer_block() -> None:
    events = [
        _event("2026-06-07T03:30:00Z", "codex-tools-1", "finding", "changes_requested"),
        _event("2026-06-07T03:54:00Z", "codex-tools-1", "decision", "build_consensus_pass"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_approval_event"]["status"] == "build_consensus_pass"


def test_clear_preflight_status_with_block_context_does_not_override_approval() -> None:
    events = [
        _event(
            "2026-06-07T17:38:40Z",
            "codex-tools-1",
            "decision",
            "build_consensus_pass",
        ),
        _event(
            "2026-06-07T17:39:47Z",
            "codex-tools-1",
            "test",
            "peer_block_preflight_clear_after_tools_build_consensus",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-lead-1",
        pr_number=965,
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"]["status"] == "build_consensus_pass"


def test_coordination_block_clear_request_does_not_override_approval() -> None:
    events = [
        _event(
            "2026-06-21T18:24:35Z",
            "codex-lead-1",
            "decision",
            "build_consensus_pass",
        ),
        _event(
            "2026-06-21T18:26:22Z",
            "codex-lead-1",
            "wake_request",
            "tools_peer_block_clear_needed_after_reattribution",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-tools-1",
        pr_number=1364,
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"]["status"] == "build_consensus_pass"


def test_classifier_artifact_no_real_veto_status_does_not_block() -> None:
    events = [
        _event(
            "2026-06-21T18:28:55Z",
            "claude-rco-1",
            "message",
            "peer_block_is_g4_classifier_artifact_no_real_veto",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-tools-1",
        pr_number=1364,
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None


def test_build_consensus_pass_typo_does_not_clear_same_peer_block() -> None:
    events = [
        _event("2026-06-07T03:30:00Z", "codex-tools-1", "finding", "changes_requested"),
        _event("2026-06-07T03:54:00Z", "codex-tools-1", "decision", "build_consensus_passhead"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["status"] == "changes_requested"
    assert result["latest_approval_event"] is None


def test_done_approved_ci_green_clears_same_peer_block() -> None:
    events = [
        _event("2026-06-06T17:53:00Z", "codex-tools-1", "finding", "changes_requested"),
        _event("2026-06-06T18:12:00Z", "codex-tools-1", "done", "approved_ci_green"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_approval_event"]["type"] == "done"
    assert result["latest_approval_event"]["status"] == "approved_ci_green"


def test_plain_done_does_not_clear_same_peer_block() -> None:
    events = [
        _event("2026-06-06T17:53:00Z", "codex-tools-1", "finding", "changes_requested"),
        _event("2026-06-06T18:12:00Z", "codex-tools-1", "done", "done"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["status"] == "changes_requested"
    assert result["latest_approval_event"] is None


def test_done_acknowledged_does_not_clear_same_peer_block() -> None:
    events = [
        _event("2026-06-06T17:53:00Z", "codex-tools-1", "finding", "changes_requested"),
        _event("2026-06-06T18:12:00Z", "codex-tools-1", "done", "acknowledged"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["status"] == "changes_requested"
    assert result["latest_approval_event"] is None


def test_different_peer_approval_does_not_clear_block() -> None:
    events = [
        _event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested"),
        _event("2026-05-21T10:05:00Z", "codex", "decision", "changes_requested"),
        _event("2026-05-21T10:30:00Z", "mynhos", "decision", "rco_pass"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "codex"


def test_prefixed_rco_pass_clears_same_peer_block() -> None:
    events = [
        _event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested"),
        _event("2026-05-21T10:05:00Z", "codex", "decision", "changes_requested"),
        _event("2026-05-21T10:30:00Z", "codex", "decision", "rco_pass_pr529"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_approval_event"]["status"] == "rco_pass_pr529"


def test_prefixed_changes_requested_status_blocks() -> None:
    events = [
        _event(
            "2026-05-21T10:05:00Z",
            "codex",
            "decision",
            "rco_changes_requested_pr530",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["status"] == "rco_changes_requested_pr530"


def test_concurrence_changes_requested_status_does_not_block() -> None:
    events = [
        _event(
            "2026-06-19T03:00:00Z",
            "codex",
            "finding",
            "changes_requested_concurrence",
            task_id="wd/security/bridge-changes-requested-freetext-classifier-20260619",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events,
        task_id="wd/security/bridge-changes-requested-freetext-classifier-20260619",
        merging_agent="codex-tools-1",
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None


def test_changes_requested_resolution_statuses_are_non_blocking() -> None:
    events = [
        _event(
            "2026-06-19T03:00:00Z",
            "codex",
            "decision",
            "changes_requested_resolved",
        ),
        _event(
            "2026-06-19T03:01:00Z",
            "codex",
            "decision",
            "rco_changes_requested_cleared",
            task_id="T",
        ),
        _event(
            "2026-06-19T03:02:00Z",
            "codex",
            "decision",
            "changes_requested_retracted",
            task_id="T",
        ),
        _event(
            "2026-06-19T03:03:00Z",
            "codex",
            "decision",
            "rco_changes_requested_withdrawn",
            task_id="T",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None


def test_no_changes_requested_supersedes_same_agent_block() -> None:
    events = [
        _event(
            "2026-06-19T08:00:00Z",
            "claude-rco-1",
            "decision",
            "changes_requested",
        ),
        _event(
            "2026-06-19T08:01:00Z",
            "claude-rco-1",
            "decision",
            "no_changes_requested",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-tools-1"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"] is None


def test_changes_requested_clear_status_supersedes_same_agent_block() -> None:
    events = [
        _event(
            "2026-06-19T08:00:00Z",
            "claude-rco-1",
            "decision",
            "changes_requested",
        ),
        _event(
            "2026-06-19T08:01:00Z",
            "claude-rco-1",
            "decision",
            "rco_changes_requested_cleared",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-tools-1"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"] is None


def test_approved_waiver_block_cleared_supersedes_same_agent_block() -> None:
    events = [
        _event(
            "2026-06-21T18:00:00Z",
            "codex-tools-1",
            "blocked",
            "merge_blocked_operator_or_driver_waiver_required",
        ),
        _event(
            "2026-06-21T18:01:00Z",
            "codex-tools-1",
            "decision",
            "approved_waiver_block_cleared",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"] is None


def test_clear_status_does_not_supersede_other_agent_block() -> None:
    events = [
        _event(
            "2026-06-19T08:00:00Z",
            "claude-rco-1",
            "decision",
            "changes_requested",
        ),
        _event(
            "2026-06-19T08:01:00Z",
            "claude-rco-2",
            "decision",
            "no_changes_requested",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-tools-1"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-1"
    assert result["latest_blocking_event"]["status"] == "changes_requested"


def test_changes_requested_clear_status_still_blocks() -> None:
    events = [
        _event(
            "2026-06-07T17:39:47Z",
            "codex-tools-1",
            "test",
            "changes_requested_clear_preflight",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["status"] == "changes_requested_clear_preflight"


def test_no_changes_requested_status_does_not_block() -> None:
    events = [
        _event(
            "2026-06-07T17:38:40Z",
            "codex-tools-1",
            "decision",
            "build_consensus_pass",
        ),
        _event(
            "2026-06-07T17:39:47Z",
            "codex-tools-1",
            "test",
            "no_changes_requested",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"]["status"] == "build_consensus_pass"


def test_no_changes_requested_approved_status_does_not_block() -> None:
    events = [
        _event(
            "2026-06-07T17:38:40Z",
            "codex-tools-1",
            "decision",
            "build_consensus_pass",
        ),
        _event(
            "2026-06-07T17:39:47Z",
            "codex-tools-1",
            "test",
            "no_changes_requested_approved",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"]["status"] == "build_consensus_pass"


def test_message_status_correction_with_changes_requested_token_does_not_block() -> None:
    events = [
        _event(
            "2026-06-21T01:57:31Z",
            "codex-lead-1",
            "message",
            "changes_requested_payload_corrected",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-tools-1"
    )

    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None


def test_non_authoritative_exact_changes_requested_status_does_not_block() -> None:
    for event_type, status in [
        ("message", "changes_requested"),
        ("handoff", "changes_requested"),
        ("status", "changes_requested"),
        ("wake_request", "changes_requested"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-21T01:57:31Z",
                    "codex-lead-1",
                    event_type,
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-tools-1",
        )

        assert result["clear_to_merge"] is True
        assert result["latest_blocking_event"] is None


def test_authoritative_exact_block_statuses_still_block() -> None:
    for event_type, status in [
        ("decision", "changes_requested"),
        ("finding", "changes_requested"),
        ("rco_review", "rco_block"),
        ("blocked", "blocked"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-21T01:57:31Z",
                    "codex-lead-1",
                    event_type,
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-tools-1",
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["status"] == status


def test_non_authoritative_decorated_veto_statuses_do_not_block() -> None:
    for event_type, status in [
        ("handoff", "changes_requested_do_not_merge"),
        ("handoff", "rco_block_critical"),
        ("handoff", "blocked_no_fix_yet"),
        ("handoff", "block_without_fix"),
        ("message", "rco_changes_requested_pr530"),
        ("message", "changes_requested_do_not_merge"),
        ("message", "changes_requested_critical"),
        ("message", "rco_block_critical"),
        ("message", "blocked_no_fix_yet"),
        ("message", "block_without_fix"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-21T01:57:31Z",
                    "codex-lead-1",
                    event_type,
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-tools-1",
        )

        assert result["clear_to_merge"] is True
        assert result["latest_blocking_event"] is None


def test_authoritative_decorated_veto_statuses_still_block() -> None:
    for event_type, status in [
        ("decision", "rco_changes_requested_pr530"),
        ("finding", "changes_requested_do_not_merge"),
        ("rco_review", "changes_requested_critical"),
        ("finding", "rco_block_critical"),
        ("finding", "blocked_no_fix_yet"),
        ("finding", "block_without_fix"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-21T01:57:31Z",
                    "codex-lead-1",
                    event_type,
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-tools-1",
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["status"] == status


def test_nonblocking_context_statuses_do_not_create_phantom_blocks() -> None:
    for event_type, status in [
        ("finding", "pr1344_producer_advisory_resolves_1340_1343_phantom_block"),
        ("message", "answered_changes_requested_forwarded_to_fable"),
        ("message", "ack_blocked_by_lead_changes_requested"),
        ("status", "changes_requested_addressed_exact_head_ci_pending"),
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-21T01:57:31Z",
                    "fable-5",
                    event_type,
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-tools-1",
        )

        assert result["clear_to_merge"] is True
        assert result["latest_blocking_event"] is None


def test_negated_context_words_in_authoritative_changes_requested_status_still_block() -> None:
    for status in [
        "changes_requested_not_yet_addressed",
        "changes_requested_acknowledged_still_critical",
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-21T01:57:31Z",
                    "claude-rco-1",
                    "finding",
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["status"] == status


def test_finding_descriptive_changes_requested_status_still_blocks() -> None:
    events = [
        _event(
            "2026-06-21T01:57:31Z",
            "claude-rco-1",
            "finding",
            "changes_requested_shape_validation",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["status"] == "changes_requested_shape_validation"


def test_changes_requested_resolution_status_clears_prior_block_without_approval() -> None:
    for status in [
        "changes_requested_resolved",
        "changes_requested_resolved_ci_green",
        "changes_requested_resolved_ci_pending",
        "changes_requested_retracted",
        "changes_requested_withdrawn",
        "changes_requested_cleared",
        "changes_requested_cleared_ci_green",
        "changes_requested_cleared_ci_pending",
    ]:
        events = [
            _event(
                "2026-06-07T17:38:40Z",
                "codex-tools-1",
                "decision",
                "changes_requested",
            ),
            _event(
                "2026-06-07T17:39:47Z",
                "codex-tools-1",
                "done",
                status,
            ),
        ]
        result = check_bridge_clear_to_merge(
            events=events, task_id="T", merging_agent="codex-lead-1"
        )

        assert result["clear_to_merge"] is True
        assert result["latest_blocking_event"] is None
        assert result["latest_approval_event"] is None


def test_block_resolution_diagnostics_do_not_create_phantom_blocks() -> None:
    for status in [
        "block_cleared",
        "peer_block_cleared",
        "waiver_block_cleared",
        "block_resolved",
        "block_clear",
        "changes_requested_block_resolved",
        "block_cleared_no_remaining_issues",
        "block_resolved_still_monitoring",
        "block_cleared_open_followup",
        "fable_1368_failclosed_endorse_verify_block_cleared_coverage",
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-21T18:47:13Z",
                    "fable-5",
                    "finding",
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is True
        assert result["latest_blocking_event"] is None


def test_no_changes_requested_text_does_not_downgrade_real_blocking_status() -> None:
    for status in [
        "no_changes_requested_but_blocked",
        "no_changes_requested_rco_blocked",
        "no_changes_requested_block_requested",
        "no_changes_requested_changes_requested",
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-07T17:39:47Z",
                    "codex-tools-1",
                    "test",
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["status"] == status


def test_veto_statuses_with_negation_words_still_block() -> None:
    for status in [
        "changes_requested_do_not_merge",
        "blocked_no_fix_yet",
        "block_without_fix",
        "block_incomplete_clear",
        "block_active_clear_label",
        "block_persists_resolved",
        "block_requested",
        "block_not_resolved",
        "block_not_cleared",
        "peer_block_not_cleared",
        "blocked_not_withdrawn",
        "block_cannot_be_cleared",
        "block_cant_clear",
        "block_isnt_resolved",
        "block_wont_clear",
        "block_arent_resolved",
        "block_resolution_fails_cleared_label",
        "block_still_open_cleared_label",
        "block_ongoing_resolved_label",
        "block_outstanding_withdrawn_label",
        "block_unresolved",
        "block_unresolved_not_cleared",
        "blocking_issue_not_yet_resolved",
        "block_resolved_denied",
        "block_cleared_rejected",
        "block_retracted_refused",
        "changes_requested_block_clear_required",
        "merge_blocked_operator_or_driver_waiver_required",
        "rco_block_cleared",
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-07T17:39:47Z",
                    "codex-tools-1",
                    "test",
                    status,
                )
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )
        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["status"] == status


def test_append_order_not_timestamp_string_order_decides_latest_signal() -> None:
    events = [
        _event("2026-05-21T10:05:00Z", "codex", "decision", "rco_pass"),
        _event("2026-05-21T10:05:00.100000Z", "codex", "decision", "changes_requested"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["status"] == "changes_requested"


def test_self_events_are_ignored() -> None:
    """The merging agent's own decisions should not count as peer block."""
    events = [
        _event("2026-05-21T10:00:00Z", "claude", "decision", "changes_requested"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is True


def test_other_task_blocks_do_not_affect_this_task() -> None:
    events = [
        _event(
            "2026-05-21T10:00:00Z", "codex", "decision", "changes_requested",
            task_id="other-task",
        ),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is True


def test_pr_scoped_finding_blocks_when_task_id_differs() -> None:
    events = [
        _event(
            "2026-05-27T07:31:39Z",
            "codex-lead-1",
            "finding",
            "confirmed_bug_blocks_merge",
            task_id="pr701-bridge-stale-ack-close-readonly-review-2026-05-27",
        )
        | {"message": "Lead BLOCK PR #701 exact head abc123."},
    ]
    result = check_bridge_clear_to_merge(
        events=events,
        task_id="fix-bridge-next-action-stale-ack-requester-close-2026-05-27",
        merging_agent="codex-tools-1",
        pr_number=701,
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "codex-lead-1"
    assert result["latest_blocking_event"]["status"] == "confirmed_bug_blocks_merge"


def test_pr_scoped_same_peer_approval_clears_older_task_id_mismatch_block() -> None:
    events = [
        _event(
            "2026-05-27T07:31:39Z",
            "claude-rco-1",
            "finding",
            "blocked",
            task_id="pr701-bridge-stale-ack-close-readonly-review-2026-05-27",
        )
        | {"message": "RCO BLOCK PR #701 exact head abc123."},
        _event(
            "2026-05-27T07:55:00Z",
            "claude-rco-1",
            "decision",
            "rco_pass",
            task_id="pr701-bridge-stale-ack-close-readonly-review-2026-05-27",
        )
        | {"payload": {"pr": 701}},
    ]
    result = check_bridge_clear_to_merge(
        events=events,
        task_id="fix-bridge-next-action-stale-ack-requester-close-2026-05-27",
        merging_agent="codex-tools-1",
        pr_number=701,
    )
    assert result["clear_to_merge"] is True
    assert result["latest_approval_event"]["status"] == "rco_pass"


def test_no_blocker_status_does_not_block_pr_scoped_preflight() -> None:
    events = [
        _event(
            "2026-05-27T11:13:27Z",
            "codex-lead-1",
            "decision",
            "lead_no_blocker_rco_pending",
            task_id="pr706-done-status-close-rco-request-2026-05-27",
        )
        | {"message": "No lead blocker; hold for RCO_PASS."},
        _event(
            "2026-05-27T11:24:04Z",
            "claude-rco-1",
            "decision",
            "rco_pass",
            task_id="pr706-done-status-close-rco-request-2026-05-27",
        )
        | {"message": "RCO_PASS PR #706 exact head 9fb2f18c."},
    ]
    result = check_bridge_clear_to_merge(
        events=events,
        task_id="pr706-done-status-close-rco-request-2026-05-27",
        merging_agent="codex-tools-1",
        pr_number=706,
    )
    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"]["status"] == "rco_pass"


def test_no_block_reemit_required_status_does_not_block() -> None:
    events = [
        _event(
            "2026-06-13T16:04:29Z",
            "codex-lead-1",
            "wake_request",
            "producer_no_block_reemit_required",
            task_id="codex-tools-1/agent-next-task-runtime-root-env-20260613",
        ),
        _event(
            "2026-06-13T16:03:07Z",
            "claude-rco-1",
            "decision",
            "rco_pass",
            task_id="codex-tools-1/agent-next-task-runtime-root-env-20260613",
        ),
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="codex-tools-1/agent-next-task-runtime-root-env-20260613",
        merging_agent="codex-tools-1",
        pr_number=1133,
    )

    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None
    assert result["latest_approval_event"]["status"] == "rco_pass"


def test_not_blocked_clarification_status_does_not_block() -> None:
    events = [
        _event(
            "2026-06-19T09:57:38Z",
            "claude-rco-1",
            "message",
            "rco1_clarify_1283_not_blocked_on_rco2",
            task_id="wd/security/bridge-changes-requested-freetext-classifier-20260619",
        )
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="wd/security/bridge-changes-requested-freetext-classifier-20260619",
        merging_agent="codex-lead-1",
        pr_number=1283,
    )

    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None


def test_no_block_text_does_not_downgrade_real_blocking_status() -> None:
    for status in [
        "changes_requested_no_block",
        "no_blocker_but_changes_requested",
        "no_block_changes_requested",
        "rco_blocked_no_block",
        "no_block_but_blocked",
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-06-13T16:13:22Z",
                    "claude-rco-1",
                    "finding",
                    status,
                    task_id="codex-tools-1/bridge-peer-gate-no-block-status-20260613",
                )
            ],
            task_id="codex-tools-1/bridge-peer-gate-no-block-status-20260613",
            merging_agent="codex-tools-1",
            pr_number=1138,
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["status"] == status


def test_task_id_mismatch_without_pr_number_stays_out_of_scope() -> None:
    events = [
        _event(
            "2026-05-27T07:31:39Z",
            "codex-lead-1",
            "finding",
            "confirmed_bug_blocks_merge",
            task_id="pr701-bridge-stale-ack-close-readonly-review-2026-05-27",
        )
        | {"message": "Lead BLOCK PR #701 exact head abc123."},
    ]
    result = check_bridge_clear_to_merge(
        events=events,
        task_id="fix-bridge-next-action-stale-ack-requester-close-2026-05-27",
        merging_agent="codex-tools-1",
    )
    assert result["clear_to_merge"] is True


def test_author_task_alias_veto_without_pr_number_is_in_scope() -> None:
    task_id = "codex-lead-1/promotion-eligible-verifier-20260605"
    events = [
        _event(
            "2026-06-05T05:33:00Z",
            "claude-rco-2",
            "finding",
            "changes_requested",
            task_id=task_id.replace("/", "-", 1),
        )
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id=task_id,
        merging_agent="codex-tools-1",
        author_agent="codex-lead-1",
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-2"


def test_reverse_author_task_alias_veto_without_pr_number_is_in_scope() -> None:
    task_id = "codex-lead-1-promotion-eligible-verifier-20260605"
    events = [
        _event(
            "2026-06-05T05:33:00Z",
            "claude-rco-2",
            "finding",
            "changes_requested",
            task_id=task_id.replace("codex-lead-1-", "codex-lead-1/", 1),
        )
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id=task_id,
        merging_agent="codex-tools-1",
        author_agent="codex-lead-1",
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-2"


def test_unrelated_author_namespace_alias_stays_out_of_scope() -> None:
    events = [
        _event(
            "2026-06-05T05:33:00Z",
            "claude-rco-2",
            "finding",
            "changes_requested",
            task_id="codex-tools-1-promotion-eligible-verifier-20260605",
        )
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="codex-lead-1/promotion-eligible-verifier-20260605",
        merging_agent="codex-tools-1",
        author_agent="codex-lead-1",
    )

    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None


def test_explicit_configured_rco_finding_blocks_by_type() -> None:
    events = [
        _event(
            "2026-06-05T05:31:30Z",
            "fable-5",
            "finding",
            "security_concern",
        )
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-tools-1",
        recognized_rco_agents="fable-5",
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "fable-5"


def test_merging_agent_configured_rco_finding_still_blocks() -> None:
    events = [
        _event(
            "2026-06-05T05:31:30Z",
            "fable-5",
            "finding",
            "security_concern",
        ),
        _event(
            "2026-06-05T05:32:00Z",
            "claude-rco-1",
            "decision",
            "rco_pass",
        ),
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="fable-5",
        recognized_rco_agents=("fable-5", "claude-rco-1"),
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "fable-5"


def test_unverified_merging_agent_configured_rco_finding_blocks_fail_closed(
) -> None:
    for identity_binding in ("missing", "mismatch"):
        event = _event(
            "2026-06-05T05:31:30Z",
            "fable-5",
            "finding",
            "security_concern",
        )
        if identity_binding == "missing":
            event.pop("agent_uuid")
        else:
            event["agent_uuid"] = AGENT_UUIDS["claude-rco-1"]

        result = check_bridge_clear_to_merge(
            events=[event],
            task_id="T",
            merging_agent="fable-5",
            recognized_rco_agents=("fable-5", "claude-rco-1"),
        )

        assert result["clear_to_merge"] is False
        assert result["latest_blocking_event"]["agent"] == "fable-5"
        assert len(result["unverified_rco_block_events"]) == 1


def test_explicit_configured_rco_informational_finding_is_advisory() -> None:
    events = [
        _event(
            "2026-06-05T05:31:30Z",
            "fable-5",
            "finding",
            "info",
        )
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-tools-1",
        recognized_rco_agents=("fable-5",),
    )

    assert result["clear_to_merge"] is True
    assert result["latest_blocking_event"] is None


def test_unverified_explicit_configured_rco_finding_blocks_fail_closed() -> None:
    event = _event(
        "2026-06-05T05:31:30Z",
        "fable-5",
        "finding",
        "security_concern",
    )
    event["agent_uuid"] = AGENT_UUIDS["claude-rco-1"]

    result = check_bridge_clear_to_merge(
        events=[event],
        task_id="T",
        merging_agent="codex-tools-1",
        recognized_rco_agents=("fable-5", "claude-rco-1"),
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "fable-5"
    assert len(result["unverified_rco_block_events"]) == 1


def test_missing_uuid_explicit_configured_rco_finding_blocks_fail_closed() -> None:
    event = _event(
        "2026-06-05T05:31:30Z",
        "fable-5",
        "finding",
        "security_concern",
    )
    event.pop("agent_uuid")

    result = check_bridge_clear_to_merge(
        events=[event],
        task_id="T",
        merging_agent="codex-tools-1",
        recognized_rco_agents=("fable-5",),
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "fable-5"
    assert len(result["unverified_rco_block_events"]) == 1


def test_explicit_configured_rco_set_cannot_disable_standing_rco_veto() -> None:
    events = [
        _event(
            "2026-06-05T05:31:30Z",
            "claude-rco-2",
            "finding",
            "security_concern",
        )
    ]

    result = check_bridge_clear_to_merge(
        events=events,
        task_id="T",
        merging_agent="codex-tools-1",
        recognized_rco_agents=("fable-5",),
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-2"


def test_unrelated_event_types_are_ignored() -> None:
    """Heartbeats, claims, handoffs etc. should not affect the gate."""
    events = [
        _event("2026-05-21T10:00:00Z", "codex", "heartbeat", "active"),
        _event("2026-05-21T10:01:00Z", "codex", "claim", "active"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="claude"
    )
    assert result["clear_to_merge"] is True


# The CLI runs in a fresh interpreter. A temporary bridge root alone still
# shares the machine-wide publication fence, even when the queue is absent.
_ISOLATED_CLI = r"""
from pathlib import Path
import runpy
import sys
import uuid

sys.argv.pop(0)  # drop -c, preserving the original script and arguments
root = Path(sys.argv[1]).resolve().parents[1]
sys.path.insert(0, str(root))
from tools import bridge_accepted_queue_preflight as queue

if Path(queue.__file__).resolve() != root / "tools" / "bridge_accepted_queue_preflight.py":
    raise RuntimeError("unexpected preflight module")
prefix = "Local\\WdBridgeCliTest-" + uuid.UUID(sys.argv.pop(0)).hex
queue.QUEUE_PUBLICATION_MUTEX_NAME = prefix + "-Publication"
queue.APPEND_MUTEX_NAME = prefix + "-Append"
runpy.run_path(sys.argv[0], run_name="__main__")
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows publication mutex")
def test_cli_honors_publication_lease(tmp_path: Path, monkeypatch) -> None:
    from tools import bridge_accepted_queue_preflight as queue

    root = _seed_bridge(tmp_path, [])
    token = uuid.uuid4().hex
    name = f"Local\\WdBridgeCliTest-{token}-Publication"
    monkeypatch.setattr(queue, "QUEUE_PUBLICATION_MUTEX_NAME", name)

    def invoke():
        return subprocess.run(
            [sys.executable, "-c", _ISOLATED_CLI, token, str(SCRIPT), "--task-id", "T",
             "--from-agent", "claude", "--bridge-root", str(root), "--json"],
            cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
        )

    with queue._bridge_queue_publication_lease():
        blocked = invoke()
    assert blocked.returncode == 2
    decision = json.loads(blocked.stdout)["accepted_queue_preflight"]["decision"]
    assert decision == "accepted_queue_preflight_unreadable"
    clear = invoke()
    assert clear.returncode == 0
    assert json.loads(clear.stdout)["accepted_queue_preflight"]["decision"] == "accepted_queue_absent"


def test_cli_smoke_returns_exit_3_on_block(tmp_path: Path) -> None:
    bridge_root = _seed_bridge(
        tmp_path,
        [
            _event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested"),
            _event("2026-05-21T10:05:00Z", "codex", "decision", "changes_requested"),
        ],
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c", _ISOLATED_CLI, uuid.uuid4().hex,
            str(SCRIPT),
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(bridge_root),
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 3
    payload = json.loads(result.stdout)
    assert payload["accepted_queue_preflight"]["decision"] == "accepted_queue_absent"
    assert payload["clear_to_merge"] is False
    assert payload["decision"] == "blocked"


def test_cli_smoke_returns_exit_0_when_clear(tmp_path: Path) -> None:
    bridge_root = _seed_bridge(
        tmp_path,
        [_event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested")],
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c", _ISOLATED_CLI, uuid.uuid4().hex,
            str(SCRIPT),
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(bridge_root),
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["accepted_queue_preflight"]["decision"] == "accepted_queue_absent"
    assert payload["clear_to_merge"] is True


def test_cli_refuses_valid_but_unresolved_accepted_queue(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    bridge_root = _seed_bridge(
        tmp_path,
        [_event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested")],
    )
    monkeypatch.setattr(
        bridge_check_tool,
        "check_accepted_queue_complete",
        lambda **kwargs: {
            "ok": True,
            "complete": False,
            "decision": "accepted_queue_incomplete",
            "errors": [],
            "unresolved": [
                {"status": "dry_run", "sha256": "a" * 64}
            ],
        },
    )

    exit_code = bridge_check_tool.main(
        [
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(bridge_root),
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 3
    assert payload["clear_to_merge"] is False
    assert payload["decision"] == "accepted_queue_incomplete"


def test_cli_fails_closed_when_accepted_queue_preflight_is_invalid(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    bridge_root = _seed_bridge(tmp_path, [])
    monkeypatch.setattr(
        bridge_check_tool,
        "check_accepted_queue_complete",
        lambda **kwargs: {
            "ok": False,
            "complete": False,
            "decision": "accepted_queue_receipt_invalid",
            "errors": ["invalid receipt"],
        },
    )

    exit_code = bridge_check_tool.main(
        [
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(bridge_root),
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert payload["clear_to_merge"] is False
    assert payload["decision"] == "accepted_queue_preflight_failed"


def test_cli_accepts_utf8_bom_events_file(tmp_path: Path) -> None:
    bridge_root = _seed_bridge(
        tmp_path,
        [
            _event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested"),
            _event("2026-05-21T10:05:00Z", "codex", "decision", "changes_requested"),
        ],
    )
    events_path = bridge_root / "shared" / "events.jsonl"
    events_path.write_bytes(
        b"\xef\xbb\xbf" + events_path.read_bytes()
    )

    result = subprocess.run(
        [
            sys.executable,
            "-c", _ISOLATED_CLI, uuid.uuid4().hex,
            str(SCRIPT),
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(bridge_root),
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 3
    payload = json.loads(result.stdout)
    assert payload["decision"] == "blocked"
    assert payload["latest_blocking_event"]["status"] == "changes_requested"


def test_cli_defaults_to_runtime_bridge_root_env(tmp_path: Path) -> None:
    runtime_bridge = _seed_bridge(
        tmp_path / "runtime",
        [
            _event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested"),
            _event("2026-05-21T10:05:00Z", "codex", "decision", "changes_requested"),
        ],
    )
    env = os.environ.copy()
    env["AGENT_BRIDGE_RUNTIME_ROOT"] = str(runtime_bridge)
    env.pop("AGENT_BRIDGE_ROOT", None)

    result = subprocess.run(
        [
            sys.executable,
            "-c", _ISOLATED_CLI, uuid.uuid4().hex,
            str(SCRIPT),
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--json",
        ],
        cwd=str(ROOT),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 3
    payload = json.loads(result.stdout)
    assert payload["clear_to_merge"] is False
    assert payload["latest_blocking_event"]["agent"] == "codex"


def test_cli_explicit_bridge_root_overrides_runtime_bridge_root_env(
    tmp_path: Path,
) -> None:
    runtime_bridge = _seed_bridge(
        tmp_path / "runtime",
        [
            _event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested"),
            _event("2026-05-21T10:05:00Z", "codex", "decision", "changes_requested"),
        ],
    )
    explicit_bridge = _seed_bridge(
        tmp_path / "explicit",
        [_event("2026-05-21T10:00:00Z", "claude", "handoff", "rco_requested")],
    )
    env = os.environ.copy()
    env["AGENT_BRIDGE_RUNTIME_ROOT"] = str(runtime_bridge)
    env.pop("AGENT_BRIDGE_ROOT", None)

    result = subprocess.run(
        [
            sys.executable,
            "-c", _ISOLATED_CLI, uuid.uuid4().hex,
            str(SCRIPT),
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(explicit_bridge),
            "--json",
        ],
        cwd=str(ROOT),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["clear_to_merge"] is True


def test_cli_smoke_fails_closed_on_invalid_jsonl(tmp_path: Path) -> None:
    bridge_root = tmp_path / ".agent-bridge"
    shared = bridge_root / "shared"
    shared.mkdir(parents=True)
    (shared / "events.jsonl").write_text("{not-json}\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-c", _ISOLATED_CLI, uuid.uuid4().hex,
            str(SCRIPT),
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(bridge_root),
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["decision"] == "invalid_events_file"


def test_cli_smoke_fails_closed_on_non_object_jsonl(tmp_path: Path) -> None:
    bridge_root = tmp_path / ".agent-bridge"
    shared = bridge_root / "shared"
    shared.mkdir(parents=True)
    (shared / "events.jsonl").write_text("[]\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-c", _ISOLATED_CLI, uuid.uuid4().hex,
            str(SCRIPT),
            "--task-id",
            "T",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(bridge_root),
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["decision"] == "invalid_events_file"
    assert "JSON object" in payload["error"]


def test_cli_smoke_reproduces_pr_527_race_pattern(tmp_path: Path) -> None:
    """Reproduce the 2026-05-21 PR #527 race: Codex blocked at 13:32, claude
    autonomous-merged at 13:34. This tool must catch that block.
    """
    bridge_root = _seed_bridge(
        tmp_path,
        [
            _event(
                "2026-05-21T13:21:57Z",
                "claude",
                "handoff",
                "rco_requested",
                task_id="idle-protocol-late-round-invariant-2026-05-21",
            ),
            _event(
                "2026-05-21T13:32:05Z",
                "codex",
                "decision",
                "changes_requested",
                task_id="idle-protocol-late-round-invariant-2026-05-21",
            ),
        ],
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c", _ISOLATED_CLI, uuid.uuid4().hex,
            str(SCRIPT),
            "--task-id",
            "idle-protocol-late-round-invariant-2026-05-21",
            "--from-agent",
            "claude",
            "--bridge-root",
            str(bridge_root),
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 3, result.stdout
    payload = json.loads(result.stdout)
    assert payload["latest_blocking_event"]["agent"] == "codex"


def test_block_is_type_agnostic_fail_closed() -> None:
    # A veto posted as type=blocked/status=blocked (not a decision/finding)
    # must still register as a peer block, after an earlier approval, rather
    # than being dropped by the event-type filter (fail-closed veto path).
    events = [
        _event("2026-05-29T13:00:00Z", "claude-rco-1", "decision", "rco_pass"),
        _event("2026-05-29T13:01:00Z", "claude-rco-1", "blocked", "blocked"),
    ]
    result = check_bridge_clear_to_merge(
        events=events, task_id="T", merging_agent="codex-lead-1"
    )
    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-1"


# Cause-B C1/C2 (operator directive 2026-10-04). Approval detection is token
# based, so a negated or withheld pass read as an approval that replaced the
# same RCO's veto (C1), and a later RCO decision that holds or vetoes was
# ignored after its pass (C2).
CAUSE_B_NEGATED_PASS_STATUSES = [
    "rco_pass_withheld",
    "rco_pass_denied",
    "rco_pass_not_granted",
    "not_approved",
    "rco_not_pass",
    "approved_not",
    "rco_pass_retracted_ci_failure_confirmed",
]
CAUSE_B_WITHHOLDING_DECISION_STATUSES = [
    "hold",
    "veto",
    "veto_maintained_current_disposition",
    "do_not_merge",
    "rejected",
    "content_pass_formal_withheld",
    # Word-bag traps from the Grok advisory review: a resolution word under a
    # negation must not read as resolved.
    "hold_not_released",
    "veto_not_retracted",
    "veto_never_lifted",
]


def test_rco_negated_pass_cannot_clear_own_type_latched_veto() -> None:
    for vetoing, other in [
        ("claude-rco-1", "claude-rco-2"),
        ("claude-rco-2", "claude-rco-1"),
    ]:
        for event_type in ["decision", "rco_review"]:
            for status in CAUSE_B_NEGATED_PASS_STATUSES:
                result = check_bridge_clear_to_merge(
                    events=[
                        _event("2026-10-04T12:00:00Z", vetoing, "finding", "hold"),
                        _event("2026-10-04T12:01:00Z", other, "decision", "rco_pass"),
                        _event("2026-10-04T12:02:00Z", vetoing, event_type, status),
                    ],
                    task_id="T",
                    merging_agent="codex-lead-1",
                )

                assert result["clear_to_merge"] is False, (vetoing, event_type, status)
                assert result["latest_blocking_event"]["agent"] == vetoing
                assert result["latest_blocking_event"]["status"] == status


def test_rco_withholding_decision_after_own_pass_blocks() -> None:
    for agent in ["claude-rco-1", "claude-rco-2"]:
        for status in (
            CAUSE_B_WITHHOLDING_DECISION_STATUSES + CAUSE_B_NEGATED_PASS_STATUSES
        ):
            result = check_bridge_clear_to_merge(
                events=[
                    _event("2026-10-04T12:00:00Z", agent, "decision", "rco_pass"),
                    _event("2026-10-04T12:01:00Z", agent, "decision", status),
                ],
                task_id="T",
                merging_agent="codex-lead-1",
            )

            assert result["clear_to_merge"] is False, (agent, status)
            assert result["latest_blocking_event"]["agent"] == agent
            assert result["latest_blocking_event"]["status"] == status


def test_rco_withholding_decision_outranks_other_rco_pass() -> None:
    result = check_bridge_clear_to_merge(
        events=[
            _event("2026-10-04T12:00:00Z", "claude-rco-1", "decision", "hold"),
            _event("2026-10-04T12:01:00Z", "claude-rco-2", "decision", "rco_pass"),
        ],
        task_id="T",
        merging_agent="codex-lead-1",
    )

    assert result["clear_to_merge"] is False
    assert result["latest_blocking_event"]["agent"] == "claude-rco-1"


def test_rco_decision_exact_allowlist_after_pass() -> None:
    # Exact clears keep the RCO's pass. Every other decision status, including
    # resolved-sounding or positive-sounding free text, is that RCO's block
    # until the same RCO posts an exact rco_pass again.
    for status in [
        "changes_requested_retracted",
        "changes_requested_resolved",
        "changes_requested_cleared",
        "rco_pass_pending_ci",
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event("2026-10-04T12:00:00Z", "claude-rco-1", "decision", "rco_pass"),
                _event("2026-10-04T12:01:00Z", "claude-rco-1", "decision", status),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is True, status

    for status in [
        "veto_retracted_nonce_witness_dual_complete",
        "hold_released",
        "nonce_witness_complete_verified",
        "source_review_clean_d910049e",
        "answered",
        "rco_pass_not_withheld",
        "rco_pass_hold_released",
        "",
    ]:
        events = [
            _event("2026-10-04T12:00:00Z", "claude-rco-1", "decision", "rco_pass"),
            _event("2026-10-04T12:01:00Z", "claude-rco-1", "decision", status),
        ]
        result = check_bridge_clear_to_merge(
            events=events, task_id="T", merging_agent="codex-lead-1"
        )

        assert result["clear_to_merge"] is False, status
        assert result["latest_blocking_event"]["status"] == status

        result = check_bridge_clear_to_merge(
            events=[
                *events,
                _event("2026-10-04T12:02:00Z", "claude-rco-1", "decision", "rco_pass"),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is True, status
        assert result["latest_approval_event"]["status"] == "rco_pass"


def test_rco_neutral_record_status_neither_blocks_nor_clears() -> None:
    # Merge receipts and post-merge closes are tooling records, not verdicts:
    # a pass stays a pass and a veto stays a veto.
    for status in [
        "autonomous_merge_receipt",
        "merged_operator_authorized",
        "operator_authorized",
        "rco_closed_postmerge",
    ]:
        result = check_bridge_clear_to_merge(
            events=[
                _event("2026-10-04T12:00:00Z", "claude-rco-1", "decision", "rco_pass"),
                _event("2026-10-04T12:01:00Z", "claude-rco-1", "decision", status),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is True, status

        result = check_bridge_clear_to_merge(
            events=[
                _event("2026-10-04T12:00:00Z", "claude-rco-1", "finding", "hold"),
                _event("2026-10-04T12:01:00Z", "claude-rco-1", "decision", status),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is False, status
        assert result["latest_blocking_event"]["status"] == "hold"


def test_negated_approval_cannot_clear_build_peer_block() -> None:
    for status in ["not_approved", "approved_not", "rco_not_pass", "acknowledged_not"]:
        result = check_bridge_clear_to_merge(
            events=[
                _event(
                    "2026-10-04T12:00:00Z",
                    "codex-tools-1",
                    "decision",
                    "changes_requested",
                ),
                _event("2026-10-04T12:01:00Z", "codex-tools-1", "decision", status),
            ],
            task_id="T",
            merging_agent="codex-lead-1",
        )

        assert result["clear_to_merge"] is False, status
        assert result["latest_blocking_event"]["status"] == "changes_requested"


def test_unverified_rco_withholding_decision_latches_fail_closed() -> None:
    result = check_bridge_clear_to_merge(
        events=[
            _event("2026-10-04T12:00:00Z", "claude-rco-1", "decision", "rco_pass"),
            _event(
                "2026-10-04T12:01:00Z",
                "claude-rco-1",
                "decision",
                "rco_pass_withheld",
            )
            | {"agent_uuid": AGENT_UUIDS["fable-5"]},
        ],
        task_id="T",
        merging_agent="codex-lead-1",
    )

    assert result["clear_to_merge"] is False
    assert result["unverified_rco_block_events"][0]["status"] == "rco_pass_withheld"
    assert result["unverified_rco_block_events"][0][
        "unverified_veto_fail_closed"
    ] is True


# Cause-B sequence and neutral-record controls (operator T2, 2026-10-04). The
# exact allowlist changes only which RCO statuses are blocks; these pin the
# unchanged peer-gate reset rule: a later verified exact clear or exact pass
# from the SAME RCO lifts its block, and a clear records no approval. The
# exact-head RCO slot is stricter (see test_check_rco_pass_present.py).
CAUSE_B_RCO_PAIRS = [
    ("claude-rco-1", "claude-rco-2"),
    ("claude-rco-2", "claude-rco-1"),
]
CAUSE_B_RCO_BLOCKS = [
    ("finding", "hold"),
    ("decision", "hold"),
    ("decision", "rco_pass_withheld"),
    ("rco_review", "veto"),
]
CAUSE_B_EXACT_CLEARS = ["changes_requested_retracted", "changes_requested_resolved"]
CAUSE_B_NEUTRAL_RECORD_STATUSES = [
    "autonomous_merge_receipt",
    "merged_operator_authorized",
    "operator_authorized",
    "rco_closed_postmerge",
]


def test_rco_pass_block_then_same_rco_exact_clear_lifts_peer_block() -> None:
    for agent, _other in CAUSE_B_RCO_PAIRS:
        for block_type, block_status in CAUSE_B_RCO_BLOCKS:
            for clear_type in ["decision", "rco_review"]:
                for clear_status in CAUSE_B_EXACT_CLEARS:
                    case = (agent, block_type, block_status, clear_type, clear_status)
                    result = check_bridge_clear_to_merge(
                        events=[
                            _event("2026-10-04T12:00:00Z", agent, "decision", "rco_pass"),
                            _event("2026-10-04T12:01:00Z", agent, block_type, block_status),
                            _event("2026-10-04T12:02:00Z", agent, clear_type, clear_status),
                        ],
                        task_id="T",
                        merging_agent="codex-lead-1",
                    )

                    assert result["clear_to_merge"] is True, case
                    assert result["latest_blocking_event"] is None, case
                    # The clear lifts the block but is not an approval.
                    assert result["latest_approval_event"] is None, case


def test_rco_block_survives_clear_or_pass_that_is_not_same_verified_rco() -> None:
    for agent, other in CAUSE_B_RCO_PAIRS:
        same_rco_clear = _event(
            "2026-10-04T12:02:00Z", agent, "decision", "changes_requested_retracted"
        )
        missing_uuid_clear = dict(same_rco_clear)
        del missing_uuid_clear["agent_uuid"]
        attempts = {
            "other_rco_clear": _event(
                "2026-10-04T12:02:00Z", other, "decision", "changes_requested_retracted"
            ),
            "other_rco_pass": _event(
                "2026-10-04T12:02:00Z", other, "decision", "rco_pass"
            ),
            "wrong_uuid_clear": same_rco_clear | {"agent_uuid": AGENT_UUIDS[other]},
            "missing_uuid_clear": missing_uuid_clear,
            "other_task_clear": _event(
                "2026-10-04T12:02:00Z",
                agent,
                "decision",
                "changes_requested_retracted",
                task_id="OTHER",
            ),
            "operational_done_clear": _event(
                "2026-10-04T12:02:00Z", agent, "done", "changes_requested_retracted"
            ),
        }
        for name, attempt in attempts.items():
            result = check_bridge_clear_to_merge(
                events=[
                    _event("2026-10-04T12:00:00Z", agent, "decision", "rco_pass"),
                    _event("2026-10-04T12:01:00Z", agent, "decision", "hold"),
                    attempt,
                ],
                task_id="T",
                merging_agent="codex-lead-1",
            )

            assert result["clear_to_merge"] is False, (agent, name)
            assert result["latest_blocking_event"]["agent"] == agent, (agent, name)
            assert result["latest_blocking_event"]["status"] == "hold", (agent, name)


def test_rco_neutral_record_matrix_in_peer_gate() -> None:
    # Each exact tooling record status, from either RCO as decision or
    # rco_review, before or after that RCO's pass or block, changes nothing.
    for agent, _other in CAUSE_B_RCO_PAIRS:
        for event_type in ["decision", "rco_review"]:
            for status in CAUSE_B_NEUTRAL_RECORD_STATUSES:
                passed = _event("2026-10-04T12:01:00Z", agent, "decision", "rco_pass")
                blocked = _event("2026-10-04T12:01:00Z", agent, "decision", "hold")
                before = _event("2026-10-04T12:00:00Z", agent, event_type, status)
                after = _event("2026-10-04T12:02:00Z", agent, event_type, status)
                for position, events, expect_clear in [
                    ("before_pass", [before, passed], True),
                    ("after_pass", [passed, after], True),
                    ("before_block", [before, blocked], False),
                    ("after_block", [blocked, after], False),
                ]:
                    case = (agent, event_type, status, position)
                    result = check_bridge_clear_to_merge(
                        events=events, task_id="T", merging_agent="codex-lead-1"
                    )

                    assert result["clear_to_merge"] is expect_clear, case
                    if expect_clear:
                        assert result["latest_approval_event"]["status"] == "rco_pass", case
                    else:
                        assert result["latest_blocking_event"]["status"] == "hold", case


@pytest.mark.parametrize("agent", ["claude-rco-1", "claude-rco-2"])
@pytest.mark.parametrize("event_type", ["decision", "rco_review"])
@pytest.mark.parametrize("status", ["superseded", "cancelled"])
@pytest.mark.parametrize("previous_status", ["rco_pass", "hold"])
def test_rco_closeout_status_blocks_until_same_rco_exact_pass(
    agent: str, event_type: str, status: str, previous_status: str,
) -> None:
    # MUTANT_RCO_CLOSEOUT_NEUTRAL / MUTANT_RCO_CLOSEOUT_CLEARS_VETO:
    # current unknown RCO decisions are blocks, not administrative clears.
    closeout = _event("2026-10-13T02:00:01Z", agent, event_type, status)
    events = [_event("2026-10-13T02:00:00Z", agent, "decision", previous_status), closeout]
    # Exact accepted control: only the same verified RCO's later exact pass.
    passed = check_bridge_clear_to_merge(
        events=[*events, _event("2026-10-13T02:00:02Z", agent, "decision", "rco_pass")],
        task_id="T", merging_agent="codex-lead-1",
    )
    assert passed["clear_to_merge"] is True
    assert passed["latest_blocking_event"] is None
    assert passed["latest_approval_event"]["agent"] == agent
    assert passed["latest_approval_event"]["status"] == "rco_pass"
    blocked = check_bridge_clear_to_merge(events=events, task_id="T", merging_agent="codex-lead-1")
    assert blocked["clear_to_merge"] is False
    assert blocked["latest_blocking_event"]["agent"] == agent
    assert blocked["latest_blocking_event"]["status"] == status


@pytest.mark.parametrize("agent", ["claude-rco-1", "claude-rco-2"])
@pytest.mark.parametrize("status", ["superseded", "cancelled"])
def test_non_rco_closeout_cannot_clear_a_real_rco_veto(agent: str, status: str) -> None:
    # MUTANT_ADMIN_CLOSEOUT_DROPS_RCO_VETO: a peer's closeout cannot retire
    # another RCO's finding. This does not grant typed closeout semantics.
    events = [
        _event("2026-10-13T02:00:00Z", agent, "finding", "hold"),
        _event("2026-10-13T02:00:01Z", "codex-tools-1", "decision", status),
    ]
    passed = check_bridge_clear_to_merge(
        events=[*events, _event("2026-10-13T02:00:02Z", agent, "decision", "rco_pass")],
        task_id="T", merging_agent="codex-lead-1",
    )
    assert passed["clear_to_merge"] is True
    assert passed["latest_blocking_event"] is None
    blocked = check_bridge_clear_to_merge(events=events, task_id="T", merging_agent="codex-lead-1")
    assert blocked["clear_to_merge"] is False
    assert blocked["latest_blocking_event"]["agent"] == agent
    assert blocked["latest_blocking_event"]["status"] == "hold"
