"""Regression tests for profile-isolated night procedure storage."""

from __future__ import annotations

import pytest

from waggledance.core.domain.autonomy import (
    CapabilityCategory,
    CapabilityContract,
    CaseTrajectory,
    Goal,
    GoalType,
    QualityGrade,
)
from waggledance.core.learning.night_learning_pipeline import NightLearningPipeline
from waggledance.core.learning.profile_procedural import (
    PROFILES,
    ProfileProceduralError,
    ProfileProceduralStore,
)


class _Trainer:
    def train_all(self, cases):
        return []

    def evaluate_all_canaries(self):
        return []

    def start_canary(self, model_id):
        return None


def _case(profile: str, grade: QualityGrade, chain: str = "solve.math") -> CaseTrajectory:
    return CaseTrajectory(
        profile=profile,
        quality_grade=grade,
        goal=Goal(type=GoalType.OBSERVE, description="watch", profile=profile),
        selected_capabilities=[
            CapabilityContract(capability_id=chain, category=CapabilityCategory.SOLVE)
        ],
    )


def _confirmed(case: CaseTrajectory) -> CaseTrajectory:
    case.verifier_result = {"passed": True, "independent_check": "confirmed"}
    return case


def test_profiles_stay_separate_across_cold_read(tmp_path):
    path = tmp_path / "procedures.db"
    store = ProfileProceduralStore(str(path))
    for profile in PROFILES:
        store.observe(
            profile=profile,
            goal_type="observe",
            capability_chain=("solve.math",),
            trajectory_id=f"t-{profile}",
            positive=True,
        )
    cold = ProfileProceduralStore(str(path))
    for profile in PROFILES:
        rows = cold.visible_procedures(profile)
        assert [row["profile"] for row in rows] == [profile]
        assert rows[0]["success_count"] == 1
        assert rows[0]["fail_count"] == 0


@pytest.mark.parametrize("first_positive", [True, False])
def test_conflict_is_hidden_independent_of_order_and_restart(tmp_path, first_positive):
    path = tmp_path / "procedures.db"
    store = ProfileProceduralStore(str(path))
    store.observe(
        profile="HOME",
        goal_type="observe",
        capability_chain=("solve.math",),
        trajectory_id="t-first",
        positive=first_positive,
    )
    store.observe(
        profile="HOME",
        goal_type="observe",
        capability_chain=("solve.math",),
        trajectory_id="t-second",
        positive=not first_positive,
    )
    assert ProfileProceduralStore(str(path)).visible_procedures("HOME") == []
    assert ProfileProceduralStore(str(path)).visible_procedures("FACTORY") == []


def test_interleaved_profiles_survive_reopen(tmp_path):
    path = tmp_path / "procedures.db"
    home = ProfileProceduralStore(str(path))
    factory = ProfileProceduralStore(str(path))
    home.observe(
        profile="HOME",
        goal_type="observe",
        capability_chain=("solve.math",),
        trajectory_id="home-1",
        positive=True,
    )
    factory.observe(
        profile="FACTORY",
        goal_type="observe",
        capability_chain=("solve.math",),
        trajectory_id="factory-1",
        positive=True,
    )
    home.observe(
        profile="HOME",
        goal_type="observe",
        capability_chain=("solve.symbolic",),
        trajectory_id="home-2",
        positive=False,
    )
    cold = ProfileProceduralStore(str(path))
    assert [row["capability_chain"] for row in cold.visible_procedures("HOME")] == [
        ["solve.math"],
        ["solve.symbolic"],
    ]
    assert cold.visible_procedures("FACTORY")[0]["capability_chain"] == ["solve.math"]


def test_repeated_trajectory_is_not_counted_twice(tmp_path):
    path = tmp_path / "procedures.db"
    store = ProfileProceduralStore(str(path))
    kwargs = dict(
        profile="DEFAULT",
        goal_type="observe",
        capability_chain=("solve.math",),
        trajectory_id="same-case",
        positive=True,
    )
    first = store.observe(**kwargs)
    second = store.observe(**kwargs)
    assert first.inserted is True
    assert second.inserted is False
    rows = ProfileProceduralStore(str(path)).visible_procedures("DEFAULT")
    assert rows[0]["success_count"] == 1
    assert rows[0]["fail_count"] == 0


