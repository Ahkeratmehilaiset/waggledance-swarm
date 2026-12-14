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


# -- v9: stored goal field types (malformed legacy rows) ---------------------

_MARKER = "hidden-marker-9f2c"
_NON_TEXT = [7, True, 1.5, {_MARKER: 1}, [_MARKER], {}, []]


def _restore(goal_dict):
    return CaseTrajectory.from_stored_dict({"goal": goal_dict}).goal


@pytest.mark.parametrize("value", _NON_TEXT)
def test_non_text_description_restores_empty(value, caplog):
    with caplog.at_level("WARNING", logger="waggledance.domain.autonomy"):
        goal = _restore({"description": value, "type": "diagnose"})
    assert goal.description == ""
    assert goal.type is GoalType.DIAGNOSE
    messages = " ".join(r.getMessage() for r in caplog.records)
    if value:  # falsy {} and [] were already "" before this change
        assert "description" in messages
    assert _MARKER not in messages


@pytest.mark.parametrize("text", ["", "  keep  spaces  ", "x" * 300, "kev\u00e4t \u00e4\u00f6"])
def test_text_description_is_kept_verbatim(text):
    assert _restore({"description": text}).description == text


@pytest.mark.parametrize("name", ["source", "profile", "blocked_reason", "active_motive_id"])
@pytest.mark.parametrize("value", _NON_TEXT)
def test_non_text_fields_restore_empty(name, value):
    goal = _restore({"description": "d", name: value})
    assert getattr(goal, name) == ""
    assert goal.description == "d"


@pytest.mark.parametrize("value", _NON_TEXT)
def test_non_text_ids_fail_closed(value):
    goal = _restore({"description": "d", "goal_id": value, "parent_goal_id": value})
    assert isinstance(goal.goal_id, str) and goal.goal_id
    assert goal.goal_id != str(value)
    assert goal.parent_goal_id is None


def test_valid_fields_survive_with_one_malformed_field():
    stored = _goal().to_dict()
    stored["description"] = {_MARKER: 1}
    goal = _restore(stored)
    expected = _goal().to_dict()
    expected["description"] = ""
    actual = goal.to_dict()
    assert {k: v for k, v in actual.items() if k not in ("goal_id", "created_at", "updated_at")} == {
        k: v for k, v in expected.items() if k not in ("goal_id", "created_at", "updated_at")
    }
    assert goal.goal_id == stored["goal_id"]


@pytest.mark.parametrize("value", [True, False, "70", 70.5, None, [70]])
def test_non_integer_priority_restores_default(value):
    assert _restore({"description": "d", "priority": value}).priority == 50


def test_integer_priority_is_kept():
    assert _restore({"description": "d", "priority": 0}).priority == 0
    assert _restore({"description": "d", "priority": 90}).priority == 90


@pytest.mark.parametrize("value", [True, "0.5", float("nan"), float("inf"), None, [0.5]])
def test_invalid_motive_valence_restores_default(value):
    assert _restore({"description": "d", "motive_valence": value}).motive_valence == 0.0


def test_finite_motive_valence_is_kept():
    assert _restore({"description": "d", "motive_valence": 0.25}).motive_valence == 0.25
    assert _restore({"description": "d", "motive_valence": -1}).motive_valence == -1.0


@pytest.mark.parametrize("value", [10**309, -(10**309)], ids=["plus", "minus"])
def test_oversized_integer_motive_valence_restores_default(value, caplog):
    with caplog.at_level("WARNING", logger="waggledance.domain.autonomy"):
        goal = _restore({"description": "d", "motive_valence": value})
    assert goal.motive_valence == 0.0
    assert goal.description == "d"
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "motive_valence is int" in messages
    assert str(value)[:20] not in messages


@pytest.mark.parametrize("value,expected", [
    (10**308, 1e308), (-(10**308), -1e308), (1.7976931348623157e308, 1.7976931348623157e308),
    (0, 0.0),
], ids=["int-max-plus", "int-max-minus", "float-max", "zero"])
def test_large_finite_motive_valence_is_kept(value, expected):
    restored = _restore({"description": "d", "motive_valence": value}).motive_valence
    assert isinstance(restored, float)
    assert restored == expected


def test_oversized_valence_row_reloads_through_case_store(tmp_path):
    from waggledance.adapters.persistence.sqlite_case_store import SQLiteCaseStore

    db = tmp_path / "case_store.db"
    store = SQLiteCaseStore(db_path=str(db))
    for valence in (10**309, -(10**309), 0.5):
        case = CaseTrajectory(goal=Goal(type=GoalType.DIAGNOSE, description="d"),
                              selected_capabilities=[_SOLVER],
                              verifier_result={"passed": True})
        case.grade()
        stored = case.to_dict()
        stored["goal"]["motive_valence"] = valence
        store.save_case(stored, intent="math")
    if hasattr(store, "close"):
        store.close()
    reopened = SQLiteCaseStore(db_path=str(db))
    try:
        rows = reopened.fetch_pending(limit=10)
    finally:
        if hasattr(reopened, "close"):
            reopened.close()
    restored = [CaseTrajectory.from_stored_dict(row) for row in rows]
    assert sorted(c.goal.motive_valence for c in restored) == [0.0, 0.0, 0.5]


def _stored_case(grade_flag, description, cap=_SOLVER):
    verifier = {"passed": True}
    if grade_flag == "quarantine":
        verifier["hallucination"] = True
    case = CaseTrajectory(
        goal=Goal(type=GoalType.DIAGNOSE, description="original"),
        selected_capabilities=[cap],
        verifier_result=verifier,
        profile="TEST",
    )
    case.grade()
    stored = case.to_dict()
    stored["goal"]["description"] = description
    return stored


