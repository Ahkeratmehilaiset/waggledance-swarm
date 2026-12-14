"""Specialist trainer admission and input/target pairing (P1.1).

Two defects are pinned here:

* pairing: the capability selector dropped empty targets but shortened the
  input list from the end, so inputs and targets no longer belonged to the
  same case; route classifier and intent disambiguator accepted an empty
  first capability id as a training target;
* admission: a case whose grade is not backed by its own verifier verdict
  (a solver-only SILVER without a verdict, a positive grade next to a
  rejected verdict) counted towards the training threshold and was fitted.

Admission is one rule for every entry point: ``train_from_cases``,
``train_all`` and the night pipeline. It never changes the grade of a case.
"""

from __future__ import annotations

from typing import List, Optional

import pytest

from waggledance.core.domain.autonomy import (
    CapabilityCategory,
    CapabilityContract,
    CaseTrajectory,
    Goal,
    GoalType,
    QualityGrade,
)
from waggledance.core.specialist_models import specialist_trainer as trainer_module
from waggledance.core.specialist_models.model_store import ModelStore
from waggledance.core.specialist_models.specialist_trainer import (
    SPECIALIST_MODELS,
    SpecialistTrainer,
)

SELECTION_TARGET_MODELS = (
    "route_classifier",
    "capability_selector",
    "intent_disambiguator",
)


@pytest.fixture
def trainer(tmp_path, monkeypatch) -> SpecialistTrainer:
    """Trainer whose store and weight files live under the test directory."""
    monkeypatch.setattr(trainer_module, "MODELS_DIR", tmp_path / "models")
    return SpecialistTrainer(
        model_store=ModelStore(store_path=str(tmp_path / "models.json")),
        min_samples=3,
    )


def _case(
    grade: QualityGrade,
    chain: Optional[List[str]] = None,
    category: CapabilityCategory = CapabilityCategory.SOLVE,
    verifier_result: Optional[dict] = None,
    goal_type: GoalType = GoalType.OBSERVE,
    description: str = "what is 2 + 2",
) -> CaseTrajectory:
    case = CaseTrajectory(
        goal=Goal(type=goal_type, description=description),
        selected_capabilities=[
            CapabilityContract(capability_id=cid, category=category)
            for cid in (chain if chain is not None else ["solve.math"])
        ],
        verifier_result=dict(verifier_result or {}),
        profile="TEST",
    )
    case.quality_grade = grade
    return case


def _gold(chain: Optional[List[str]] = None, **kwargs) -> CaseTrajectory:
    """A solver GOLD as the runtime stores it today: independently confirmed."""
    return _case(QualityGrade.GOLD, chain=chain,
                 verifier_result={"passed": True, "confidence": 0.9,
                                  "independent_check": "confirmed"}, **kwargs)


def _unchecked_silver() -> CaseTrajectory:
    """Solver ran, no verifier verdict at all: ``grade()`` gives SILVER."""
    case = _case(QualityGrade.BRONZE, verifier_result={})
    case.grade()
    assert case.quality_grade is QualityGrade.SILVER
    return case


def _non_solver_silver_without_verdict() -> CaseTrajectory:
    """A stored SILVER with neither a solver nor a verdict behind it."""
    return _case(QualityGrade.SILVER, chain=["retrieve.docs"],
                 category=CapabilityCategory.RETRIEVE, verifier_result={})


def _verifier_only_silver(chain: List[str]) -> CaseTrajectory:
    """No solver, literal True verdict: a checked, legitimate SILVER."""
    case = _case(QualityGrade.BRONZE, chain=chain,
                 category=CapabilityCategory.RETRIEVE,
                 verifier_result={"passed": True})
    case.grade()
    assert case.quality_grade is QualityGrade.SILVER
    return case


# ── Pairing ──────────────────────────────────────────────


class _Capture(Exception):
    """Raised by a hook to end a fit after the pairs have been recorded."""