def test_positive_chain_stays_beside_negative_evidence(tmp_path):
    path = tmp_path / "procedures.db"
    store = ProfileProceduralStore(str(path))
    store.observe(
        profile="GADGET",
        goal_type="observe",
        capability_chain=("solve.math",),
        trajectory_id="good",
        positive=True,
    )
    store.observe(
        profile="GADGET",
        goal_type="observe",
        capability_chain=("solve.symbolic",),
        trajectory_id="bad",
        positive=False,
    )
    rows = ProfileProceduralStore(str(path)).visible_procedures("GADGET")
    assert [(row["capability_chain"], row["success_count"], row["fail_count"]) for row in rows] == [
        (["solve.math"], 1, 0),
        (["solve.symbolic"], 0, 1),
    ]


def test_corrupt_file_fails_closed_without_rewrite(tmp_path):
    path = tmp_path / "procedures.db"
    path.write_text("{not-json", encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ProfileProceduralError):
        ProfileProceduralStore(str(path))
    assert path.read_bytes() == before


def test_unknown_profile_and_empty_chain_are_refused(tmp_path):
    path = tmp_path / "procedures.db"
    store = ProfileProceduralStore(str(path))
    with pytest.raises(ProfileProceduralError):
        store.observe(
            profile="LAB",
            goal_type="observe",
            capability_chain=("solve.math",),
            trajectory_id="lab",
            positive=True,
        )
    with pytest.raises(ProfileProceduralError):
        store.observe(
            profile="DEFAULT",
            goal_type="observe",
            capability_chain=(),
            trajectory_id="empty",
            positive=True,
        )
    assert ProfileProceduralStore(str(path)).visible_procedures("DEFAULT") == []


def test_pipeline_hides_conflict_after_restart(tmp_path):
    path = tmp_path / "procedures.db"
    pipeline = NightLearningPipeline(
        profile="COTTAGE",
        specialist_trainer=_Trainer(),
        procedural_persist_path=str(path),
    )
    result = pipeline.run_cycle(
        day_cases=[
            _confirmed(_case("COTTAGE", QualityGrade.GOLD)),
            _case("COTTAGE", QualityGrade.QUARANTINE),
        ]
    )
    assert result.errors == []
    assert pipeline.read_learned_procedures() == []
    restarted = NightLearningPipeline(
        profile="COTTAGE",
        specialist_trainer=_Trainer(),
        procedural_persist_path=str(path),
    )
    assert restarted.read_learned_procedures() == []

    reverse = tmp_path / "reverse.db"
    reverse_pipeline = NightLearningPipeline(
        profile="COTTAGE",
        specialist_trainer=_Trainer(),
        procedural_persist_path=str(reverse),
    )
    reverse_result = reverse_pipeline.run_cycle(
        day_cases=[
            _case("COTTAGE", QualityGrade.QUARANTINE),
            _confirmed(_case("COTTAGE", QualityGrade.GOLD)),
        ]
    )
    assert reverse_result.errors == []
    assert reverse_pipeline.read_learned_procedures() == []


def test_pipeline_refuses_a_missing_or_foreign_profile(tmp_path):
    pipeline = NightLearningPipeline(
        profile="GADGET",
        specialist_trainer=_Trainer(),
        procedural_persist_path=str(tmp_path / "procedures.db"),
    )
    foreign = pipeline.run_cycle(day_cases=[_confirmed(_case("HOME", QualityGrade.GOLD))])
    assert foreign.errors == []
    assert foreign.exclusions == 1
    assert foreign.to_dict()["exclusions"] == 1
    missing = pipeline.run_cycle(day_cases=[_confirmed(_case("", QualityGrade.GOLD))])
    assert missing.errors == []
    assert missing.exclusions == 1
    assert pipeline.read_learned_procedures() == []
    assert foreign.procedures_learned == 0
    assert missing.procedures_learned == 0


def test_pipeline_without_persist_path_keeps_memory(tmp_path):
    pipeline = NightLearningPipeline(profile="HOME", specialist_trainer=_Trainer())
    result = pipeline.run_cycle(day_cases=[_case("HOME", QualityGrade.GOLD)])
    assert result.errors == []
    assert result.procedures_learned == 1
    with pytest.raises(ProfileProceduralError):
        pipeline.read_learned_procedures()