@pytest.mark.parametrize("grade_flag,expected", [
    ("gold", QualityGrade.GOLD), ("quarantine", QualityGrade.QUARANTINE),
])
@pytest.mark.parametrize("value", [7, True, {_MARKER: 1}, [_MARKER]])
def test_malformed_description_reloads_into_procedural_memory(grade_flag, expected, value):
    from waggledance.core.learning.procedural_memory import ProceduralMemory

    case = CaseTrajectory.from_stored_dict(_stored_case(grade_flag, value))
    assert case.quality_grade is expected
    proc = ProceduralMemory().learn_from_case(case)
    assert proc is not None
    assert proc.description == ""
    assert proc.goal_type == "diagnose"
    assert proc.is_anti_pattern is (expected is QualityGrade.QUARANTINE)


def test_valid_description_reloads_into_procedural_memory():
    from waggledance.core.learning.procedural_memory import ProceduralMemory

    memory = ProceduralMemory()
    long_text = "y" * 250
    proc = memory.learn_from_case(
        CaseTrajectory.from_stored_dict(_stored_case("gold", long_text)))
    assert proc.description == long_text[:200]
    assert [p.procedure_id for p in memory.get_procedures(goal_type="diagnose")] == [
        proc.procedure_id]


def test_malformed_descriptions_complete_a_night_cycle(tmp_path):
    from waggledance.core.learning.night_learning_pipeline import NightLearningPipeline
    from waggledance.core.learning.procedural_memory import ProceduralMemory
    from waggledance.core.specialist_models.model_store import ModelStore
    from waggledance.core.specialist_models.specialist_trainer import SpecialistTrainer

    trainer = SpecialistTrainer(
        model_store=ModelStore(store_path=str(tmp_path / "models.json")),
        min_samples=2, canary_hours=0,
    )
    memory = ProceduralMemory()
    pipeline = NightLearningPipeline(
        profile="TEST", specialist_trainer=trainer, procedural_memory=memory)
    cases = [CaseTrajectory.from_stored_dict(_stored_case("gold", 7)),
             CaseTrajectory.from_stored_dict(
                 _stored_case("quarantine", {_MARKER: 1}, cap=_EXPLAIN))]
    result = pipeline.run_cycle(day_cases=cases)
    assert result.errors == []
    assert result.procedures_learned == 1
    assert result.anti_patterns_learned == 1
    assert result.report is not None
    assert all(isinstance(p.description, str) for p in memory.get_procedures(include_anti=True))


# -- unknown enum values are logged without the stored value -----------------

_ENUM_MARKER = "enum-marker-4b7e"
_UNKNOWN_ENUM = [
    _ENUM_MARKER,
    [_ENUM_MARKER],
    {_ENUM_MARKER: 1},
    {"nested": [{"deep": _ENUM_MARKER}]},
    [{"k": [_ENUM_MARKER]}],
    7,
    1.5,
    True,
]
_ENUM_FIELDS = [("type", GoalType, "observe"), ("status", GoalStatus, "proposed")]


def _assert_safe_records(records):
    for record in records:
        assert _ENUM_MARKER not in record.getMessage()
        assert _ENUM_MARKER not in repr(record.args)
        assert _ENUM_MARKER not in str(record.msg)


@pytest.mark.parametrize("field,enum_cls,default", _ENUM_FIELDS, ids=["type", "status"])
@pytest.mark.parametrize("value", _UNKNOWN_ENUM,
                         ids=["str", "list", "dict", "nested-dict", "nested-list",
                              "int", "float", "bool"])
def test_unknown_enum_warning_never_contains_the_stored_value(field, enum_cls, default,
                                                                value, caplog):
    with caplog.at_level("WARNING", logger="waggledance.domain.autonomy"):
        goal = _restore({"description": "d", field: value})
    assert getattr(goal, field) is enum_cls(default)
    assert goal.description == "d"
    records = [r for r in caplog.records if enum_cls.__name__ in r.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert f"unknown {enum_cls.__name__}" in message
    assert field in message
    assert type(value).__name__ in message
    assert default in message
    _assert_safe_records(caplog.records)


@pytest.mark.parametrize("field,enum_cls,default", _ENUM_FIELDS, ids=["type", "status"])
def test_unknown_enum_warning_through_a_whole_stored_case(field, enum_cls, default, caplog):
    stored = _stored_case("gold", "a valid description")
    stored["goal"][field] = {"nested": [_ENUM_MARKER]}
    with caplog.at_level("WARNING", logger="waggledance.domain.autonomy"):
        restored = CaseTrajectory.from_stored_dict(stored)
    assert getattr(restored.goal, field) is enum_cls(default)
    assert restored.goal.description == "a valid description"
    assert restored.quality_grade is QualityGrade.GOLD
    assert any(f"unknown {enum_cls.__name__}" in r.getMessage() for r in caplog.records)
    _assert_safe_records(caplog.records)


@pytest.mark.parametrize("field,enum_cls,stored", [
    ("type", GoalType, "diagnose"), ("type", GoalType, "observe"),
    ("status", GoalStatus, "accepted"), ("status", GoalStatus, "proposed"),
])
def test_valid_enum_values_are_kept_without_a_warning(field, enum_cls, stored, caplog):
    with caplog.at_level("WARNING", logger="waggledance.domain.autonomy"):
        goal = _restore({"description": "d", field: stored})
    assert getattr(goal, field) is enum_cls(stored)
    assert not [r for r in caplog.records if enum_cls.__name__ in r.getMessage()]


def test_missing_enum_fields_use_defaults():
    goal = _restore({"description": "d"})
    assert goal.type is GoalType.OBSERVE
    assert goal.status is GoalStatus.PROPOSED