def _capture_selector_pairs(monkeypatch, trainer, features):
    seen = {}

    def encode(values):
        seen["inputs"] = list(values)
        raise _Capture()

    monkeypatch.setattr(SpecialistTrainer, "_encode_categorical",
                        staticmethod(encode))
    with pytest.raises(_Capture):
        trainer._train_capability_selector(features)
    return seen["inputs"]


def _capture_labels(monkeypatch, attribute, call):
    seen = {}

    def hook(*args, **kwargs):
        seen["labels"] = list(args[-1])
        raise _Capture()

    monkeypatch.setattr(SpecialistTrainer, attribute, staticmethod(hook))
    with pytest.raises(_Capture):
        call()
    return seen["labels"]


@pytest.mark.parametrize("empty_at", [0, 1, 2])
def test_selector_keeps_each_input_with_its_own_target(
        monkeypatch, tmp_path, empty_at):
    """An empty target removes its own input, wherever the row stands."""
    trainer = SpecialistTrainer(
        model_store=ModelStore(store_path=str(tmp_path / "m.json")),
        min_samples=2,
    )
    rows = [("goal_a", "solve.symbolic"), ("goal_b", "solve.math"),
            ("goal_c", "solve.stats")]
    rows[empty_at] = (rows[empty_at][0], "")
    features = [{"goal_type": g, "chain": [c], "success": True}
                for g, c in rows]
    expected = [g for g, c in rows if c]

    inputs = _capture_selector_pairs(monkeypatch, trainer, features)

    assert inputs == expected


def test_selector_does_not_promote_a_later_id_over_an_empty_first_id(
        monkeypatch, tmp_path):
    trainer = SpecialistTrainer(
        model_store=ModelStore(store_path=str(tmp_path / "m.json")),
        min_samples=2,
    )
    features = [
        {"goal_type": "goal_a", "chain": ["", "solve.math"]},
        {"goal_type": "goal_b", "chain": ["solve.symbolic"]},
        {"goal_type": "goal_c", "chain": ["solve.math"]},
    ]

    labels = _capture_labels(
        monkeypatch, "_safe_cv_splits",
        lambda: trainer._train_capability_selector(features))

    assert labels == ["solve.symbolic", "solve.math"]


def test_route_classifier_never_fits_an_empty_target(monkeypatch, tmp_path):
    pytest.importorskip("sklearn")
    trainer = SpecialistTrainer(
        model_store=ModelStore(store_path=str(tmp_path / "m.json")),
        min_samples=2,
    )
    features = [
        {"goal_type": "goal_a", "capabilities": ["", "solve.math"], "profile": "P"},
        {"goal_type": "goal_b", "capabilities": ["solve.symbolic"], "profile": "P"},
        {"goal_type": "goal_c", "capabilities": ["solve.math"], "profile": "P"},
    ]

    labels = _capture_labels(
        monkeypatch, "_safe_cv_splits",
        lambda: trainer._train_route_classifier(features))

    assert labels == ["solve.symbolic", "solve.math"]


def test_intent_disambiguator_never_fits_an_empty_target(monkeypatch, tmp_path):
    pytest.importorskip("sklearn")
    trainer = SpecialistTrainer(
        model_store=ModelStore(store_path=str(tmp_path / "m.json")),
        min_samples=2,
    )
    features = [
        {"goal_desc": "first", "capabilities": [""], "profile": "P"},
        {"goal_desc": "second", "capabilities": ["solve.symbolic"], "profile": "P"},
        {"goal_desc": "third", "capabilities": ["solve.math"], "profile": "P"},
    ]

    labels = _capture_labels(
        monkeypatch, "_holdout_split",
        lambda: trainer._train_intent_disambiguator(features))

    assert labels == ["solve.symbolic", "solve.math"]


# ── Admission before the threshold ───────────────────────


