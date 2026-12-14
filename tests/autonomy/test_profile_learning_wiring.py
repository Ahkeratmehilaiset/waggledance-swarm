"""Exercise the actual store and the service profile boundary together."""

from types import SimpleNamespace
from unittest.mock import Mock

from waggledance.adapters.persistence.sqlite_case_store import SQLiteCaseStore
from waggledance.application.services.autonomy_service import AutonomyService
from waggledance.core.learning.night_learning_pipeline import NightLearningPipeline


def test_service_acknowledges_only_its_profile_across_restart(tmp_path):
    path = str(tmp_path / "cases.db")
    store = SQLiteCaseStore(path)
    for profile in ("HOME", "FACTORY", "COTTAGE", "GADGET", "DEFAULT"):
        store.save_case({"trajectory_id": profile, "profile": profile})
    pipeline = NightLearningPipeline(profile="HOME")
    pipeline.run_cycle = Mock(wraps=pipeline.run_cycle)
    service = AutonomyService(runtime=SimpleNamespace(case_store=store),
                              night_pipeline=pipeline, profile="HOME")
    service.stop_learning_scheduler()
    try:
        assert service.get_learning_status()["pending_cases"] == 1
        result = service.run_learning_cycle()
        assert result["success"] is True, result
        cases = pipeline.run_cycle.call_args.kwargs["day_cases"]
        assert [c.trajectory_id for c in cases] == ["HOME"]
        assert service.get_learning_status()["pending_cases"] == 0
    finally:
        store.close()

    cold = SQLiteCaseStore(path)
    try:
        assert cold.pending_count_profile("HOME") == 0
        for other in ("FACTORY", "COTTAGE", "GADGET", "DEFAULT"):
            assert cold.pending_count_profile(other) == 1
        assert cold.get_watermark() == 0
    finally:
        cold.close()


def test_container_uses_private_store_beside_configured_db(tmp_path):
    from waggledance.bootstrap.container import Container

    settings = SimpleNamespace(db_path=str(tmp_path / "cases.db"), get_profile=lambda: "HOME")
    assert Container(settings, stub=True).night_pipeline._profile_store is None
    assert not list(tmp_path.iterdir())
    first = Container(settings).night_pipeline
    assert first.read_learned_procedures() == []
    first._profile_store.observe(profile="HOME", goal_type="observe",
                                 capability_chain=("solve.math",), trajectory_id="test", positive=True)
    assert (tmp_path / "night_procedures.db").exists()
    cold = Container(settings).night_pipeline
    assert len(cold.read_learned_procedures()) == 1
    assert cold.stats()["procedural_memory"] == {"total": 1, "proven": 1, "anti_patterns": 0}
    settings.get_profile = lambda: "FACTORY"
    assert Container(settings).night_pipeline.read_learned_procedures() == []


def test_bad_procedure_cannot_pin_the_next_service_cycle(tmp_path):
    store = SQLiteCaseStore(str(tmp_path / "cases.db"))
    pipeline = NightLearningPipeline(profile="HOME", procedural_persist_path=str(tmp_path / "night.db"))
    service = AutonomyService(runtime=SimpleNamespace(case_store=store),
                              night_pipeline=pipeline, profile="HOME")
    service.stop_learning_scheduler()
    try:
        for tid, goal in (("bad", None), ("good", {"type": "observe", "profile": "HOME"})):
            store.save_case({
                "trajectory_id": tid, "profile": "HOME", "quality_grade": "gold", "goal": goal,
                "selected_capabilities": [{"capability_id": "solve.math", "category": "solve"}],
                "verifier_result": {"passed": True, "independent_check": "confirmed"},
            })
        result = service.run_learning_cycle()
        assert result["success"] is True, result
        assert result["acknowledged"] is True
        assert store.pending_count_profile("HOME") == 0
        assert service.run_learning_cycle()["cases_built"] == 0
        assert [p["success_count"] for p in pipeline.read_learned_procedures()] == [1]
    finally:
        store.close()
