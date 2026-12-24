# SPDX-License-Identifier: BUSL-1.1
"""Tests for tools/check_rco_pass_present.py.

Covers the exact forged cases required for the RCO pass presence gate
(Rule 9a: RCO absence = NO merge). All tests offline/deterministic, no network.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from test_bridge_rco_enrollment import install_synthetic_enrollment

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "check_rco_pass_present.py"

sys.path.insert(0, str(ROOT))

from tools.check_rco_pass_present import (  # noqa: E402
    check_rco_pass_present as _check_rco_pass_present,
    DEFAULT_EVENTS_PATH,
    _is_blocking_status as _rco_gate_is_blocking_status,
    _read_events,
)
from tools.check_bridge_changes_requested import (  # noqa: E402
    _is_blocking_status as _peer_gate_is_blocking_status,
)
from tools.idle_consensus_auto_merge import (  # noqa: E402
    _is_consensus_block as _consensus_is_blocking_status,
)
import waggledance.core.bridge_identity_registry as identity_registry_module  # noqa: E402
from waggledance.core.bridge_identity_registry import (  # noqa: E402
    load_bridge_identity_registry,
)

AGENT_UUIDS = {
    "claude-rco-1": "2b2f6ff9-06c2-4ec8-b526-f10071ce7103",
    "claude-rco-2": "76739997-0058-41a2-8514-78ff295537aa",
    "claude-rco-3": "3c7f49d1-5ac4-4ca3-8ff5-6c97c07bcd50",
    "codex-lead-1": "d3c9d1d1-96a9-4eb8-a8e2-6f05f9d1a101",
    "codex-tools-1": "7a8af68d-20bc-4598-9953-23c5dd98b102",
    "fable-5": "f8b1e5c0-3d2a-4e6b-9c1f-7a0d5e2b4c80",
}


def _seed_events(tmp_path: Path, events: list[dict]) -> Path:
    """Write a minimal events.jsonl under a temp .agent-bridge for CLI tests."""
    bridge = tmp_path / ".agent-bridge"
    shared = bridge / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    events_path = shared / "events.jsonl"
    with events_path.open("w", encoding="utf-8", newline="\n") as fh:
        for ev in events:
            fh.write(json.dumps(ev, sort_keys=True) + "\n")
    return events_path


def test_read_events_skips_bare_null_event_line(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    event = _rco_event()
    events_path.write_text(
        "\n".join(["null", json.dumps(event, sort_keys=True)]),
        encoding="utf-8",
    )

    assert _read_events(events_path) == [event]


def _rco_event(
    *,
    ts: str = "2026-06-03T12:00:00Z",
    agent: str = "claude-rco-1",
    type_: str = "decision",
    status: str = "rco_pass",
    task_id: str = "waggledance/grok-scout-1/rco-pass-presence-gate-20260603",
    message: str = "",
    payload: dict | None = None,
) -> dict:
    ev = {
        "ts_utc": ts,
        "agent": agent,
        "type": type_,
        "status": status,
        "task_id": task_id,
        "message": message,
        "payload": payload or {},
        "severity": "",
        "to": "",
        "paths": [],
        "write_scope": [],
        "run_id": "",
        "pid": 0,
        "cwd": "",
    }
    if agent in AGENT_UUIDS:
        ev["agent_uuid"] = AGENT_UUIDS[agent]
    return ev


HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OTHER_HEAD = "0000000000000000000000000000000000000000"
TASK = "waggledance/grok-scout-1/rco-pass-presence-gate-20260603"
AUTHOR = "codex-lead-1"


def check_rco_pass_present(*args, **kwargs):
    kwargs.setdefault("author_agent", AUTHOR)
    return _check_rco_pass_present(*args, **kwargs)


# --- unit tests on the library function -----------------------------------


def test_missing_identity_registry_requires_explicit_offline_opt_in(
    tmp_path: Path,
) -> None:
    missing_registry = tmp_path / "missing_bridge_identity_registry.json"

    with pytest.raises(ValueError, match="bridge identity registry not found"):
        load_bridge_identity_registry(missing_registry)

    assert load_bridge_identity_registry(missing_registry, allow_missing=True) == {}


def test_missing_default_identity_registry_refuses_rco_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    missing_registry = tmp_path / "missing_bridge_identity_registry.json"
    monkeypatch.setattr(
        identity_registry_module,
        "DEFAULT_BRIDGE_IDENTITY_REGISTRY_PATH",
        missing_registry,
    )
    events = [
        _rco_event(
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
        )
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "invalid_identity_registry"
    assert result["has_qualifying_rco_pass_at_head"] is False
    assert "bridge identity registry not found" in result["error"]


def test_pass_at_head_present_returns_ok() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD} for the task.",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["has_qualifying_rco_pass_at_head"] is True
    assert result["latest_rco_is_veto"] is False
    assert result["rco_pass_event"] is not None
    # All claim gates false per hard rule
    for key in (
        "claim_gate_satisfied",
        "claim_safe",
        "literal_future_claim_safe",
        "controls_present",
        "runtime_authority_granted",
        "external_writes_applied",
        "required_runtime_evidence_present",
    ):
        assert result[key] is False


def test_unenrolled_third_rco_public_uuid_pass_never_fills_the_slot() -> None:
    event = _rco_event(agent="claude-rco-3", payload={"exact_head": HEAD})
    result = check_rco_pass_present(events=[event], task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["has_qualifying_rco_pass_at_head"] is False


def test_explicit_nondefault_reviewer_override_keeps_legacy_semantics():
    candidate = _rco_event(agent="fable-5", payload={"exact_head": HEAD})
    result = check_rco_pass_present(events=[candidate], task_id=TASK, head=HEAD,
                                    rco_agent="fable-5")
    assert result["ok"] is True
    assert result["has_qualifying_rco_pass_at_head"] is True


def test_no_pass_silence_refuses() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_requested",  # not a pass
            type_="handoff",
            message="review requested",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["decision"] in {"no_qualifying_pass", "rco_pass_absent"}
    assert result["has_qualifying_rco_pass_at_head"] is False


def test_pass_at_different_old_head_is_stale_refuse() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {OTHER_HEAD}.",  # different head
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["has_qualifying_rco_pass_at_head"] is False
    assert result["decision"] == "no_qualifying_pass"
    assert result["has_stale_rco_pass_at_other_head"] is True
    assert result["latest_stale_rco_pass_event"]["referenced_heads"] == [OTHER_HEAD]
    assert result["rco_reemit_guidance"] == {
        "required": True,
        "reason": "stale_rco_pass_head",
        "preferred_task_id": TASK,
        "accepted_task_ids": [TASK],
        "head": HEAD,
        "stale_heads": [OTHER_HEAD],
        "target_rco_agents": ["claude-rco-1", "claude-rco-2", "claude-rco-3"],
        "legacy_request_status": "rco_requested",
    }


def test_stale_pass_diagnostic_does_not_block_later_exact_pass() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at old head {OTHER_HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["has_stale_rco_pass_at_other_head"] is True
    assert result["latest_stale_rco_pass_event"]["referenced_heads"] == [OTHER_HEAD]
    assert result["rco_reemit_guidance"] is None


def test_changes_requested_after_pass_refuses() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status="changes_requested",
            type_="decision",
            message="found issues after review",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["latest_rco_is_veto"] is True
    assert (
        result["has_qualifying_rco_pass_at_head"] is True
    )  # pass existed but superseded


def test_triage_disposition_cannot_clear_rco_veto_after_pass() -> None:
    events = [
        _rco_event(
            ts="2026-08-26T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-08-26T10:01:00Z",
            status="changes_requested",
            type_="decision",
            message="blocking defect",
        ),
        _rco_event(
            ts="2026-08-26T10:02:00Z",
            agent="codex-lead-1",
            status="recorded",
            type_="triage_disposition",
            message="ack_dispatch",
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["latest_rco_is_veto"] is True


def test_message_changes_requested_after_pass_does_not_veto() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status="changes_requested",
            type_="message",
            message="bridge conversation mention, not an authoritative veto",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["latest_rco_is_veto"] is False


@pytest.mark.parametrize(
    "status",
    [
        "changes_requested_concurrence",
        "changes_requested_resolved",
        "changes_requested_resolved_ci_green",
        "changes_requested_resolved_ci_pending",
        "changes_requested_cleared",
        "changes_requested_cleared_ci_green",
        "changes_requested_cleared_ci_pending",
        "changes_requested_retracted",
        "changes_requested_withdrawn",
        "rco_changes_requested_cleared",
        "rco_changes_requested_retracted",
        "rco_changes_requested_withdrawn",
    ],
)
def test_neutral_changes_requested_status_after_pass_does_not_veto(
    status: str,
) -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status=status,
            type_="message",
            message="neutral follow-up; not a veto",
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["latest_rco_is_veto"] is False


def test_finding_info_after_pass_does_not_veto() -> None:
    # finding/info is an advisory note, not a veto: a prior exact-head rco_pass
    # must stand (the finding/info vetoed_after_pass bug).
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status="info",
            type_="finding",
            message="advisory governance note after pass; not a veto",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["latest_rco_is_veto"] is False
    assert result["has_qualifying_rco_pass_at_head"] is True


@pytest.mark.parametrize(
    "status",
    [
        "tools_peer_block_clear_needed_after_reattribution",
        "peer_block_is_g4_classifier_artifact_no_real_veto",
        "approved_waiver_block_cleared",
        "fable_1368_failclosed_endorse_verify_block_cleared_coverage",
        "block_cleared",
        "block_resolved",
        "block_cleared_no_remaining_issues",
        "block_resolved_still_monitoring",
        "block_cleared_open_followup",
    ],
)
def test_bridge_non_veto_finding_status_after_pass_does_not_veto(
    status: str,
) -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status=status,
            type_="finding",
            message="diagnostic bridge status, not a veto",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["latest_rco_is_veto"] is False


@pytest.mark.parametrize(
    "status",
    [
        "changes_requested_NOT_resolved",
        "rco_changes_requested_not_cleared",
    ],
)
def test_negated_changes_requested_status_after_pass_still_vetoes(
    status: str,
) -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status=status,
            type_="finding",
            message="still blocked; not resolved",
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["latest_rco_is_veto"] is True


def test_finding_changes_requested_after_pass_still_vetoes() -> None:
    # Positive control: a real veto-finding (type=finding/changes_requested)
    # STILL blocks -- the informational exemption must not fail-open.
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status="changes_requested",
            type_="finding",
            message="real veto raised after review",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["latest_rco_is_veto"] is True


def test_not_blocked_clarification_status_after_pass_does_not_veto() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status="rco1_clarify_1283_not_blocked_on_rco2",
            type_="message",
            message="clarifying that another RCO is not a hard blocker",
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["latest_rco_is_veto"] is False


def test_finding_ambiguous_status_after_pass_still_vetoes_fail_closed() -> None:
    # Fail-closed control: an ambiguous/unknown finding status (NOT in the tight
    # informational allowlist, not an approval, not lexically blocking) still
    # vetoes -- only explicitly-informational statuses are exempted.
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status="operator_review_required",
            type_="finding",
            message="ambiguous status must remain a veto (fail-closed)",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["latest_rco_is_veto"] is True


@pytest.mark.parametrize("status", ["blocked_no_fix_yet", "block_without_fix"])
def test_block_status_with_negation_context_after_pass_still_vetoes(
    status: str,
) -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status=status,
            type_="finding",
            message="still blocked",
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["latest_rco_is_veto"] is True


@pytest.mark.parametrize(
    ("event_type", "status", "expected"),
    [
        ("finding", "tools_peer_block_clear_needed_after_reattribution", False),
        ("finding", "peer_block_is_g4_classifier_artifact_no_real_veto", False),
        ("finding", "approved_waiver_block_cleared", False),
        (
            "finding",
            "fable_1368_failclosed_endorse_verify_block_cleared_coverage",
            False,
        ),
        ("finding", "block_cleared", False),
        ("finding", "block_resolved", False),
        ("finding", "block_cleared_no_remaining_issues", False),
        ("finding", "changes_requested", True),
        ("finding", "rco_changes_requested_not_cleared", True),
        ("finding", "block_not_resolved", True),
        ("finding", "block_incomplete_clear", True),
        ("message", "changes_requested", False),
        ("blocked", "blocked", True),
    ],
)
def test_bridge_veto_classifiers_share_status_taxonomy(
    event_type: str,
    status: str,
    expected: bool,
) -> None:
    assert _peer_gate_is_blocking_status(status, event_type=event_type) is expected
    assert _consensus_is_blocking_status(status, event_type=event_type) is expected
    assert _rco_gate_is_blocking_status(status, event_type=event_type) is expected


def test_type_blocked_with_info_status_still_vetoes() -> None:
    # The informational exemption is type=finding only; type=blocked is
    # semantically a block and vetoes regardless of its status.
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            status="info",
            type_="blocked",
            message="type=blocked is a block regardless of status",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["latest_rco_is_veto"] is True


def test_pass_present_no_later_veto_ok() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"approved at head {HEAD}",
        ),
        # a later non-veto non-pass signal does not supersede
        _rco_event(
            ts="2026-06-03T10:10:00Z",
            status="rco_pass_pending_ci",
            type_="decision",
            message="noted CI pending but already passed at head",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is True
    assert result["has_qualifying_rco_pass_at_head"] is True
    assert result["decision"] == "rco_pass_present"


def test_wrong_rco_agent_identity_not_counted() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            agent="codex-tools-1",  # wrong identity
            status="rco_pass",
            type_="decision",
            message=f"at head {HEAD}",
        ),
        _rco_event(
            ts="2026-06-03T10:01:00Z",
            agent="claude-rco-1",
            status="rco_requested",
            type_="handoff",
            message="request only",
        ),
    ]
    result = check_rco_pass_present(
        events=events, task_id=TASK, head=HEAD, rco_agent="claude-rco-1"
    )
    assert result["ok"] is False
    assert result["has_qualifying_rco_pass_at_head"] is False


@pytest.mark.parametrize("agent", ["claude-rco-2", "claude-rco-3"])
def test_backup_rco_pass_satisfies_default_rco_set(agent, tmp_path, monkeypatch) -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            agent=agent,
            status="rco_pass",
            type_="decision",
            message=f"backup RCO_PASS at exact head {HEAD}",
        ),
    ]
    if agent == "claude-rco-3":
        proof = install_synthetic_enrollment(tmp_path, monkeypatch, provisioned=True)
        events[0].update({key: proof[key] for key in ("agent_uuid", "session_id", "run_id")})
        events[0]["payload"]["execution_evidence"] = proof["payload"]["execution_evidence"]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is True
    assert result["satisfying_rco_agent"] == agent
    assert result["eligible_rco_agents"] == ["claude-rco-1", "claude-rco-2", "claude-rco-3"]


def test_registered_rco_uuid_mismatch_does_not_count() -> None:
    events = [
        _rco_event(
            agent="claude-rco-2",
            status="rco_pass",
            type_="decision",
            message=f"forged backup RCO_PASS at exact head {HEAD}",
        )
        | {"agent_uuid": AGENT_UUIDS["fable-5"]},
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["has_qualifying_rco_pass_at_head"] is False
    assert result["ignored_identity_mismatch_events"][0]["agent"] == "claude-rco-2"
    assert (
        result["ignored_identity_mismatch_events"][0]["identity_binding_status"]
        == "mismatch_uuid"
    )


def test_registered_rco_missing_uuid_veto_latches_fail_closed() -> None:
    # Contract fix (bridge audit 2026-07-02): an unverified VETO-shaped event
    # from a recognized-RCO name now latches instead of being dropped. The
    # worst case of honoring a forged veto is a spurious hold (safe); the
    # worst case of dropping a real one is a merge past a live veto.
    unverified_veto = _rco_event(
        ts="2026-06-03T10:01:00Z",
        status="changes_requested",
        type_="finding",
        message="unsigned veto",
    )
    unverified_veto.pop("agent_uuid")
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
        ),
        unverified_veto,
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    # The pass itself remains qualifying; the unverified veto outranks it at
    # the ok/decision level (veto outranks pass).
    assert result["has_qualifying_rco_pass_at_head"] is True
    assert result["unverified_rco_veto_events"][0][
        "unverified_veto_fail_closed"
    ] is True


def test_unverified_rco_pass_still_gets_no_credit() -> None:
    # Asymmetry: an unverified PASS never counts (forge resistance intact).
    unverified_pass = _rco_event(
        ts="2026-06-03T10:00:00Z",
        status="rco_pass",
        type_="decision",
        message=f"RCO_PASS at exact head {HEAD}",
    )
    unverified_pass.pop("agent_uuid")

    result = check_rco_pass_present(
        events=[unverified_pass], task_id=TASK, head=HEAD
    )

    assert result["has_qualifying_rco_pass_at_head"] is False
    assert (
        result["ignored_identity_mismatch_events"][0]["identity_binding_status"]
        == "missing_uuid"
    )


def test_cross_identity_drift_cannot_bypass_rco_veto() -> None:
    # The re-analysis scenario: rco-1 vetoes with a drifted uuid AFTER rco-2's
    # VERIFIED pass. The drifted veto must still hold this gate. (The
    # earlier-veto variant belongs to the peer preflight by design and is
    # covered in test_check_bridge_changes_requested.)
    drifted_veto = _rco_event(
        ts="2026-06-03T10:10:00Z",
        agent="claude-rco-1",
        status="changes_requested",
        type_="finding",
        message="veto from drifted identity",
    )
    drifted_veto["agent_uuid"] = "00000000-dead-beef-0000-000000000000"
    events = [
        _rco_event(
            ts="2026-06-03T10:05:00Z",
            agent="claude-rco-2",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
        ),
        drifted_veto,
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert "claude-rco-1" in result["blocking_rco_agents"]
    assert result["unverified_rco_veto_events"][0]["agent"] == "claude-rco-1"


def test_author_rco_self_pass_is_excluded_fail_closed() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            agent="claude-rco-2",
            status="rco_pass",
            type_="decision",
            message=f"self RCO_PASS at exact head {HEAD}",
        ),
    ]
    result = check_rco_pass_present(
        events=events,
        task_id=TASK,
        head=HEAD,
        author_agent="claude-rco-2",
    )
    assert result["ok"] is False
    assert result["decision"] == "no_qualifying_pass"
    assert result["eligible_rco_agents"] == ["claude-rco-1", "claude-rco-3"]
    assert result["satisfying_rco_agent"] is None


def test_veto_from_other_recognized_rco_blocks_backup_set() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            agent="claude-rco-1",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
        ),
        _rco_event(
            ts="2026-06-03T10:01:00Z",
            agent="claude-rco-2",
            status="changes_requested",
            type_="finding",
            message="backup RCO veto at same head",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["blocking_rco_agents"] == ["claude-rco-2"]


def test_stale_other_rco_veto_before_fresh_pass_blocks_rco_slot() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T09:00:00Z",
            agent="claude-rco-2",
            status="open",
            type_="finding",
            message="initial finding before the current reviewed head",
        ),
        _rco_event(
            ts="2026-06-03T09:10:00Z",
            agent="claude-rco-2",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at stale head {OTHER_HEAD}",
        ),
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            agent="claude-rco-1",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["satisfying_rco_agent"] == "claude-rco-1"
    assert result["blocking_rco_agents"] == ["claude-rco-2"]
    assert result["has_stale_rco_pass_at_other_head"] is True


def test_veto_then_fresh_pass_at_head_allows() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T09:00:00Z",
            status="changes_requested",
            type_="finding",
            message="initial block",
        ),
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="rco_review",
            message=f"re-reviewed; RCO_PASS at exact head {HEAD}",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is True
    assert result["has_qualifying_rco_pass_at_head"] is True
    assert result["latest_rco_is_veto"] is False


def test_type_blocked_counts_as_veto_after_pass() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"pass at {HEAD}",
        ),
        {
            "ts_utc": "2026-06-03T10:05:00Z",
            "agent": "claude-rco-1",
            "agent_uuid": AGENT_UUIDS["claude-rco-1"],
            "type": "blocked",
            "status": "blocked",
            "task_id": TASK,
            "message": "veto via blocked type",
            "payload": {},
        },
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"


def test_non_decision_type_pass_ignored() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="message",  # not decision/rco_review
            message=f"pass at head {HEAD}",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["has_qualifying_rco_pass_at_head"] is False


def test_payload_head_without_exact_head_does_not_qualify() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message="RCO_PASS (head not mentioned in text)",
            payload={
                "head": HEAD
            },
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["has_qualifying_rco_pass_at_head"] is False


def test_payload_exact_head_qualifies_without_message_sha() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message="RCO_PASS for reviewed head",
            payload={"exact_head": HEAD},
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["has_qualifying_rco_pass_at_head"] is True


def test_payload_exact_head_conflict_cannot_be_overridden_by_message() -> None:
    events = [
        _rco_event(
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS for {OTHER_HEAD}; requested SHA mention: {HEAD}",
            payload={"exact_head": OTHER_HEAD},
        )
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["decision"] == "no_qualifying_pass"
    assert result["has_qualifying_rco_pass_at_head"] is False
    assert result["has_stale_rco_pass_at_other_head"] is True


def test_malformed_payload_exact_head_cannot_fall_back_to_message() -> None:
    events = [
        _rco_event(
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
            payload={"exact_head": {"sha": HEAD}},
        )
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["decision"] == "no_qualifying_pass"
    assert result["has_qualifying_rco_pass_at_head"] is False


def test_payload_exact_head_allows_case_and_whitespace() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message="RCO_PASS for reviewed head",
            payload={"exact_head": f"  {HEAD.upper()}  "},
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["has_qualifying_rco_pass_at_head"] is True


def test_non_string_payload_exact_head_does_not_qualify() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message="RCO_PASS for reviewed head",
            payload={"exact_head": {"sha": HEAD}},
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["decision"] == "no_qualifying_pass"
    assert result["has_qualifying_rco_pass_at_head"] is False


def test_other_task_events_ignored() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass",
            type_="decision",
            message=f"pass at {HEAD}",
            task_id="some/other-task",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False


def test_author_task_slash_alias_pass_counts_without_mismatch() -> None:
    target_task = "codex-lead-1-promotion-canonical-consensus-regressions-20260607"
    slash_task = "codex-lead-1/promotion-canonical-consensus-regressions-20260607"
    events = [
        _rco_event(
            ts="2026-06-07T18:10:00Z",
            agent="claude-rco-2",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
            task_id=slash_task,
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=target_task, head=HEAD)

    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["has_qualifying_rco_pass_at_head"] is True
    assert result["has_task_id_mismatch_rco_pass_at_head"] is False
    assert result["rco_reemit_guidance"] is None
    assert result["task_id_aliases"] == [slash_task]
    assert result["rco_pass_event"]["task_id"] == slash_task
    assert result["accepted_task_id_alias_rco_events"] == [
        {
            "ts_utc": "2026-06-07T18:10:00Z",
            "agent": "claude-rco-2",
            "agent_uuid": AGENT_UUIDS["claude-rco-2"],
            "type": "decision",
            "status": "rco_pass",
            "task_id": slash_task,
        }
    ]


def test_author_task_alias_pass_is_blocked_by_later_canonical_veto() -> None:
    target_task = "codex-lead-1-promotion-canonical-consensus-regressions-20260607"
    slash_task = "codex-lead-1/promotion-canonical-consensus-regressions-20260607"
    events = [
        _rco_event(
            ts="2026-06-07T18:10:00Z",
            agent="claude-rco-2",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
            task_id=slash_task,
        ),
        _rco_event(
            ts="2026-06-07T18:11:00Z",
            agent="claude-rco-2",
            status="changes_requested",
            type_="decision",
            message="later canonical veto",
            task_id=target_task,
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=target_task, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["has_qualifying_rco_pass_at_head"] is True
    assert result["blocking_rco_agents"] == ["claude-rco-2"]


def test_unrelated_task_exact_head_pass_is_reported_without_counting() -> None:
    target_task = "codex-lead-1-promotion-canonical-consensus-regressions-20260607"
    other_task = "codex-tools-1/promotion-canonical-consensus-regressions-20260607"
    events = [
        _rco_event(
            ts="2026-06-07T18:10:00Z",
            agent="claude-rco-2",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
            task_id=other_task,
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=target_task, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "no_rco_events_for_task"
    assert result["has_qualifying_rco_pass_at_head"] is False
    assert result["has_task_id_mismatch_rco_pass_at_head"] is True
    assert result["rco_reemit_guidance"] == {
        "required": True,
        "reason": "task_id_mismatch_rco_pass_at_head",
        "preferred_task_id": target_task,
        "accepted_task_ids": [
            target_task,
            "codex-lead-1/promotion-canonical-consensus-regressions-20260607",
        ],
        "rejected_task_ids": [other_task],
        "head": HEAD,
        "target_rco_agents": ["claude-rco-1", "claude-rco-2", "claude-rco-3"],
        "legacy_request_status": "rco_requested",
    }
    assert result["task_id_mismatch_rco_events"] == [
        {
            "ts_utc": "2026-06-07T18:10:00Z",
            "agent": "claude-rco-2",
            "agent_uuid": AGENT_UUIDS["claude-rco-2"],
            "type": "decision",
            "status": "rco_pass",
            "task_id": other_task,
        }
    ]


def test_other_task_self_rco_pass_is_not_reported_as_mismatch() -> None:
    other_task = "codex-lead-1/promotion-canonical-consensus-regressions-20260607"
    events = [
        _rco_event(
            ts="2026-06-07T18:10:00Z",
            agent="claude-rco-2",
            status="rco_pass",
            type_="decision",
            message=f"RCO_PASS at exact head {HEAD}",
            task_id=other_task,
        ),
    ]

    result = check_rco_pass_present(
        events=events,
        task_id=TASK,
        head=HEAD,
        author_agent="claude-rco-2",
    )

    assert result["ok"] is False
    assert result["has_task_id_mismatch_rco_pass_at_head"] is False
    assert result["task_id_mismatch_rco_events"] == []


def test_wrong_status_not_pass() -> None:
    events = [
        _rco_event(
            ts="2026-06-03T10:00:00Z",
            status="rco_pass_pending_ci",  # not the strict {rco_pass}
            type_="decision",
            message=f"pass at {HEAD}",
        ),
    ]
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is False
    assert result["has_qualifying_rco_pass_at_head"] is False


# --- CLI tests (subprocess, exit codes, output) ---------------------------


def test_cli_exit_0_when_pass_at_head_present(tmp_path: Path) -> None:
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                status="rco_pass",
                type_="decision",
                message=f"RCO_PASS present at exact head {HEAD}",
            ),
        ],
    )
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--rco-agent",
            "claude-rco-1",
            "--author-agent",
            AUTHOR,
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, f"stderr={res.stderr} stdout={res.stdout}"
    assert "RCO_PASS present at exact head" in res.stdout


def test_cli_accepts_utf8_bom_events_file(tmp_path: Path) -> None:
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                status="rco_pass",
                type_="decision",
                message=f"RCO_PASS present at exact head {HEAD}",
            ),
        ],
    )
    events_path.write_bytes(b"\xef\xbb\xbf" + events_path.read_bytes())

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--rco-agent",
            "claude-rco-1",
            "--author-agent",
            AUTHOR,
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )

    assert res.returncode == 0, f"stderr={res.stderr} stdout={res.stdout}"
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["decision"] == "rco_pass_present"


def test_cli_default_events_uses_runtime_bridge_root_env_from_other_cwd(
    tmp_path: Path,
) -> None:
    events_path = _seed_events(
        tmp_path / "runtime",
        [
            _rco_event(
                status="rco_pass",
                type_="decision",
                message=f"RCO_PASS present at exact head {HEAD}",
            ),
        ],
    )
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    env = os.environ.copy()
    env["AGENT_BRIDGE_RUNTIME_ROOT"] = str(events_path.parent.parent)
    env.pop("AGENT_BRIDGE_ROOT", None)

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--rco-agent",
            "claude-rco-1",
            "--author-agent",
            AUTHOR,
            "--json",
        ],
        cwd=str(other_cwd),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert res.returncode == 0, f"stderr={res.stderr} stdout={res.stdout}"
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["decision"] == "rco_pass_present"


def test_cli_refuse_on_no_pass_silence(tmp_path: Path) -> None:
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(status="rco_requested", type_="handoff", message="request"),
        ],
    )
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--author-agent",
            AUTHOR,
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0
    assert "REFUSED" in (res.stderr or "") or "REFUSED" in (res.stdout or "")


def test_cli_refuse_on_stale_head(tmp_path: Path) -> None:
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                status="rco_pass",
                type_="decision",
                message=f"pass at old head {OTHER_HEAD}",
            ),
        ],
    )
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--author-agent",
            AUTHOR,
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0
    payload = json.loads(res.stdout)
    assert payload["has_qualifying_rco_pass_at_head"] is False
    assert payload["has_stale_rco_pass_at_other_head"] is True
    assert payload["latest_stale_rco_pass_event"]["referenced_heads"] == [OTHER_HEAD]
    assert payload["rco_reemit_guidance"]["reason"] == "stale_rco_pass_head"
    assert payload["rco_reemit_guidance"]["stale_heads"] == [OTHER_HEAD]
    for key in CLAIM_GATES:
        assert payload[key] is False


def test_cli_json_accepts_author_task_slash_alias_pass(
    tmp_path: Path,
) -> None:
    target_task = "codex-lead-1-promotion-canonical-consensus-regressions-20260607"
    slash_task = "codex-lead-1/promotion-canonical-consensus-regressions-20260607"
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                agent="claude-rco-2",
                status="rco_pass",
                type_="decision",
                message=f"RCO_PASS present at exact head {HEAD}",
                task_id=slash_task,
            ),
        ],
    )

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            target_task,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--author-agent",
            AUTHOR,
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )

    assert res.returncode == 0, f"stderr={res.stderr} stdout={res.stdout}"
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["decision"] == "rco_pass_present"
    assert payload["has_qualifying_rco_pass_at_head"] is True
    assert payload["has_task_id_mismatch_rco_pass_at_head"] is False
    assert payload["rco_reemit_guidance"] is None
    assert payload["task_id_aliases"] == [slash_task]
    assert payload["rco_pass_event"]["task_id"] == slash_task
    assert payload["accepted_task_id_alias_rco_events"][0]["agent"] == "claude-rco-2"


def test_cli_refuse_reports_other_task_mismatch_to_stderr(tmp_path: Path) -> None:
    target_task = "codex-lead-1-promotion-canonical-consensus-regressions-20260607"
    unrelated_task = "codex-tools-1/promotion-canonical-consensus-regressions-20260607"
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                agent="claude-rco-2",
                status="rco_pass",
                type_="decision",
                message=f"RCO_PASS present at exact head {HEAD}",
                task_id=unrelated_task,
            ),
        ],
    )

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            target_task,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--author-agent",
            AUTHOR,
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )

    assert res.returncode != 0
    assert "task-id mismatch pass candidate" in res.stderr
    assert unrelated_task in res.stderr
    assert (
        "re-emit RCO_PASS on accepted task_id: "
        "codex-lead-1-promotion-canonical-consensus-regressions-20260607"
    ) in res.stderr


def test_cli_json_reports_rco_reemit_guidance_for_task_mismatch(
    tmp_path: Path,
) -> None:
    target_task = "codex-lead-1-promotion-canonical-consensus-regressions-20260607"
    unrelated_task = "codex-tools-1/promotion-canonical-consensus-regressions-20260607"
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                agent="claude-rco-2",
                status="rco_pass",
                type_="decision",
                message=f"RCO_PASS present at exact head {HEAD}",
                task_id=unrelated_task,
            ),
        ],
    )

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            target_task,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--author-agent",
            AUTHOR,
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )

    assert res.returncode != 0
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["has_task_id_mismatch_rco_pass_at_head"] is True
    assert payload["rco_reemit_guidance"] == {
        "required": True,
        "reason": "task_id_mismatch_rco_pass_at_head",
        "preferred_task_id": target_task,
        "accepted_task_ids": [
            target_task,
            "codex-lead-1/promotion-canonical-consensus-regressions-20260607",
        ],
        "rejected_task_ids": [unrelated_task],
        "head": HEAD,
        "target_rco_agents": ["claude-rco-1", "claude-rco-2", "claude-rco-3"],
        "legacy_request_status": "rco_requested",
    }


def test_cli_refuse_on_changes_requested_after_pass(tmp_path: Path) -> None:
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                ts="2026-06-03T10:00Z",
                status="rco_pass",
                type_="decision",
                message=f"pass {HEAD}",
            ),
            _rco_event(
                ts="2026-06-03T10:05Z",
                status="changes_requested",
                type_="decision",
                message="veto",
            ),
        ],
    )
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--author-agent",
            AUTHOR,
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0
    payload = json.loads(res.stdout)
    assert payload["decision"] == "vetoed_after_pass"
    assert payload["ok"] is False


def test_cli_exit_0_on_pass_present_no_later_veto(tmp_path: Path) -> None:
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                status="rco_pass",
                type_="decision",
                message=f"good at {HEAD}",
            ),
        ],
    )
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--author-agent",
            AUTHOR,
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0


def test_cli_wrong_rco_agent_not_counted(tmp_path: Path) -> None:
    events_path = _seed_events(
        tmp_path,
        [
            _rco_event(
                agent="someone-else",
                status="rco_pass",
                type_="decision",
                message=f"pass {HEAD}",
            ),
        ],
    )
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--events",
            str(events_path),
            "--rco-agent",
            "claude-rco-1",
            "--author-agent",
            AUTHOR,
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0
    payload = json.loads(res.stdout)
    assert payload["has_qualifying_rco_pass_at_head"] is False


def test_cli_missing_events_file_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / ".agent-bridge" / "shared" / "events.jsonl"
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            HEAD,
            "--events",
            str(missing),
            "--author-agent",
            AUTHOR,
            "--json",
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode != 0
    # may be 3 or 2; must not be 0
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["claim_gate_satisfied"] is False


def test_cli_invalid_head_rejected(tmp_path: Path) -> None:
    events_path = _seed_events(tmp_path, [])
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--task-id",
            TASK,
            "--head",
            "not-a-40-char-sha",
            "--events",
            str(events_path),
            "--author-agent",
            AUTHOR,
        ],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 2
    assert "40-char" in (res.stderr or "")


CLAIM_GATES = (
    "claim_gate_satisfied",
    "claim_safe",
    "literal_future_claim_safe",
    "controls_present",
    "runtime_authority_granted",
    "external_writes_applied",
    "required_runtime_evidence_present",
)


# Cause-B C1/C2 (operator directive 2026-10-04): the same RCO's later
# decision/review that negates, withholds or vetoes supersedes its pass here
# too, and a negated pass never counts as approval-shaped.
@pytest.mark.parametrize(
    "status",
    [
        "rco_pass_withheld",
        "not_approved",
        "rco_pass_retracted_ci_failure_confirmed",
        "hold",
        "veto_maintained_current_disposition",
        "do_not_merge",
        "veto_not_retracted",
        "veto_retracted_nonce_witness_dual_complete",
        "rco_pass_not_withheld",
    ],
)
def test_rco_withholding_decision_after_own_pass_refuses(status: str) -> None:
    events = [
        _rco_event(
            ts="2026-10-04T12:00:00Z",
            status="rco_pass",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(ts="2026-10-04T12:01:00Z", status=status),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["blocking_rco_agents"] == ["claude-rco-1"]


def test_vetoing_rco_negated_pass_cannot_ride_other_rco_pass() -> None:
    events = [
        _rco_event(ts="2026-10-04T12:00:00Z", type_="finding", status="hold"),
        _rco_event(
            ts="2026-10-04T12:01:00Z",
            agent="claude-rco-2",
            status="rco_pass",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(ts="2026-10-04T12:02:00Z", status="rco_pass_withheld"),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"
    assert result["blocking_rco_agents"] == ["claude-rco-1"]


def test_negated_pass_finding_after_pass_is_a_veto() -> None:
    events = [
        _rco_event(
            ts="2026-10-04T12:00:00Z",
            status="rco_pass",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(ts="2026-10-04T12:01:00Z", type_="finding", status="rco_pass_withheld"),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is False
    assert result["decision"] == "vetoed_after_pass"


def test_exact_clear_after_pass_keeps_pass() -> None:
    events = [
        _rco_event(
            ts="2026-10-04T12:00:00Z",
            status="rco_pass",
            message=f"RCO_PASS at exact head {HEAD}.",
        ),
        _rco_event(
            ts="2026-10-04T12:01:00Z",
            status="changes_requested_retracted",
        ),
    ]

    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"


# Cause-B sequence and neutral-record controls (operator T2, 2026-10-04). In
# the exact-head RCO slot a clear does not re-issue approval: after the same
# RCO's block, only a fresh exact-head rco_pass from that RCO counts again.
CAUSE_B_RCO_PAIRS = [
    ("claude-rco-1", "claude-rco-2"),
    ("claude-rco-2", "claude-rco-1"),
]
CAUSE_B_NEUTRAL_RECORD_STATUSES = [
    "autonomous_merge_receipt",
    "merged_operator_authorized",
    "operator_authorized",
    "rco_closed_postmerge",
]


def _cause_b_pass(agent: str, ts: str, head: str = HEAD) -> dict:
    return _rco_event(
        ts=ts, agent=agent, status="rco_pass", message=f"RCO_PASS at exact head {head}."
    )


@pytest.mark.parametrize("agent,other", CAUSE_B_RCO_PAIRS)
@pytest.mark.parametrize(
    "block_type,block_status",
    [("finding", "hold"), ("decision", "hold"), ("rco_review", "rco_pass_withheld")],
)
def test_rco_slot_clear_after_block_needs_fresh_exact_pass(
    agent: str, other: str, block_type: str, block_status: str
) -> None:
    passed = _cause_b_pass(agent, "2026-10-04T12:00:00Z")
    blocked = _rco_event(
        ts="2026-10-04T12:01:00Z", agent=agent, type_=block_type, status=block_status
    )
    for clear_type in ["decision", "rco_review"]:
        cleared = _rco_event(
            ts="2026-10-04T12:02:00Z",
            agent=agent,
            type_=clear_type,
            status="changes_requested_retracted",
        )
        result = check_rco_pass_present(
            events=[passed, blocked, cleared], task_id=TASK, head=HEAD
        )

        assert result["ok"] is False, clear_type
        assert result["decision"] == "vetoed_after_pass", clear_type
        assert result["blocking_rco_agents"] == [agent], clear_type

    # A fresh pass that is not the same verified RCO at the exact head does not
    # count again either.
    wrong_uuid = _cause_b_pass(agent, "2026-10-04T12:03:00Z") | {
        "agent_uuid": AGENT_UUIDS[other]
    }
    for name, attempt in {
        "wrong_head": _cause_b_pass(agent, "2026-10-04T12:03:00Z", head=OTHER_HEAD),
        "other_rco": _cause_b_pass(other, "2026-10-04T12:03:00Z"),
        "wrong_uuid": wrong_uuid,
    }.items():
        result = check_rco_pass_present(
            events=[passed, blocked, cleared, attempt], task_id=TASK, head=HEAD
        )

        assert result["ok"] is False, name
        assert agent in result["blocking_rco_agents"], name

    fresh = _cause_b_pass(agent, "2026-10-04T12:03:00Z")
    result = check_rco_pass_present(
        events=[passed, blocked, cleared, fresh], task_id=TASK, head=HEAD
    )

    assert result["ok"] is True
    assert result["decision"] == "rco_pass_present"
    assert result["satisfying_rco_agent"] == agent


@pytest.mark.parametrize("agent", ["claude-rco-1", "claude-rco-2"])
@pytest.mark.parametrize("event_type", ["decision", "rco_review"])
@pytest.mark.parametrize("status", CAUSE_B_NEUTRAL_RECORD_STATUSES)
def test_rco_slot_neutral_record_neither_blocks_nor_clears(
    agent: str, event_type: str, status: str
) -> None:
    passed = _cause_b_pass(agent, "2026-10-04T12:01:00Z")
    blocked = _rco_event(
        ts="2026-10-04T12:02:00Z", agent=agent, type_="decision", status="hold"
    )

    def neutral(ts: str) -> dict:
        return _rco_event(ts=ts, agent=agent, type_=event_type, status=status)

    for position, events, expect_ok in [
        ("before_pass", [neutral("2026-10-04T12:00:00Z"), passed], True),
        ("after_pass", [passed, neutral("2026-10-04T12:03:00Z")], True),
        ("before_block", [passed, neutral("2026-10-04T12:01:30Z"), blocked], False),
        ("after_block", [passed, blocked, neutral("2026-10-04T12:03:00Z")], False),
    ]:
        result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)

        assert result["ok"] is expect_ok, position
        if expect_ok:
            assert result["satisfying_rco_agent"] == agent, position
        else:
            assert result["decision"] == "vetoed_after_pass", position
            assert result["blocking_rco_agents"] == [agent], position

@pytest.mark.parametrize("case", [
    "chronological", "delayed", "duplicate", "tie", "bad_pass", "missing_pass",
    "bad_veto", "other_reviewer", "other_head", "withdrawal", "split_replay",
    "older_veto_replayed", "offset_tie", "conflicting_heads", "future",
])
def test_vote_order_both_gates(case):
    from tools.check_bridge_changes_requested import check_bridge_clear_to_merge

    def vote(at, status="rco_pass", agent="claude-rco-1", head=HEAD):
        return _rco_event(ts=at, status=status, agent=agent,
                          payload={"exact_head": head, "head": head})

    early = vote("2026-06-03T10:00:00Z")
    veto = vote("2026-06-03T10:05:00Z", "changes_requested")
    late = vote("2026-06-03T10:10:00Z")
    late["payload"]["withdraws_veto_ts_utc"] = veto["ts_utc"]
    cases = {
        "chronological": [early, veto],
        "delayed": [veto, early],
        "duplicate": [early, veto, dict(early)],
        "tie": [veto, vote(veto["ts_utc"])],
        "bad_pass": [veto, vote("bad")],
        "missing_pass": [veto, {k: v for k, v in late.items() if k != "ts_utc"}],
        "bad_veto": [dict(veto, ts_utc="bad"), late],
        "other_reviewer": [veto, vote(late["ts_utc"], agent="claude-rco-2")],
        "other_head": [veto, vote(late["ts_utc"], head=OTHER_HEAD)],
        "withdrawal": [veto, late],
        "split_replay": [veto] + [dict(early)],
        "older_veto_replayed": [veto, dict(veto, ts_utc="2026-06-03T09:00:00Z"), early],
        "offset_tie": [veto, vote("2026-06-03T12:05:00+02:00")],
        "conflicting_heads": [veto, dict(late, payload={"head": OTHER_HEAD, "exact_head": HEAD})],
        "future": [veto, vote("2099-06-03T10:10:00Z")],
    }
    events = cases[case]
    expected = case == "withdrawal"
    assert check_bridge_clear_to_merge(
        events=events, task_id=TASK, merging_agent="codex-lead-1",
    )["clear_to_merge"] is expected
    assert check_rco_pass_present(events=events, task_id=TASK, head=HEAD)["ok"] is expected


@pytest.mark.parametrize("withdrawal", ["valid", "stale", "forged", "missing"])
def test_historical_withdrawal_survives_head_change(withdrawal):
    from tools.idle_consensus_auto_merge import verify_bridge_consensus

    veto = _rco_event(ts="2026-06-03T10:00:00Z", status="changes_requested",
                      payload={"exact_head": OTHER_HEAD})
    prior = _rco_event(ts="2026-06-03T10:05:00Z", payload={"exact_head": OTHER_HEAD})
    current = _rco_event(ts="2026-06-03T10:10:00Z", agent="claude-rco-2",
                         payload={"exact_head": HEAD}, message=HEAD)
    if withdrawal == "stale":
        prior["ts_utc"] = veto["ts_utc"]
    if withdrawal == "forged":
        prior["agent_uuid"] = AGENT_UUIDS["claude-rco-2"]
    events = [veto] + ([] if withdrawal == "missing" else [prior])
    assert not check_rco_pass_present(events=events, task_id=TASK, head=HEAD)["ok"]
    events.append(current)
    expected = withdrawal == "valid"
    assert check_rco_pass_present(events=events, task_id=TASK, head=HEAD)["ok"] is expected
    tools = _rco_event(agent="codex-tools-1", status="build_consensus_pass",
                       payload={"head": HEAD}, message=HEAD)
    assert verify_bridge_consensus(events=[tools, *events], task_id=TASK, head_sha=HEAD,
                                   author_agent="codex-lead-1")["ok"] is expected

@pytest.mark.parametrize("kind", ["repair", "multiple_prose", "third", "invalid", "late"])
def test_review_of_repaired_head(kind):
    from tools.check_bridge_changes_requested import check_bridge_clear_to_merge
    from tools.idle_consensus_auto_merge import verify_bridge_consensus

    veto = _rco_event(ts="2026-06-03T10:00:00Z", status="changes_requested",
                      payload={"exact_head": OTHER_HEAD}, message=OTHER_HEAD)
    if kind == "multiple_prose":
        veto.update(payload={}, message=f"head {OTHER_HEAD} base {'c'*40}")
    if kind == "invalid":
        veto.update(payload={"head": OTHER_HEAD, "exact_head": HEAD})
    reviewed = "c"*40 if kind == "third" else HEAD
    positive = _rco_event(ts="2026-06-03T10:05:00Z", payload={"exact_head": reviewed},
                          message=reviewed)
    if kind == "late":
        positive["ts_utc"] = "2026-06-03T09:50:00Z"
    other = _rco_event(agent="claude-rco-2", ts="2026-06-03T10:06:00Z",
                       payload={"exact_head": HEAD}, message=HEAD)
    tools = _rco_event(agent="codex-tools-1", status="build_consensus_pass",
                       payload={"head": HEAD}, message=HEAD)
    events = [tools, veto, positive, other]
    expected = kind in {"repair", "multiple_prose"}
    assert check_rco_pass_present(events=events, task_id=TASK, head=HEAD)["ok"] is expected
    assert verify_bridge_consensus(events=events, task_id=TASK, head_sha=HEAD,
                                   author_agent="codex-lead-1")["ok"] is expected
    assert check_bridge_clear_to_merge(events=events, task_id=TASK, head=HEAD,
                                       merging_agent="codex-lead-1")["clear_to_merge"] is expected


@pytest.mark.parametrize("kind", ["valid", "stale", "forged", "wrong", "alone", "chatter", "history"])
def test_author_can_retract_but_never_supply_own_vote(kind):
    author = "claude-rco-1"
    veto = _rco_event(status="changes_requested", payload={"head": HEAD})
    clear = _rco_event(status="changes_requested_retracted", ts="2026-06-03T12:05:00Z",
                       payload={"head": OTHER_HEAD if kind == "wrong" else HEAD})
    if kind == "history":
        veto["payload"]["head"] = clear["payload"]["head"] = OTHER_HEAD
    if kind == "stale":
        clear["ts_utc"] = veto["ts_utc"]
    if kind == "forged":
        clear["agent_uuid"] = AGENT_UUIDS["claude-rco-2"]
    if kind == "chatter":
        clear["type"] = "message"
    events = [veto, clear]
    if kind != "alone":
        events.append(_rco_event(agent="claude-rco-2", payload={"exact_head": HEAD}))
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD, author_agent=author)
    assert result["ok"] is (kind in {"valid", "history"})


def test_repaired_then_retracted_second_veto():
    from tools.idle_consensus_auto_merge import verify_bridge_consensus

    def event(i, status, head=HEAD, agent="claude-rco-1"):
        return _rco_event(agent=agent, status=status, ts=f"2026-06-03T10:00:0{i}Z",
                          payload={"exact_head": head}, message=head)

    events = [event(1, "changes_requested", OTHER_HEAD), event(2, "rco_pass"),
              event(3, "changes_requested"), event(4, "changes_requested_retracted"),
              event(5, "rco_pass", agent="claude-rco-2"),
              event(6, "build_consensus_pass", agent="codex-tools-1")]
    result = verify_bridge_consensus(events=events, task_id=TASK, head_sha=HEAD,
                                     author_agent="codex-lead-1")
    assert result["ok"], result["reasons"]


@pytest.mark.parametrize("kind", ["valid", "stale", "forged", "wrong", "alone", "chatter"])
def test_non_author_withdrawal_is_not_approval(kind):
    veto = _rco_event(status="changes_requested", payload={"head": OTHER_HEAD})
    clear = _rco_event(status="changes_requested_retracted", ts="2026-06-03T12:05:00Z",
                       payload={"head": HEAD if kind == "wrong" else OTHER_HEAD})
    if kind == "stale":
        clear["ts_utc"] = veto["ts_utc"]
    if kind == "forged":
        clear["agent_uuid"] = AGENT_UUIDS["claude-rco-2"]
    if kind == "chatter":
        clear["type"] = "message"
    events = [veto, clear]
    if kind != "alone":
        events.append(_rco_event(agent="claude-rco-2", payload={"exact_head": HEAD}))
    result = check_rco_pass_present(events=events, task_id=TASK, head=HEAD)
    assert result["ok"] is (kind == "valid")


@pytest.mark.parametrize("binding", [None, HEAD, OTHER_HEAD])
def test_headless_veto_needs_task_or_current_withdrawal(binding):
    events = [
        _rco_event(status="changes_requested"),
        _rco_event(status="changes_requested_retracted", ts="2026-06-03T12:05:00Z",
                   payload={"head": binding} if binding else {}),
        _rco_event(agent="claude-rco-2", payload={"exact_head": HEAD}),
    ]
    assert check_rco_pass_present(events=events, task_id=TASK, head=HEAD)["ok"] is (binding != OTHER_HEAD)