@pytest.mark.parametrize("model_id", SPECIALIST_MODELS)
def test_unchecked_silver_does_not_count_towards_the_threshold(trainer, model_id):
    """Two valid cases plus one unchecked SILVER stay below three samples."""
    held = _unchecked_silver()
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]), held]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "skipped"
    assert result.training_samples <= 2
    assert result.excluded_samples == 1
    assert result.exclusion_reasons == {"unchecked_silver": 1}
    assert held.quality_grade is QualityGrade.SILVER  # grade is preserved


@pytest.mark.parametrize("model_id", SPECIALIST_MODELS)
def test_unchecked_silver_without_a_solver_is_excluded_too(trainer, model_id):
    held = _non_solver_silver_without_verdict()
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]), held]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "skipped"
    assert result.exclusion_reasons == {"unchecked_silver": 1}
    assert held.quality_grade is QualityGrade.SILVER


@pytest.mark.parametrize("model_id", SPECIALIST_MODELS)
@pytest.mark.parametrize("grade", [QualityGrade.GOLD, QualityGrade.SILVER])
def test_solver_result_without_independent_check_is_not_verified(
        trainer, model_id, grade):
    """``passed`` from field checks alone does not make a solver case
    training data, whatever grade it carries."""
    field_checks_only = _case(grade, verifier_result={
        "passed": True, "independent_check": "not_available"})
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]),
             field_checks_only]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "skipped"
    assert result.exclusion_reasons == {"independent_check_unavailable": 1}
    assert field_checks_only.quality_grade is grade


def test_independent_check_statuses_match_the_runtime_constants():
    from waggledance.core.autonomy.runtime import NO_INDEPENDENT_CHECK
    from waggledance.core.reasoning.independent_check import CONFIRMED

    assert trainer_module.INDEPENDENT_CHECK_UNAVAILABLE == NO_INDEPENDENT_CHECK
    assert trainer_module.INDEPENDENT_CHECK_CONFIRMED == CONFIRMED


@pytest.mark.parametrize("model_id", SPECIALIST_MODELS)
@pytest.mark.parametrize("grade", [QualityGrade.GOLD, QualityGrade.SILVER])
def test_legacy_solver_pass_without_independent_check_is_set_aside(
        trainer, model_id, grade):
    """A row stored before the status existed: top grade, solve.symbolic,
    ``passed`` True and no ``independent_check``. Field-only passes were
    recorded exactly like this, so the row is not a verified positive."""
    legacy = _case(grade, chain=["solve.symbolic"],
                   verifier_result={"passed": True})
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]), legacy]

    assert trainer_module.admission_reason(model_id, legacy) ==         "legacy_unchecked_solver"

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "skipped"
    assert result.excluded_samples == 1  # counted, not silently dropped
    assert result.exclusion_reasons == {"legacy_unchecked_solver": 1}
    assert legacy.quality_grade is grade


@pytest.mark.parametrize("status", ["", "unknown", "mismatch", None, True])
def test_only_the_confirmed_status_verifies_a_solver_positive(status):
    case = _case(QualityGrade.GOLD, verifier_result={
        "passed": True, "independent_check": status})

    assert trainer_module.admission_reason("route_classifier", case) ==         "legacy_unchecked_solver"


def _restored(stored_capability: dict, grade: str,
              verifier_result: dict) -> CaseTrajectory:
    return CaseTrajectory.from_stored_dict({
        "selected_capabilities": [stored_capability],
        "quality_grade": grade,
        "verifier_result": verifier_result,
        "goal": {"type": "observe", "description": "restored row"},
    })


@pytest.mark.parametrize("model_id", SPECIALIST_MODELS)
@pytest.mark.parametrize("grade", ["gold", "silver"])
@pytest.mark.parametrize("stored_capability", [
    {"capability_id": "solve.symbolic"},                       # category missing
    {"capability_id": "solve.symbolic", "category": "nope"},   # category unknown
    {"capability_id": "detect.anomaly"},
    {"capability_id": " Solve.Math ", "category": "retrieve"},
])
def test_restored_row_without_a_usable_category_is_still_a_solver_row(
        model_id, grade, stored_capability):
    """``from_stored_dict`` restores a missing or unknown category as
    RETRIEVE; that must not let an unconfirmed solver positive through."""
    case = _restored(stored_capability, grade, {"passed": True})
    assert case.selected_capabilities[0].category is CapabilityCategory.RETRIEVE

    assert trainer_module.admission_reason(model_id, case) ==         "legacy_unchecked_solver"