def test_mixed_rows_exclude_invalid_without_failing(tmp_path):
    path = tmp_path / "procedures.db"
    pipeline = NightLearningPipeline(
        profile="HOME",
        specialist_trainer=_Trainer(),
        procedural_persist_path=str(path),
    )
    blank = _confirmed(_case("HOME", QualityGrade.GOLD))
    blank.selected_capabilities[0].capability_id = " "
    result = pipeline.run_cycle(
        day_cases=[
            _confirmed(_case("HOME", QualityGrade.GOLD, "solve.math")),
            blank,
            _case("HOME", QualityGrade.GOLD),
        ]
    )
    assert result.errors == []
    assert result.exclusions == 2
    assert result.to_dict()["exclusions"] == 2
    assert result.success is True
    rows = pipeline.read_learned_procedures()
    assert rows[0]["capability_chain"] == ["solve.math"]
    assert rows[0]["success_count"] == 1


def test_confirmed_gold_conflicts_with_quarantine(tmp_path):
    path = tmp_path / "procedures.db"
    pipeline = NightLearningPipeline(
        profile="FACTORY",
        specialist_trainer=_Trainer(),
        procedural_persist_path=str(path),
    )
    result = pipeline.run_cycle(
        day_cases=[
            _confirmed(_case("FACTORY", QualityGrade.GOLD)),
            _case("FACTORY", QualityGrade.QUARANTINE),
        ]
    )
    assert result.errors == []
    assert result.exclusions == 0
    assert pipeline.read_learned_procedures() == []


def test_unverified_legacy_gold_is_excluded(tmp_path):
    path = tmp_path / "procedures.db"
    pipeline = NightLearningPipeline(
        profile="DEFAULT",
        specialist_trainer=_Trainer(),
        procedural_persist_path=str(path),
    )
    legacy = _case("DEFAULT", QualityGrade.GOLD)
    legacy.verifier_result = {"passed": False}
    steps = _case("DEFAULT", QualityGrade.GOLD, "solve.symbolic")
    steps.verifier_result = {
        "passed": True,
        "mission_steps": [
            {"capability_id": "solve.symbolic", "status": "passed", "independent_check": "confirmed"}
        ],
    }
    result = pipeline.run_cycle(day_cases=[legacy, steps])
    assert result.errors == []
    assert result.exclusions == 1
    rows = pipeline.read_learned_procedures()
    assert [row["capability_chain"] for row in rows] == [["solve.symbolic"]]
    assert rows[0]["success_count"] == 1


def test_same_id_is_scoped_to_profile_and_conflicts_are_not_lost(tmp_path):
    path = str(tmp_path / "night.db")
    store = ProfileProceduralStore(path)
    kwargs = dict(goal_type="observe", capability_chain=("solve.math",), trajectory_id="id")
    store.observe(profile="HOME", positive=True, **kwargs)
    store.observe(profile="FACTORY", positive=True, **kwargs)
    store.observe(profile="HOME", positive=False, **kwargs)
    cold = ProfileProceduralStore(path)
    assert len(cold.visible_procedures("FACTORY")) == 1
    assert cold.visible_procedures("HOME") == []


def test_non_boolean_evidence_refused(tmp_path):
    store = ProfileProceduralStore(str(tmp_path / "night.db"))
    with pytest.raises(ProfileProceduralError):
        store.observe(profile="HOME", goal_type="observe", capability_chain=("solve.math",),
                      trajectory_id="id", positive="false")


@pytest.mark.parametrize("bad", ["blank", "space", "failed", "r1"])
def test_invalid_procedure_is_counted_once_without_replay(tmp_path, bad):
    pipeline = NightLearningPipeline(
        profile="HOME", specialist_trainer=_Trainer(),
        procedural_persist_path=str(tmp_path / "night.db"),
    )
    case = _confirmed(_case("HOME", QualityGrade.GOLD))
    if bad == "blank":
        case.trajectory_id = " "
    elif bad == "space":
        case.selected_capabilities[0].capability_id = "solve.math "
    elif bad == "failed":
        case.verifier_result = {"passed": True, "mission_steps": [
            {"status": "failed", "independent_check": "confirmed"}
        ]}
    else:
        case.verifier_result = {"passed": True}
    result = pipeline.run_cycle(day_cases=[case])
    assert result.success and result.exclusions == 1
    assert pipeline.read_learned_procedures() == []
