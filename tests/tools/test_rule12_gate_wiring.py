# SPDX-License-Identifier: BUSL-1.1
"""Rule 12 opt-in wiring of the merge gate, receipt writer and merge executor.

The default ``review_policy`` stays the Rule 9a verifier. ``rule12`` swaps in
tools/bridge_rule12_review_eligibility.py over identity-bound evidence with an
explicit UTC clock. Without the separate ``grok_fallback`` switch (these tests)
no Grok consultation is read, so Grok never fills a slot; the switch is covered
in tests/tools/test_rule12_grok_gate_wiring.py.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest
from test_bridge_consensus_approver import private_queue as private_queue
from test_bridge_rco_enrollment import install_synthetic_enrollment

from waggledance.core.magma.canonical import sha256_digest

from tools.bridge_pr_author import github_pr_git_identity_evidence
from tools.check_standing_consensus_sign_class import classify_ab
from tools.idle_consensus_auto_merge import (
    REVIEW_POLICY_LEGACY,
    REVIEW_POLICY_RULE12,
    AutoMergeGateError,
    evaluate_auto_merge_gate,
)
import tools.merge_with_bridge_receipt as merge_tool
from tools.verify_magma_receipt import verify_manifest
from tools.write_bridge_consensus_merge_receipt import (
    BridgeConsensusMergeReceiptError,
    build_parser as receipt_build_parser,
    write_bridge_consensus_merge_receipt,
)

HEAD = "1234567890abcdef1234567890abcdef12345678"
OTHER_HEAD = "0123456789abcdef0123456789abcdef01234567"
BASE = "abcdef1234567890abcdef1234567890abcdef12"
TASK = "fable-5/rule12-wiring-fixture"
NOW = datetime(2026, 6, 7, 18, 0, tzinfo=timezone.utc)
DATE = "2026-06-07"
AGENT_UUIDS = {
    "claude-rco-1": "2b2f6ff9-06c2-4ec8-b526-f10071ce7103",
    "claude-rco-2": "76739997-0058-41a2-8514-78ff295537aa",
    "codex-lead-1": "d3c9d1d1-96a9-4eb8-a8e2-6f05f9d1a101",
    "codex-tools-1": "7a8af68d-20bc-4598-9953-23c5dd98b102",
    "fable-5": "f8b1e5c0-3d2a-4e6b-9c1f-7a0d5e2b4c80",
}


def _identity_fields(*commit_authors: dict) -> dict:
    material = github_pr_git_identity_evidence(
        {
            "author": {"login": "Ahkeratmehilaiset", "name": "", "email": ""},
            "commits": [{"oid": HEAD, "authors": list(commit_authors)}],
        },
        expected_head_sha=HEAD,
    )
    identities = material.pop("identities")
    return {"git_identities": identities, "git_identity_evidence": material}


def _agent_commit_author(agent: str) -> dict:
    return {"name": agent, "email": f"{agent}@users.noreply.github.com", "login": ""}


def _status(author: str = "fable-5", **overrides) -> dict:
    status = {
        "pr_number": 477,
        "head_sha": HEAD,
        "head_ref": TASK,
        "base_sha": BASE,
        "base_ref": "main",
        "base_tip_sha": BASE,
        "title": "Rule 12 wiring fixture",
        "mergeable": "clean",
        "state": "OPEN",
        "is_draft": False,
        "updated_at": "2026-06-07T17:00:00Z",
        "author_agent": author,
        "operator_approved": False,
        "receipt_verified": True,
        "changed_paths": ["tools/idle_daily_summary.py"],
        "diff_text": "+ def helper():\n+     return 1\n",
        "checks": [
            {"name": "unified", "state": "success", "status": "", "conclusion": ""},
        ],
        **_identity_fields(_agent_commit_author(author)),
    }
    status.update(overrides)
    return status


def _event(agent: str, type_: str, status: str, ts: str, *, head: str | None = HEAD,
           task_id: str = TASK, uuid: str | None = None) -> dict:
    event = {
        "ts_utc": ts,
        "agent": agent,
        "type": type_,
        "status": status,
        "task_id": task_id,
        "message": f"{status} exact head {head}" if head is not None else "",
        "payload": {"pr": 477, "head": head, "base": BASE} if head is not None else {"pr": 477},
    }
    event["agent_uuid"] = AGENT_UUIDS.get(agent, "") if uuid is None else uuid
    return event


def _claim(agent: str = "fable-5") -> dict:
    event = _event(agent, "claim", "active", "2026-06-07T16:00:00Z", head=None)
    event["payload"] = {}
    event["write_scope"] = ["*"]
    return event


def _rule12_events(author: str = "fable-5") -> list[dict]:
    """Claude-authored: one GPT approval plus both recognized RCO passes."""
    return [
        _claim(author),
        _event("codex-lead-1", "decision", "build_consensus_pass", "2026-06-07T17:10:00Z"),
        _event("claude-rco-1", "decision", "rco_pass", "2026-06-07T17:20:00Z"),
        _event("claude-rco-2", "decision", "rco_pass", "2026-06-07T17:25:00Z"),
    ]


def _events_path(tmp_path: Path, events: list[dict]) -> Path:
    path = tmp_path / "events.jsonl"
    path.write_text(
        "\n".join(json.dumps(event, sort_keys=True) for event in events),
        encoding="utf-8",
    )
    return path


def _gate(tmp_path: Path, events: list[dict] | None = None, **overrides) -> dict:
    kwargs = dict(
        pr_status=_status(),
        expected_head=HEAD,
        expected_base_sha=BASE,
        consensus_proposal_id=TASK,
        receipt_bundle_path="docs/receipts/manifest.json",
        events_path=_events_path(tmp_path, _rule12_events() if events is None else events),
        bridge_task_id=TASK,
        utc_date=DATE,
        require_bridge_consensus=True,
        review_policy=REVIEW_POLICY_RULE12,
        now_utc=NOW,
    )
    kwargs.update(overrides)
    return evaluate_auto_merge_gate(**kwargs)


def test_rule12_conversion_keeps_the_actually_enrolled_pass_not_a_later_forgery(tmp_path, monkeypatch):
    proof = install_synthetic_enrollment(tmp_path, monkeypatch, provisioned=True)
    valid = _event("claude-rco-3", "decision", "rco_pass", "2026-06-07T17:25:00Z", uuid=proof["agent_uuid"])
    valid.update({key: proof[key] for key in ("session_id", "run_id")})
    valid["payload"].update(proof["payload"])
    forged = json.loads(json.dumps(valid))
    forged["ts_utc"] = "2026-06-07T17:29:00Z"
    forged["payload"]["execution_evidence"]["native_conversation_id"] = "99999999-2222-4333-8444-555555555555"
    events = [e for e in _rule12_events() if e["agent"] != "claude-rco-2"] + [valid, forged]
    result = _gate(tmp_path, events)["bridge_consensus"]
    assert result["ok"] is True, result["reasons"]
    third = result["identities"]["rco"]["by_agent"]["claude-rco-3"]
    assert third["enrollment_event"]["payload"]["execution_evidence"] == proof["payload"]["execution_evidence"]
    ref = next(row for row in result["rco_pass_refs"] if row["agent"] == "claude-rco-3")
    assert ref["ts_utc"] == valid["ts_utc"]


# --- default stays legacy --------------------------------------------------
def test_default_policy_is_legacy_and_needs_both_build_slots(tmp_path: Path) -> None:
    report = _gate(tmp_path, review_policy=REVIEW_POLICY_LEGACY, now_utc=None)
    assert report["review_policy"] == REVIEW_POLICY_LEGACY
    assert report["ok"] is False
    assert "review_policy" not in report["bridge_consensus"]
    assert any("build_tools" in reason for reason in report["reasons"])


def test_omitted_policy_equals_explicit_legacy(tmp_path: Path) -> None:
    kwargs = dict(
        pr_status=_status(),
        expected_head=HEAD,
        expected_base_sha=BASE,
        consensus_proposal_id=TASK,
        receipt_bundle_path="docs/receipts/manifest.json",
        events_path=_events_path(tmp_path, _rule12_events()),
        bridge_task_id=TASK,
        utc_date=DATE,
        require_bridge_consensus=True,
    )
    omitted = evaluate_auto_merge_gate(**kwargs)
    explicit = evaluate_auto_merge_gate(**kwargs, review_policy=REVIEW_POLICY_LEGACY)
    assert omitted == explicit


# --- rule12 satisfied ------------------------------------------------------
@pytest.mark.usefixtures("private_queue")
def test_rule12_one_opposite_family_plus_every_rco_is_ready(tmp_path: Path) -> None:
    report = _gate(tmp_path)
    assert report["decision"] == "auto_merge_plan_ready", report["reasons"]
    consensus = report["bridge_consensus"]
    assert consensus["review_policy"] == REVIEW_POLICY_RULE12
    assert consensus["decision"] == "rule12_best_available_consensus"
    assert consensus["rule12"]["decision"] == "satisfied"
    assert consensus["now_utc"] == "2026-06-07T18:00:00Z"
    assert consensus["contributors"] == [{"agent": "fable-5", "role": "author"}]
    assert consensus["identities"]["opposite_family"]["holders"] == ["codex-lead-1"]
    assert consensus["identities"]["build_lead"]["approved"] is True
    assert consensus["identities"]["build_tools"]["approved"] is False
    assert [ref["agent"] for ref in consensus["rco_pass_refs"]] == [
        "claude-rco-1",
        "claude-rco-2",
    ]
    assert consensus["rco_pass_ref"]["agent"] == "claude-rco-1"


@pytest.mark.usefixtures("private_queue")
def test_rule12_tools_alone_also_fills_the_opposite_family_slot(tmp_path: Path) -> None:
    events = _rule12_events()
    events[1] = _event("codex-tools-1", "decision", "build_consensus_pass",
                       "2026-06-07T17:10:00Z")
    report = _gate(tmp_path, events)
    assert report["ok"] is True, report["reasons"]
    assert report["bridge_consensus"]["identities"]["opposite_family"]["holders"] == [
        "codex-tools-1"
    ]


# --- rule12 fail-closed ----------------------------------------------------
def test_rule12_every_present_rco_must_pass(tmp_path: Path) -> None:
    events = [e for e in _rule12_events() if e["agent"] != "claude-rco-2"]
    report = _gate(tmp_path, events)
    assert report["ok"] is False
    assert any("rco slot is pending" in reason for reason in report["reasons"])


def test_rule12_rco_veto_outranks_passes(tmp_path: Path) -> None:
    events = _rule12_events() + [
        _event("claude-rco-2", "finding", "changes_requested", "2026-06-07T17:40:00Z"),
    ]
    report = _gate(tmp_path, events)
    assert report["ok"] is False
    assert report["bridge_consensus"]["blocking_rco_agents"] == ["claude-rco-2"]
    assert report["bridge_consensus"]["rule12"]["decision"] == "blocked"


@pytest.mark.usefixtures("private_queue")
def test_rule12_approval_after_the_clock_does_not_count(tmp_path: Path) -> None:
    events = _rule12_events()
    events[1] = _event("codex-lead-1", "decision", "build_consensus_pass",
                       "2026-06-07T18:30:00Z")
    report = _gate(tmp_path, events)
    assert report["ok"] is False
    assert any("opposite_family slot is pending" in r for r in report["reasons"])
    # The same evidence passes once the clock is past it.
    later = _gate(tmp_path, events, now_utc=NOW + timedelta(hours=1))
    assert later["ok"] is True, later["reasons"]


def test_rule12_ignores_an_approval_with_a_borrowed_uuid(tmp_path: Path) -> None:
    events = _rule12_events()
    events[1] = _event("codex-lead-1", "decision", "build_consensus_pass",
                       "2026-06-07T17:10:00Z", uuid=AGENT_UUIDS["codex-tools-1"])
    report = _gate(tmp_path, events)
    assert report["ok"] is False
    ignored = report["bridge_consensus"]["ignored_identity_mismatch_events"]
    assert [row["agent"] for row in ignored] == ["codex-lead-1"]
    assert ignored[0]["identity_binding_status"] == "mismatch_uuid"


def test_rule12_ignores_an_approval_without_a_uuid(tmp_path: Path) -> None:
    events = _rule12_events()
    events[1] = _event("codex-lead-1", "decision", "build_consensus_pass",
                       "2026-06-07T17:10:00Z", uuid="")
    report = _gate(tmp_path, events)
    assert report["ok"] is False
    ignored = report["bridge_consensus"]["ignored_identity_mismatch_events"]
    assert ignored[0]["identity_binding_status"] == "missing_uuid"


def test_rule12_approval_at_another_head_does_not_count(tmp_path: Path) -> None:
    events = _rule12_events()
    events[1] = _event("codex-lead-1", "decision", "build_consensus_pass",
                       "2026-06-07T17:10:00Z", head=OTHER_HEAD)
    report = _gate(tmp_path, events)
    assert report["ok"] is False


def test_rule12_same_family_approval_does_not_fill_the_slot(tmp_path: Path) -> None:
    # Tools-authored change: Lead is the same family, so a Claude lane is needed.
    task = "codex-tools-1/rule12-wiring-fixture"
    events = [dict(e, task_id=task) for e in _rule12_events(author="codex-tools-1")]
    status = _status(author="codex-tools-1", head_ref=task)
    report = _gate(tmp_path, events, pr_status=status, consensus_proposal_id=task,
                   bridge_task_id=task)
    assert report["author_resolution"]["author_agent"] == "codex-tools-1"
    assert report["ok"] is False
    assert report["bridge_consensus"]["contributors"] == [
        {"agent": "codex-tools-1", "role": "author"}
    ]
    standing = report["bridge_consensus"]["rule12"]["slots"]["opposite_family"]["standing"]
    assert "codex-lead-1" not in standing
    assert any("opposite_family slot" in reason for reason in report["reasons"])


def test_rule12_refuses_unknown_commit_identity(tmp_path: Path) -> None:
    # A commit identity that maps to no registered agent could be any lane, so
    # it cannot prove that a reviewer did not implement the change.
    status = _status(
        **_identity_fields(
            _agent_commit_author("fable-5"),
            {"name": "Jani", "email": "jani@jkhservice.fi", "login": ""},
        )
    )
    report = _gate(tmp_path, pr_status=status)
    assert report["ok"] is False
    unknown = report["bridge_consensus"]["unknown_contributor_identities"]
    assert [row["name"] for row in unknown] == ["Jani"]
    assert any("unknown commit identities" in reason for reason in report["reasons"])


def test_rule12_pr_opener_account_is_not_an_unknown_contributor(tmp_path: Path) -> None:
    report = _gate(tmp_path)
    assert report["bridge_consensus"]["unknown_contributor_identities"] == []


def test_rule12_refuses_when_the_author_is_unresolved(tmp_path: Path) -> None:
    events = [e for e in _rule12_events() if e["type"] != "claim"]
    report = _gate(tmp_path, events)
    assert report["ok"] is False
    assert report["bridge_consensus"]["rule12"] is None
    assert any("resolved PR author" in reason for reason in report["reasons"])



# --- malformed contributor evidence (Grok self-challenge on #1777) ---------
def _review(author_resolution: dict, events: list[dict] | None = None) -> dict:
    from tools.idle_consensus_auto_merge import _evaluate_rule12_review

    return _evaluate_rule12_review(
        events=_rule12_events() if events is None else events,
        events_path=Path("events.jsonl"),
        task_id=TASK,
        head_sha=HEAD,
        author_resolution=author_resolution,
        now=NOW,
    )


@pytest.mark.parametrize("author", [None, 5, "", " fable-5", "None ", ["fable-5"]])
def test_rule12_non_agent_author_value_is_unresolved(author: object) -> None:
    result = _review({"ok": True, "author_agent": author, "unbound_git_identities": []})
    assert result["ok"] is False
    assert result["author_agent"] == ""
    assert result["contributors"] == []
    assert any("resolved PR author" in reason for reason in result["reasons"])


@pytest.mark.parametrize("key", ["recognized_git_agents", "contributor_claim_agents"])
@pytest.mark.parametrize("value", ["claude-rco-1", ["claude-rco-1", 7], [" fable-5"], {"a": 1}])
def test_rule12_malformed_contributor_lists_refuse(key: str, value: object) -> None:
    result = _review(
        {"ok": True, "author_agent": "fable-5", "unbound_git_identities": [], key: value}
    )
    assert result["ok"] is False
    assert result["rule12"] is None
    assert any(f"malformed {key}" in reason for reason in result["reasons"])


@pytest.mark.parametrize("value", ["Jani", [{"source": "commit_author:1:1"}, "Jani"], {"x": 1}])
def test_rule12_malformed_unbound_identities_refuse(value: object) -> None:
    result = _review({"ok": True, "author_agent": "fable-5", "unbound_git_identities": value})
    assert result["ok"] is False
    assert any("malformed unbound_git_identities" in r for r in result["reasons"])


def test_rule12_well_formed_contributor_lists_still_satisfy() -> None:
    result = _review(
        {
            "ok": True,
            "author_agent": "fable-5",
            "recognized_git_agents": ["fable-5"],
            "contributor_claim_agents": [],
            "unbound_git_identities": [{"source": "pr_author", "name": "", "login": "x"}],
        }
    )
    assert result["ok"] is True, result["reasons"]


def test_rule12_keeps_the_legacy_rco_pass_blocker(tmp_path: Path) -> None:
    # No RCO speaks at all: the RCO slot would be "eligible but no pass" and the
    # always-on exact-head RCO_PASS blocker also stays in force under rule12.
    events = [e for e in _rule12_events() if not e["agent"].startswith("claude-rco")]
    report = _gate(tmp_path, events)
    assert report["ok"] is False
    assert "missing exact-head RCO_PASS from recognized non-author RCO" in report["reasons"]


def test_rule12_never_fills_a_slot_with_grok(tmp_path: Path) -> None:
    events = _rule12_events() + [
        _event("grok-scout-1", "decision", "rco_pass", "2026-06-07T17:30:00Z", uuid=""),
        _event("grok-scout-1", "decision", "build_consensus_pass",
               "2026-06-07T17:30:00Z", uuid=""),
    ]
    events = [e for e in events if e["agent"] != "codex-lead-1"]
    report = _gate(tmp_path, events)
    assert report["ok"] is False
    assert report["bridge_consensus"]["rule12"]["grok_fallback"]["filled"] == []


# --- input validation ------------------------------------------------------
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"review_policy": "rule13"}, "review_policy must be one of"),
        ({"review_policy": None}, "review_policy must be one of"),
        ({"now_utc": datetime(2026, 6, 7, 18, 0)}, "timezone-aware"),
        ({"now_utc": "2026-06-07T18:00:00Z"}, "timezone-aware"),
        ({"review_policy": REVIEW_POLICY_LEGACY}, "only read by review_policy=rule12"),
        ({"require_bridge_consensus": False}, "requires require_bridge_consensus"),
        ({"standing_consensus_sign": True}, "standing_consensus_sign is not supported"),
        ({"allow_lead_stall_failover": True}, "lead-stall failover is not supported"),
        ({"apply": True}, "now_utc must be omitted when apply is true"),
        ({"utc_date": "2026-06-08"}, "rate-limit UTC date"),
    ],
)
def test_rule12_invalid_inputs_refuse(tmp_path: Path, overrides: dict, message: str) -> None:
    with pytest.raises(AutoMergeGateError) as excinfo:
        _gate(tmp_path, **overrides)
    assert excinfo.value.report["decision"] == "invalid_input"
    assert any(message in error for error in excinfo.value.report["errors"])


# --- receipt writer --------------------------------------------------------
def test_rule12_receipt_names_the_policy_and_slot_holders(tmp_path: Path) -> None:
    report = write_bridge_consensus_merge_receipt(
        pr_status=_status(),
        events_path=_events_path(tmp_path, _rule12_events()),
        out_dir=tmp_path / "receipt",
        expected_head=HEAD,
        expected_base_sha=BASE,
        consensus_proposal_id=TASK,
        repo="example/repo",
        bridge_task_id=TASK,
        now_utc=NOW,
        review_policy=REVIEW_POLICY_RULE12,
    )
    manifest = Path(report["receipt_bundle_path"])
    assert verify_manifest(manifest)["ok"] is True
    directory = manifest.parent
    payload = json.loads((directory / "payload-001-merge.json").read_text())
    assert payload["review_policy"] == REVIEW_POLICY_RULE12
    assert payload["merge_authority"] == {
        "basis": "rule12_consensus",
        "scope": "merge_only",
        "head_sha": HEAD,
        "base_sha": BASE,
    }
    assert payload["rule12_review"]["now_utc"] == "2026-06-07T18:00:00Z"
    assert payload["rule12_review"]["evaluation"]["decision"] == "satisfied"
    assert [ref["agent"] for ref in payload["rule12_review"]["rco_pass_refs"]] == [
        "claude-rco-1",
        "claude-rco-2",
    ]
    evaluation = json.loads((directory / "evaluation-001-merge.json").read_text())
    receipt = json.loads((directory / "receipt-001-merge.json").read_text())
    # MUTANT_DROP_RCO_PASS_PREDICATE: verified names alone do not bind the verdict.
    assert "rco:pass_present" in evaluation["reason_codes"]
    # MUTANT_EMPTY_RCO_DIGEST: bind the actual two head-bound RCO references.
    assert receipt["rco_decision_digest"] == sha256_digest(
        payload["rule12_review"]["rco_pass_refs"]
    )
    # MUTANT_VERIFIER_AS_SOLVER: provenance names slot holders, not gate machinery.
    assert evaluation["solver_selection"] == [
        "codex-lead-1", "claude-rco-1", "claude-rco-2",
    ]
    bundle_text = "".join(p.read_text() for p in directory.glob("*.json"))
    assert "rule12:best_available_consensus" in bundle_text
    assert "policy:rule12_best_available_consensus_v1" in bundle_text
    assert "bridge_consensus:three_identity_head_bound" not in bundle_text


def test_rule12_receipt_refuses_when_rule12_is_not_satisfied(tmp_path: Path) -> None:
    events = [e for e in _rule12_events() if e["agent"] != "claude-rco-2"]
    with pytest.raises(BridgeConsensusMergeReceiptError) as excinfo:
        write_bridge_consensus_merge_receipt(
            pr_status=_status(),
            events_path=_events_path(tmp_path, events),
            out_dir=tmp_path / "receipt",
            expected_head=HEAD,
            expected_base_sha=BASE,
            consensus_proposal_id=TASK,
            bridge_task_id=TASK,
            now_utc=NOW,
            review_policy=REVIEW_POLICY_RULE12,
        )
    assert excinfo.value.report["decision"] == "merge_plan_not_receipt_eligible"
    assert not (tmp_path / "receipt").exists()


def test_receipt_writer_refuses_unknown_policy(tmp_path: Path) -> None:
    with pytest.raises(BridgeConsensusMergeReceiptError) as excinfo:
        write_bridge_consensus_merge_receipt(
            pr_status=_status(),
            events_path=_events_path(tmp_path, _rule12_events()),
            out_dir=tmp_path / "receipt",
            expected_head=HEAD,
            expected_base_sha=BASE,
            consensus_proposal_id=TASK,
            now_utc=NOW,
            review_policy="rule13",
        )
    assert excinfo.value.report["decision"] == "invalid_input"


def test_receipt_cli_defaults_to_legacy_policy() -> None:
    args = receipt_build_parser().parse_args(
        ["--pr-status-file", "s.json", "--out-dir", "o", "--expected-head", HEAD,
         "--consensus-proposal-id", TASK]
    )
    assert args.review_policy == REVIEW_POLICY_LEGACY


# --- merge executor --------------------------------------------------------
def test_merge_executor_cli_defaults_to_legacy_policy() -> None:
    args = merge_tool.build_parser().parse_args(
        ["477", "--out-dir", "o", "--expected-head", HEAD, "--expected-base-sha", BASE,
         "--consensus-proposal-id", TASK]
    )
    assert args.review_policy == REVIEW_POLICY_LEGACY


def test_merge_executor_refuses_unknown_policy(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="review_policy must be one of"):
        merge_tool.merge_with_bridge_receipt(
            pr_number=477,
            repo="example/repo",
            events_path=tmp_path / "events.jsonl",
            out_dir=tmp_path / "out",
            expected_head=HEAD,
            expected_base_sha=BASE,
            consensus_proposal_id=TASK,
            review_policy="rule13",
        )


def test_merge_executor_passes_the_policy_to_receipt_and_fresh_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, list] = {"receipt": [], "gate": []}

    monkeypatch.setattr(merge_tool, "build_pr_status_snapshot",
                        lambda **_: _status())

    def fake_receipt(**kwargs):
        seen["receipt"].append(kwargs)
        return {"receipt_bundle_path": str(tmp_path / "receipt" / "manifest.json")}

    def fake_gate(**kwargs):
        seen["gate"].append(kwargs)
        return {"ok": False, "reasons": ["stop before merge"]}

    monkeypatch.setattr(merge_tool, "write_bridge_consensus_merge_receipt", fake_receipt)
    monkeypatch.setattr(merge_tool, "evaluate_auto_merge_gate", fake_gate)
    report = merge_tool.merge_with_bridge_receipt(
        pr_number=477,
        repo="example/repo",
        events_path=tmp_path / "events.jsonl",
        out_dir=tmp_path / "out",
        expected_head=HEAD,
        expected_base_sha=BASE,
        consensus_proposal_id=TASK,
        apply=True,
        review_policy=REVIEW_POLICY_RULE12,
        runner=lambda command: None,
    )
    assert report["decision"] == "apply_gate_recheck_failed"
    assert seen["receipt"][0]["review_policy"] == REVIEW_POLICY_RULE12
    assert seen["gate"][0]["review_policy"] == REVIEW_POLICY_RULE12
    # The fresh gate reads the real clock: no injected now_utc under apply.
    assert "now_utc" not in seen["gate"][0]


def test_merge_executor_legacy_passes_no_rule12_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(merge_tool, "build_pr_status_snapshot", lambda **_: _status())
    monkeypatch.setattr(
        merge_tool,
        "write_bridge_consensus_merge_receipt",
        lambda **kwargs: {"receipt_bundle_path": str(tmp_path / "m.json")},
    )

    def fake_gate(**kwargs):
        seen.append(kwargs)
        return {"ok": False, "reasons": ["stop"]}

    monkeypatch.setattr(merge_tool, "evaluate_auto_merge_gate", fake_gate)
    merge_tool.merge_with_bridge_receipt(
        pr_number=477,
        repo="example/repo",
        events_path=tmp_path / "events.jsonl",
        out_dir=tmp_path / "out",
        expected_head=HEAD,
        expected_base_sha=BASE,
        consensus_proposal_id=TASK,
        apply=True,
        runner=lambda command: None,
    )
    assert "review_policy" not in seen[0]
    assert "now_utc" not in seen[0]


# --- governance class ------------------------------------------------------
@pytest.mark.parametrize(
    "path",
    [
        "tools/bridge_rule12_review_eligibility.py",
        "tests/tools/test_bridge_rule12_review_eligibility.py",
        "tests/tools/test_rule12_gate_wiring.py",
    ],
)
def test_rule12_files_are_a_class_for_standing_sign(path: str) -> None:
    assert classify_ab([path])["ab_class"] == "a"


@pytest.mark.parametrize("protected", [
    "tools/verify_path_resolver_adoption.py",
    "tests/test_migrate_to_vector_root.py",
    "tools/runtime_read_path_probe.py",
    "tools/bridge_pr_author.py",
    "tools/pr_status_snapshot.py",
    "tools/bridge_rco_enrollment.py",
    "tools/rule12_grok_ledger_adapter.py",
    "tools/operator_path_exception.py",
    "tools/__init__.py",
    "tools/bridge_chain_source.py",
    "tools/bridge_diff_privacy.py",
    "tools/bridge_named_mutex.py",
    "tools/bridge_next_action.py",
    "tools/bridge_segment_chain.py",
    "tools/idle_check.py",
    "tools/idle_consensus_artifact.py",
    "tools/wd_grok_helper.py",
    "waggledance/core/idle_protocol.py",
    "waggledance/core/magma/evaluation_result.py",
    "waggledance/core/magma/schema_validation.py",
])
def test_rule12_protected_inputs(tmp_path, monkeypatch, protected):
    install_synthetic_enrollment(tmp_path, monkeypatch, provisioned=False)
    status = _status(changed_paths=["tools/idle_daily_summary.py", protected])
    report = _gate(tmp_path, pr_status=status)
    assert not report["ok"]
    assert "path gate failed: denylist hit" in report["reasons"]


@pytest.mark.parametrize("count", [4, 5, 19, 20, 21, 100])
def test_rule12_daily_budget(tmp_path, monkeypatch, count):
    install_synthetic_enrollment(tmp_path, monkeypatch, provisioned=False)
    history = [
        {"ts_utc": DATE + "T10:00:00Z", "type": "done",
         "payload": {"auto_merged": True, "pr_number": i + 1}}
        for i in range(count)
    ]
    report = _gate(tmp_path, history + _rule12_events())
    assert report["ok"], report["reasons"]
    assert report["rate_gate"]["quota_used"] == count
    assert report["rate_gate"]["quota_total"] is None


@pytest.mark.parametrize("stamp,expected", [
    ("2026-06-06T23:30:00-02:00", 1),
    ("2026-06-07T00:30:00+02:00", 0),
    ("2026-06-07T23:30:00-02:00", 0),
    ("2026-06-08T01:10:00+02:00", 1),
    ("2026-06-07T00:00:00Z", 1),
    ("2026-06-07T23:59:59.9999999Z", 1),
])
def test_daily_marker_utc_parity(stamp, expected):
    from tools import idle_consensus_auto_merge, idle_consensus_to_pr

    for module in (idle_consensus_auto_merge, idle_consensus_to_pr):
        for marker in ({"payload": {"auto_merged": True}},
                       {"type": "done", "status": "idle_auto_merge_done"}):
            events = [{"ts_utc": stamp, **marker}, {"type": "message"}]
            assert module._count_daily_auto_merges(events, DATE) == expected
            with pytest.raises(ValueError, match="invalid merge timestamp"):
                module._count_daily_auto_merges([marker], DATE)


@pytest.mark.parametrize("drift", ["receipt", "fresh", "both", "absent", "valid", "clock", "grant"])
def test_executor_binds_rule12_authority(tmp_path, monkeypatch, drift):
    authority = dict(basis="rule12_consensus", scope="merge_only", head_sha=HEAD, base_sha=BASE)
    wrong = dict(authority, base_sha="0" * 40)
    recorded = wrong if drift in ("receipt", "both") else authority
    current = wrong if drift in ("fresh", "both") else authority
    before, after = {}, {}
    if drift in ("clock", "grant"):
        recorded = current = None
        original = {"grant": {"paths": ["ops/x"]}, "observed_at_utc": "2026-06-07T18:00:00Z"}
        updated = dict(original, observed_at_utc="2026-06-07T18:00:01Z")
        if drift == "grant":
            updated["grant"] = {"paths": ["ops/y"]}
        before["operator_path_exception"] = original
        after["operator_path_exception"] = updated
    if drift == "absent":
        recorded = current = None
    monkeypatch.setattr(merge_tool, "build_pr_status_snapshot", lambda **_: _status())
    monkeypatch.setattr(merge_tool, "write_bridge_consensus_merge_receipt", lambda **_: {
        "receipt_bundle_path": str(tmp_path / "manifest.json"),
        "gate_report": {"merge_authority": recorded, **before},
    })
    monkeypatch.setattr(merge_tool, "evaluate_auto_merge_gate", lambda **_: {
        "ok": True, "merge_authority": current, **after,
    })
    commands = []
    report = merge_tool.merge_with_bridge_receipt(
        pr_number=477, repo="example/repo", events_path=tmp_path / "events.jsonl",
        out_dir=tmp_path / "out", expected_head=HEAD, expected_base_sha=BASE,
        consensus_proposal_id=TASK, apply=True, review_policy=REVIEW_POLICY_RULE12,
        runner=commands.append,
    )
    if drift in ("valid", "clock"):
        assert commands and "merge" in commands[0]
    else:
        assert not commands
        assert report["decision"] == "apply_gate_recheck_failed"


def test_rule12_receipt_requires_explicit_base(tmp_path):
    with pytest.raises(BridgeConsensusMergeReceiptError) as error:
        write_bridge_consensus_merge_receipt(
            pr_status=_status(),
            events_path=_events_path(tmp_path, _rule12_events()),
            out_dir=tmp_path / "receipt",
            expected_head=HEAD,
            consensus_proposal_id=TASK,
            repo="example/repo",
            bridge_task_id=TASK,
            now_utc=NOW,
            review_policy=REVIEW_POLICY_RULE12,
        )
    assert error.value.report["decision"] == "invalid_input"
    assert "expected_base_sha" in error.value.report["errors"][0]
    assert not (tmp_path / "receipt").exists()


@pytest.mark.parametrize("protected", [
    "waggledance/core/magma/__init__.py",
    "waggledance/core/magma/confidence_decay.py",
    "schemas/v3_13_0/evaluation_result.v0.json",
    "schemas/v3_13_0/evaluation_result.v1.json",
    "schemas/v3_13_0/magma_receipt.v1.json",
    "tools/migrate_to_vector_root.py",
    "tests/phase10/test_truth_regression.py",
    "tests/conftest.py",
    "tests/tools/test_bridge_pr_author.py",
    "tests/tools/test_idle_consensus_auto_merge.py",
    "tests/tools/test_merge_with_bridge_receipt.py",
    "tests/tools/test_verify_magma_receipt.py",
    "tests/tools/test_write_bridge_consensus_merge_receipt.py",
    "tests/unit/test_idle_consensus_charter.py",
    "tools/merge_with_bridge_receipt/__init__.py",
    "tools/bridge_pr_author/__init__.py",
])
def test_consensus_cannot_modify_its_own_inputs(protected):
    from waggledance.core.idle_consensus_charter import evaluate_paths, load_charter

    assert evaluate_paths(load_charter(), [protected]).reason == "denylist hit"


@pytest.mark.parametrize("stamp", ["2026-06-07", "2026-06-07Z", "2026-06-07T12:15:00",
                                   "2026-06-07X18:00:00Z", "2026-06-07T15:00:00+00:60"])
def test_ambiguous_merge_marker_cannot_free_quota(stamp):
    from tools import idle_consensus_auto_merge, idle_consensus_to_pr

    for module in (idle_consensus_auto_merge, idle_consensus_to_pr):
        for marker in ({"payload": {"auto_merged": True}},
                       {"type": "done", "status": "idle_auto_merge_done"}):
            with pytest.raises(ValueError, match="invalid merge timestamp"):
                module._count_daily_auto_merges([{"ts_utc": stamp, **marker}], DATE)


def test_rule12_import_and_test_support_closure():
    from test_bridge_code_package_closure import REPO_ROOT, _closure
    from waggledance.core.idle_consensus_charter import evaluate_paths, load_charter

    charter = load_charter()
    paths = {
        "tools/merge_with_bridge_receipt.py", "tools/idle_consensus_to_pr.py",
        "tools/check_bridge_changes_requested.py", "tools/check_rco_pass_present.py",
        "tools/operator_path_exception.py",
    }
    while True:
        prior = paths.copy()
        reached, missing = _closure(sorted(paths))
        assert not missing, missing
        paths.update(reached)
        for file in list(paths):
            for parent in Path(file).parents:
                init = parent / "__init__.py"
                if (REPO_ROOT / init).is_file():
                    paths.add(init.as_posix())
        if prior == paths:
            break

    for file in list(paths):
        if file.startswith("tools/"):
            regression = "tests/tools/test_" + Path(file).name
            if (REPO_ROOT / regression).is_file():
                paths.add(regression)
    paths.update({
        "schemas/v3_13_0/policy_surface.v0.json",
        "tests/tools/test_cause_b_rco_finding_blocks_by_type.py",
        "tests/unit/test_charter_gate_policy_denylist.py",
        "tests/tools/test_wd_mind_cache_builder_integration.py",
        "tests/tools/test_wd_mind_content_query_readonly.py",
        "tests/tools/test_wd_reboot_bundle.py",
        "tests/tools/wd_mind_owned_compat.py",
        "tests/tools/test_bridge_code_package_closure.py",
        "tests/tools/test_rule12_pool_rco_fallback.py",
        "tests/tools/test_rule12_grok_gate_wiring.py",
        "tools/bridge_pr_author.cp313-win_amd64.pyd", "tools/bridge_pr_author.so",
        "tools/bridge_pr_author.pyd", "tools/json.py", "tools/json/__init__.py",
    })
    for test in paths.union(charter.file_denylist):
        if test.startswith("tests/") and test.endswith(".py"):
            for parent in Path(test).parents:
                if parent.parts:
                    paths.update((parent / name).as_posix() for name in ("conftest.py", "__init__.py"))
    exposed = sorted(p for p in paths if evaluate_paths(charter, [p]).allowed)
    assert not exposed, ", ".join(exposed)


@pytest.mark.parametrize("path,allowed", [
    ("tools/__pycache__/bridge_pr_author.cpython-313.pyc", False),
    ("tests/tools/pytest.ini", False), ("tests/pytest.ini", False),
    ("tools/queue.json", True), ("tools/profile.md", True), ("tools/trace.txt", True),
    ("tools/yaml.py", False), ("tools/yaml/__init__.py", False),
    ("tools/pydantic.py", False), ("tests/tools/pydantic.py", False),
    ("tools/pytest.py", False), ("tests/pytest.py", False),
    ("tools/jsonschema.py", False), ("tools/jsonschema/__init__.py", False),
    ("tools/vendor/subprocess.py", False), ("tools/vendor/jsonschema/__init__.py", False),
    ("tools/vendor/custom.py", True), ("tools/vendor/subprocess.md", True),
    ("tests/tools/nested/conftest.py", False), ("tests/tools/test_extra.py", True),
    ("tools/argparse.py", False), ("tools/queue.pyd", False),
    ("tests/waggledance/__init__.py", False),
    ("tests/waggledance.py", False),
    ("tests/jsonschema.py", False),
    ("tests/filecmp.py", False), ("tests/tools/hashlib.py", False),
    ("tests/tools/yaml/__init__.py", False), ("tests/tools/queue.pyd", False),
    ("tests/tools/queue.json", True), ("tests/tools/test_filecmp.py", True),
    ("tests/tools.py", False),
    ("tests/tools/pytest.toml", False),
    ("tests/tools/.pytest.toml", False),
    ("tests/tools/tools/__init__.py", False), ("tests/tools/waggledance/__init__.py", False),
    ("tests/tools/test_verify_path_resolver_adoption.py", False),
    ("tests/tools/test_runtime_read_path_probe.py", False),
])
def test_rule12_import_path_boundaries(path, allowed):
    from waggledance.core.idle_consensus_charter import evaluate_paths, load_charter

    assert evaluate_paths(load_charter(), [path]).allowed is allowed


def test_rule12_changed_base_requires_fresh_approvals(tmp_path):
    other = "d" * 40
    report = _gate(tmp_path, pr_status=_status(base_sha=other, base_tip_sha=other),
                   expected_base_sha=other)
    assert not report["ok"] and "merge_authority" not in report


@pytest.mark.parametrize("index", [1, 2, 3])
@pytest.mark.parametrize("binding", [{}, {"base": None}, {"base": BASE, "base_sha": "d" * 40}])
def test_rule12_each_pass_needs_unambiguous_base(tmp_path, index, binding):
    events = _rule12_events()
    events[index]["payload"].pop("base")
    events[index]["payload"].update(binding)
    assert not _gate(tmp_path, events)["ok"]


def test_rule12_base_filter_does_not_hide_veto(tmp_path):
    veto = _event("claude-rco-2", "finding", "changes_requested", "2026-06-07T17:40:00Z")
    veto["payload"].pop("base")
    report = _gate(tmp_path, _rule12_events() + [veto])
    assert report["bridge_consensus"]["blocking_rco_agents"] == ["claude-rco-2"]
    assert "merge_authority" not in report


def test_stale_pass_cannot_clear_own_veto(tmp_path):
    events = _rule12_events()
    veto = _event("claude-rco-2", "finding", "changes_requested", "2026-06-07T17:23:00Z")
    events.insert(-1, veto)
    events[-1]["payload"]["base"] = "d" * 40
    report = _gate(tmp_path, events)
    assert report["bridge_consensus"]["blocking_rco_agents"] == ["claude-rco-2"]
    assert "merge_authority" not in report


@pytest.mark.parametrize("recused", [False, True])
def test_old_pass_still_proves_presence(tmp_path, monkeypatch, recused):
    install_synthetic_enrollment(tmp_path, monkeypatch, provisioned=False)
    events = _rule12_events()
    request = _event("codex-tools-1", "message", "requested", "2026-06-07T16:30:00Z")
    request.update(to="claude-rco-2", request_id="test-absence")
    events.insert(1, request)
    events[-1]["payload"]["base"] = "d" * 40
    if recused:
        events.append(_event("claude-rco-2", "message", "rco_recused", "2026-06-07T17:35:00Z"))
    report = _gate(tmp_path, events)
    slot = report["bridge_consensus"]["rule12"]["slots"]["rco"]
    assert slot["standing"]["claude-rco-2"] == ("conflicting" if recused else "eligible")
    assert slot["required_count"] == 2 and slot["holders"] == ["claude-rco-1"]
    assert not report["ok"] and "merge_authority" not in report


@pytest.mark.parametrize("status", [
    "build_consensus_pass", "no_changes_requested_approved", "changes_requested_withdrawn",
])
def test_stale_peer_approval_does_not_clear_block(tmp_path, status):
    events = _rule12_events()
    events.append(_event("codex-tools-1", "finding", "changes_requested", "2026-06-07T17:31:00Z"))
    events.append(_event("codex-tools-1", "decision", status, "2026-06-07T17:32:00Z"))
    events[-1]["payload"]["base"] = "d" * 40
    report = _gate(tmp_path, events)
    assert any("unresolved peer bridge block" in reason for reason in report["reasons"])
    assert "merge_authority" not in report
    events[-1]["payload"]["base"] = BASE
    assert _gate(tmp_path, events)["ok"]
    events[-1]["payload"].pop("base")
    assert not _gate(tmp_path, events)["ok"]


def test_stale_rco_pass_does_not_fill_receipt(tmp_path):
    events = _rule12_events()
    for event in events[2:]:
        event["payload"]["base"] = "d" * 40
    report = _gate(tmp_path, events)
    assert not report["rco_pass_gate"]["ok"]
    assert not report["ok"] and "merge_authority" not in report


@pytest.mark.parametrize("binding,cleared", [
    ({"base": BASE}, True),
    ({"base_sha": BASE}, True),
    ({"base": "d" * 40}, False),
    ({"base": BASE, "base_sha": "d" * 40}, False),
    ({}, False),
])
def test_rule12_rco_withdrawal_requires_same_base_in_both_scans(tmp_path, binding, cleared):
    events = _rule12_events()
    events[2] = _event("claude-rco-1", "finding", "changes_requested", "2026-06-07T17:11:00Z")
    clear = _event("claude-rco-1", "rco_review", "changes_requested_withdrawn", "2026-06-07T17:19:00Z")
    clear["payload"].pop("base")
    clear["payload"].update(binding)
    events.insert(3, clear)
    report = _gate(tmp_path, events)
    assert report["bridge_peer_gate"]["clear_to_merge"] is cleared
    assert report["rco_pass_gate"]["ok"] is cleared
    # The other RCO passed. A withdrawal still cannot supply the missing approval.
    assert not report["ok"] and "merge_authority" not in report


@pytest.mark.parametrize("with_writer", [False, True])
def test_direct_rule12_apply_refuses_unbound_receipt(tmp_path, private_queue, with_writer):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"merge_authority": {
        "basis": "rule12_consensus", "scope": "merge_only",
        "head_sha": HEAD, "base_sha": "0" * 40,
    }}), encoding="utf-8")

    def unexpected(*args, **kwargs):
        pytest.fail("direct Rule 12 apply attempted I/O")

    with pytest.raises(AutoMergeGateError) as error:
        _gate(tmp_path, now_utc=None, apply=True, runner=unexpected,
              receipt_bundle_path=str(path), artifact_writer=unexpected if with_writer else None)
    assert error.value.report["errors"] == [
        "direct Rule 12 apply requires merge_with_bridge_receipt"
    ]