@pytest.mark.parametrize("model_id", SPECIALIST_MODELS)
def test_gold_needs_confirmation_whatever_its_restored_category_says(model_id):
    """GOLD is only ever graded from a solver result."""
    case = _restored({"capability_id": "retrieve.docs", "category": "retrieve"},
                     "gold", {"passed": True})

    assert trainer_module.admission_reason(model_id, case) ==         "legacy_unchecked_solver"


@pytest.mark.parametrize("stored_capability", [
    {"capability_id": "solve.symbolic"},
    {"capability_id": "solve.symbolic", "category": "nope"},
    {"capability_id": "retrieve.docs", "category": "retrieve"},
])
def test_restored_gold_that_is_confirmed_is_admitted(stored_capability):
    case = _restored(stored_capability, "gold",
                     {"passed": True, "independent_check": "confirmed"})

    assert trainer_module.admission_reason("route_classifier", case) is None


def test_restored_non_solver_silver_with_a_verdict_is_still_admitted():
    case = _restored({"capability_id": "retrieve.docs", "category": "retrieve"},
                     "silver", {"passed": True})

    assert trainer_module.admission_reason("route_classifier", case) is None


@pytest.mark.parametrize("grade", ["gold", "silver"])
@pytest.mark.parametrize("chain", [
    [{"capability_id": "retrieve.docs", "category": "retrieve"},
     {"capability_id": "solve.symbolic"}],
    [{"capability_id": "solve.math"},
     {"capability_id": "explain.llm", "category": "explain"}],
    [{"capability_id": "retrieve.docs", "category": "retrieve"},
     {"capability_id": "detect.anomaly", "category": "nope"}],
])
def test_restored_mixed_chain_with_one_solver_id_needs_confirmation(grade, chain):
    case = CaseTrajectory.from_stored_dict({
        "selected_capabilities": chain, "quality_grade": grade,
        "verifier_result": {"passed": True},
    })

    assert trainer_module.admission_reason("capability_selector", case) ==         "legacy_unchecked_solver"

    case.verifier_result["independent_check"] = "confirmed"
    assert trainer_module.admission_reason("capability_selector", case) is None


def test_restored_rows_train_only_when_confirmed(trainer):
    """Cold path: stored dicts, restored, then trained. Three confirmed
    rows train; the same rows without the status do not."""
    def stored(capability_id: str, confirmed: bool) -> dict:
        verdict = {"passed": True}
        if confirmed:
            verdict["independent_check"] = "confirmed"
        return {"selected_capabilities": [{"capability_id": capability_id}],
                "quality_grade": "gold", "verifier_result": verdict,
                "goal": {"type": "observe", "description": capability_id}}

    ids = ["solve.math", "solve.symbolic", "solve.math"]
    confirmed = [CaseTrajectory.from_stored_dict(stored(i, True)) for i in ids]
    legacy = [CaseTrajectory.from_stored_dict(stored(i, False)) for i in ids]

    trained = trainer.train_from_cases("capability_selector", confirmed)
    refused = trainer.train_from_cases("capability_selector", legacy)

    assert trained.status == "completed" and trained.training_samples == 3
    assert refused.status == "skipped"
    assert refused.exclusion_reasons == {"legacy_unchecked_solver": 3}


def test_fresh_confirmed_solve_math_case_is_admitted():
    case = _case(QualityGrade.GOLD, chain=["solve.math"], verifier_result={
        "passed": True, "independent_check": "confirmed"})

    for model_id in SPECIALIST_MODELS:
        assert trainer_module.admission_reason(model_id, case) is None


