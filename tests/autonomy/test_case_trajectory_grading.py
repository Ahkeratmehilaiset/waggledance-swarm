# SPDX-License-Identifier: Apache-2.0
"""P0.2: grading after a verifier rejection, and goal restore on reload.

* A rejected solver attempt (``passed`` present and not ``True``) grades
  BRONZE, never SILVER or GOLD.
* Conflict and hallucination keep QUARANTINE precedence over a rejection.
* A solver with no verification record keeps the SILVER grade.
* ``CaseTrajectory.from_stored_dict`` restores the goal, also through the
  SQLite case store and a fresh store instance.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from waggledance.core.domain.autonomy import (
    CapabilityCategory,
    CapabilityContract,
    CaseTrajectory,
    Goal,
    GoalStatus,
    GoalType,
    QualityGrade,
)

_SOLVER = CapabilityContract("solve.symbolic", CapabilityCategory.SOLVE)
_EXPLAIN = CapabilityContract("explain.llm", CapabilityCategory.EXPLAIN)


def _grade(caps, verifier_result):
    return CaseTrajectory(
        selected_capabilities=list(caps), verifier_result=verifier_result
    ).grade()


# -- grade() ---------------------------------------------------------------


@pytest.mark.parametrize(
    "verifier_result",
    [
        {"passed": False},
        {"passed": False, "confidence": 0.3, "success_criteria_failed": ["value"]},
        {"passed": None},
        {"passed": 1},
        {"passed": "true"},
    ],
)
def test_rejected_solver_attempt_is_bronze(verifier_result):
    assert _grade([_SOLVER], verifier_result) is QualityGrade.BRONZE


def test_verified_solver_is_gold():
    assert _grade([_SOLVER], {"passed": True}) is QualityGrade.GOLD


def test_solver_without_verification_record_stays_silver():
    assert _grade([_SOLVER], {}) is QualityGrade.SILVER


def test_verified_explain_without_solver_stays_silver():
    assert _grade([_EXPLAIN], {"passed": True}) is QualityGrade.SILVER


def test_rejected_explain_without_solver_is_bronze():
    assert _grade([_EXPLAIN], {"passed": False}) is QualityGrade.BRONZE


@pytest.mark.parametrize("flag", ["conflict", "hallucination"])
@pytest.mark.parametrize("passed", [True, False])
def test_quarantine_keeps_precedence(flag, passed):
    assert _grade([_SOLVER], {"passed": passed, flag: True}) is QualityGrade.QUARANTINE


def test_case_builder_rejection_is_not_silver():
    from waggledance.core.learning.case_builder import CaseTrajectoryBuilder
    from waggledance.core.reasoning.verifier import Verifier

    verdict = Verifier().verify_simple(
        {"success": False, "error": "Model not found"}, expected_fields=["success"]
    )
    case = CaseTrajectoryBuilder().build(
        query="formula missing model",
        intent="math",
        capabilities=[_SOLVER],
        verifier_result=verdict,
    )
    assert case.quality_grade is QualityGrade.BRONZE


def test_rejected_case_does_not_feed_specialists():
    from waggledance.core.learning.quality_gate import QualityGate

    case = CaseTrajectory(
        selected_capabilities=[_SOLVER], verifier_result={"passed": False}
    )
    case.grade()
    gate = QualityGate()
    assert gate.filter_for_specialist([case]) == []


# -- from_stored_dict goal restore ----------------------------------------


def _goal():
    return Goal(
        type=GoalType.DIAGNOSE,
        description="formula zero model",
        priority=70,
        status=GoalStatus.ACCEPTED,
        source="test",
        profile="HOME",
        parent_goal_id="parent-1",
        carry_forward=True,
        promise_to_user=True,
        blocked_reason="waiting",
        resume_after=datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc),
        active_motive_id="m-1",
        motive_valence=0.25,
    )


def test_from_stored_dict_restores_goal():
    goal = _goal()
    case = CaseTrajectory(goal=goal, selected_capabilities=[_SOLVER])
    restored = CaseTrajectory.from_stored_dict(case.to_dict())
    assert restored.goal is not None
    assert restored.goal.to_dict() == goal.to_dict()


def test_from_stored_dict_without_goal_is_none():
    assert CaseTrajectory.from_stored_dict({"goal": None}).goal is None
    assert CaseTrajectory.from_stored_dict({}).goal is None


def test_from_stored_dict_partial_goal_uses_defaults():
    restored = CaseTrajectory.from_stored_dict(
        {"goal": {"description": "old record", "type": "no-such-type",
                  "status": "no-such-status", "created_at": "not a time"}}
    )
    assert restored.goal.description == "old record"
    assert restored.goal.type is GoalType.OBSERVE
    assert restored.goal.status is GoalStatus.PROPOSED
    assert restored.goal.goal_id


def test_goal_survives_case_store_reload(tmp_path):
    from waggledance.adapters.persistence.sqlite_case_store import SQLiteCaseStore

    goal = _goal()
    case = CaseTrajectory(goal=goal, selected_capabilities=[_SOLVER],
                          verifier_result={"passed": True})
    case.grade()
    db = tmp_path / "case_store.db"
    store = SQLiteCaseStore(db_path=str(db))
    store.save_case(case.to_dict(), intent="math")
    if hasattr(store, "close"):
        store.close()

    reopened = SQLiteCaseStore(db_path=str(db))
    try:
        # fetch_pending is the reload path the night learning service uses.
        rows = reopened.fetch_pending(limit=10)
    finally:
        if hasattr(reopened, "close"):
            reopened.close()
    assert len(rows) == 1
    restored = CaseTrajectory.from_stored_dict(rows[0])
    assert restored.goal is not None
    assert restored.goal.to_dict() == goal.to_dict()
    assert restored.quality_grade is QualityGrade.GOLD


# -- review follow-ups -------------------------------------------------------


@pytest.mark.parametrize("stored", ["false", "true", 1, 0, "yes", None])
def test_goal_commitment_flags_fail_closed(stored):
    restored = CaseTrajectory.from_stored_dict(
        {"goal": {"description": "g", "carry_forward": stored,
                  "promise_to_user": stored}}
    )
    assert restored.goal.carry_forward is False
    assert restored.goal.promise_to_user is False


def test_goal_commitment_flags_restore_json_true():
    restored = CaseTrajectory.from_stored_dict(
        {"goal": {"description": "g", "carry_forward": True,
                  "promise_to_user": True}}
    )
    assert restored.goal.carry_forward is True
    assert restored.goal.promise_to_user is True


def test_unknown_goal_enum_is_logged(caplog):
    with caplog.at_level("WARNING", logger="waggledance.domain.autonomy"):
        CaseTrajectory.from_stored_dict(
            {"goal": {"description": "g", "type": "no-such-type"}}
        )
    assert any("unknown GoalType" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("passed", [1, "1", "true", 1.0])
def test_non_boolean_passed_is_never_verified(passed):
    """Strict bool: only JSON true counts; a SQLite summary int is not evidence."""
    assert _grade([_SOLVER], {"passed": passed}) is QualityGrade.BRONZE


def test_unverified_solver_answer_is_bronze():
    assert _grade([_SOLVER], {"passed": False, "unverified": True}) is QualityGrade.BRONZE