def test_mission_case_with_every_step_confirmed_is_admitted():
    case = _case(QualityGrade.GOLD, chain=["solve.math", "solve.symbolic"],
                 verifier_result={"passed": True, "mission_steps": [
                     {"capability_id": "solve.math", "status": "passed",
                      "independent_check": "confirmed"},
                     {"capability_id": "solve.symbolic", "status": "passed",
                      "independent_check": "confirmed"},
                 ]})

    assert trainer_module.admission_reason("capability_selector", case) is None


@pytest.mark.parametrize("steps", [
    [],
    # passed, but no record of an independent check on the step
    [{"capability_id": "solve.math", "status": "passed"}],
    [{"capability_id": "solve.math", "status": "passed",
      "independent_check": "confirmed"},
     {"capability_id": "solve.symbolic", "status": "passed"}],
    [{"capability_id": "solve.math", "status": "passed",
      "independent_check": "not_available"}],
    [{"capability_id": "solve.math", "status": "passed",
      "independent_check": "confirmed"},
     {"capability_id": "solve.symbolic", "status": "unverified",
      "independent_check": "confirmed"}],
    [{"capability_id": "solve.math", "status": "rejected",
      "independent_check": "confirmed"}],
    [{"capability_id": "solve.math"}],
    ["passed"],
    "passed",
])
def test_mission_case_with_any_step_not_confirmed_is_set_aside(steps):
    case = _case(QualityGrade.GOLD, verifier_result={
        "passed": True, "mission_steps": steps})

    assert trainer_module.admission_reason("capability_selector", case) ==         "legacy_unchecked_solver"


@pytest.mark.parametrize("model_id", SELECTION_TARGET_MODELS)
def test_confirmed_solver_positives_still_train(trainer, model_id):
    cases = [
        _case(QualityGrade.GOLD, chain=[chain], description=f"task {i}",
              verifier_result={"passed": True,
                               "independent_check": "confirmed"})
        for i, chain in enumerate(["solve.math", "solve.symbolic", "solve.math"])
    ]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "completed"
    assert result.training_samples == 3
    assert result.excluded_samples == 0


def test_non_solver_result_is_not_asked_for_an_independent_check(trainer):
    """The independent check is a solver matter; a retrieval case that
    happens to carry the key is judged by its verdict."""
    cases = [
        _case(QualityGrade.SILVER, chain=[chain],
              category=CapabilityCategory.RETRIEVE,
              verifier_result={"passed": True,
                               "independent_check": "not_available"})
        for chain in ["retrieve.docs", "retrieve.memory", "retrieve.docs"]
    ]

    result = trainer.train_from_cases("route_classifier", cases)

    assert result.status == "completed"
    assert result.excluded_samples == 0


def test_runtime_math_cases_remain_supported_positive_training(
        tmp_path, monkeypatch):
    """Real path: verified arithmetic still trains after admission."""
    from waggledance.core.autonomy.runtime import AutonomyRuntime

    monkeypatch.chdir(tmp_path)
    rt = AutonomyRuntime(profile="VALIDATION")
    rt.start()
    try:
        for q in ["2+2", "3*5", "10/2", "7+1", "150*0.08"]:
            rt.handle_query(q)
        result = rt.run_night_learning()
    finally:
        rt.stop()

    assert result["models_trained"] > 0


@pytest.mark.parametrize("model_id", SPECIALIST_MODELS)
def test_positive_grade_with_rejected_verdict_is_not_trained(trainer, model_id):
    stored_gold = _case(QualityGrade.GOLD, verifier_result={"passed": False})
    truthy_text = _case(QualityGrade.SILVER, verifier_result={"passed": "false"})
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]),
             stored_gold, truthy_text]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "skipped"
    assert result.excluded_samples == 2
    assert result.exclusion_reasons == {
        "positive_grade_with_rejected_verdict": 2}
    assert stored_gold.quality_grade is QualityGrade.GOLD


@pytest.mark.parametrize("model_id", SELECTION_TARGET_MODELS)
@pytest.mark.parametrize("chain", [["", "solve.math"], ["solve.math", ""], []])
def test_incomplete_chain_is_set_aside_for_selection_targets(
        trainer, model_id, chain):
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]), _gold(chain)]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "skipped"
    assert result.training_samples == 2
    assert result.excluded_samples == 1


@pytest.mark.parametrize("model_id", SELECTION_TARGET_MODELS)
def test_rejected_bronze_is_not_a_selection_target(trainer, model_id):
    rejected = _case(QualityGrade.BRONZE, verifier_result={"passed": False})
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]), rejected]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "skipped"
    assert result.exclusion_reasons == {"not_a_positive_outcome": 1}
    assert rejected.quality_grade is QualityGrade.BRONZE


def test_train_all_applies_the_same_admission(trainer):
    cases = [_unchecked_silver() for _ in range(5)]

    results = trainer.train_all(cases)

    assert [r.model_id for r in results] == SPECIALIST_MODELS
    assert all(r.status == "skipped" for r in results)
    assert all(r.excluded_samples == 5 for r in results)


def test_night_pipeline_applies_the_same_admission(trainer):
    from waggledance.core.learning.night_learning_pipeline import (
        NightLearningPipeline,
    )

    pipeline = NightLearningPipeline(profile="TEST", specialist_trainer=trainer)
    held = _unchecked_silver()
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]), held]

    result = pipeline.run_cycle(day_cases=cases)

    assert result.silver_count == 1  # the quality gate still reports the grade
    assert result.models_trained == 0
    assert held.quality_grade is QualityGrade.SILVER


# ── Controls: valid input keeps training ─────────────────


@pytest.mark.parametrize("count", [3, 5])
@pytest.mark.parametrize("model_id", SELECTION_TARGET_MODELS)
def test_valid_positives_still_train(trainer, model_id, count):
    chains = ["solve.math", "solve.symbolic", "solve.stats",
              "solve.math", "solve.symbolic"]
    cases = [_gold([chains[i]], description=f"task number {i}")
             for i in range(count)]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "completed"
    assert result.training_samples == count
    assert result.excluded_samples == 0
    assert result.exclusion_reasons == {}


@pytest.mark.parametrize("model_id", SELECTION_TARGET_MODELS)
def test_two_valid_positives_stay_below_the_threshold(trainer, model_id):
    result = trainer.train_from_cases(
        model_id, [_gold(["solve.math"]), _gold(["solve.symbolic"])])

    assert result.status == "skipped"
    assert result.training_samples == 2
    assert "Insufficient samples: 2 < 3" in result.error


@pytest.mark.parametrize("model_id", SELECTION_TARGET_MODELS)
def test_verifier_only_silver_without_solver_still_trains(trainer, model_id):
    """Non-solver behaviour is unchanged: a checked SILVER is a positive."""
    cases = [_verifier_only_silver(["retrieve.docs"]),
             _verifier_only_silver(["retrieve.memory"]),
             _verifier_only_silver(["retrieve.docs"])]

    result = trainer.train_from_cases(model_id, cases)

    assert result.status == "completed"
    assert result.training_samples == 3
    assert result.excluded_samples == 0


def test_bronze_still_feeds_models_that_learn_the_grade(trainer):
    """Models whose target is the grade keep their negative examples."""
    cases = [_gold(["solve.math"]), _gold(["solve.symbolic"]),
             _case(QualityGrade.BRONZE, verifier_result={"passed": False})]

    result = trainer.train_from_cases("quality_grader", cases)

    assert result.status == "completed"
    assert result.training_samples == 3
    assert result.excluded_samples == 0


def test_verifier_prior_label_is_literal_true_only(trainer):
    truthy = _case(QualityGrade.BRONZE, verifier_result={"passed": "false"})

    features = trainer._extract_features("verifier_prior", [truthy])

    assert features[0]["verifier_passed"] is False
