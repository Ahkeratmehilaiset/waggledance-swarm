# SPDX-License-Identifier: Apache-2.0
"""P0.1: a solver result is verified only when it reports success exactly.

Covers the verify_simple outcome predicate and the runtime confidence rule:

* ``success`` must be exactly ``True``; presence alone no longer passes.
* Valid falsy results (``0``, ``"0"``) and optional ``None`` fields pass.
* A self-reported failure (``success`` present and not ``True``) leaves
  capability confidence unchanged, also after a cold reload.
* The dream helper does not count a failed verification as a success.

The runtime cases use two real solver adapters, a temporary working
directory and file persistence there; no services are started.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from waggledance.core.reasoning.verifier import Verifier


# -- verify_simple outcome predicate --------------------------------------


def _check(result, fields):
    return Verifier().verify_simple(result, expected_fields=fields)


@pytest.mark.parametrize(
    "result",
    [
        {"success": True, "value": "10"},
        {"success": True, "value": "0"},
        {"success": True, "value": 0},
        {"success": True, "value": 0.0},
        {"success": True, "value": "10", "error": None, "note": None},
    ],
)
def test_valid_results_pass(result):
    v = _check(result, ["success", "value"])
    assert v.passed is True
    assert v.success_criteria_met == ["success", "value"]
    assert v.success_criteria_failed == []
    assert "first_stop" not in v.details
    assert v.confidence == 0.8


@pytest.mark.parametrize(
    "result, fields, first_stop, failed_field",
    [
        ({"success": False, "value": "10"}, ["success", "value"], "unsuccessful", "success"),
        ({"value": "10"}, ["success", "value"], "missing status", "success"),
        ({"success": None, "value": "10"}, ["success", "value"], "missing status", "success"),
        ({"success": 1, "value": "10"}, ["success", "value"], "wrong status type", "success"),
        ({"success": "true", "value": "10"}, ["success", "value"], "wrong status type", "success"),
        ({"success": True}, ["success", "value"], "missing result", "value"),
        ({"success": True, "value": None}, ["success", "value"], "missing result", "value"),
        ({"success": True, "value": True}, ["success", "value"], "wrong result type", "value"),
        ({"success": False, "error": "Model not found"}, ["success"], "unsuccessful", "success"),
        ({"success": False, "error": "Could not evaluate"}, ["success", "value"], "missing result", "value"),
    ],
)
def test_invalid_results_fail_with_first_stop(result, fields, first_stop, failed_field):
    v = _check(result, fields)
    assert v.passed is False
    assert v.details["first_stop"] == first_stop
    assert failed_field in v.success_criteria_failed
    assert failed_field not in v.success_criteria_met
    assert v.confidence == 0.3


@pytest.mark.parametrize(
    "flag, first_stop",
    [("conflict", "conflict"), ("hallucination", "hallucination")],
)
def test_conflict_and_hallucination_fail(flag, first_stop):
    v = _check({"success": True, "value": "10", flag: True}, ["success", "value"])
    assert v.passed is False
    assert v.details["first_stop"] == first_stop
    assert getattr(v, flag) is True


def test_unexpected_success_false_still_fails():
    """A success flag is checked even when the contract does not name it."""
    v = _check({"answer": 42, "success": False}, ["answer"])
    assert v.passed is False
    assert v.details["first_stop"] == "unsuccessful"


def test_generic_fields_keep_presence_semantics():
    v = _check({"answer": 42}, ["answer"])
    assert v.passed is True
    assert _check({"answer": 0}, ["answer"]).passed is True


def test_caller_dict_is_not_modified():
    original = {"success": False, "value": "10"}
    snapshot = dict(original)
    v = _check(original, ["success", "value"])
    assert original == snapshot
    assert v.details is not original


# -- runtime: R1 to R3 through handle_query with cold reload ---------------


def _runtime(tmp_path: Path, monkeypatch, with_zero_model: bool):
    from core.symbolic_solver import ModelRegistry
    from waggledance.adapters.capabilities.math_solver_adapter import MathSolverAdapter
    from waggledance.adapters.capabilities.symbolic_solver_adapter import (
        SymbolicSolverAdapter,
    )
    from waggledance.core.autonomy.runtime import (
        AutonomyRuntime,
        CapabilityRegistry,
        WorldModel,
    )
    from waggledance.core.world.baseline_store import BaselineStore

    monkeypatch.chdir(tmp_path)

    class TwoSolverRegistry(CapabilityRegistry):
        def register_executor_factory(self, capability_id, factory):
            if capability_id in ("solve.math", "solve.symbolic"):
                return super().register_executor_factory(capability_id, factory)

        def executor_ids(self):
            return [
                x for x in super().executor_ids()
                if x in ("solve.math", "solve.symbolic")
            ]

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    if with_zero_model:
        (models_dir / "zero.yaml").write_text(
            json.dumps({
                "model_id": "formula zero model",
                "formulas": [{"name": "constant_zero", "formula": "7 - 7"}],
            }),
            encoding="utf-8",
        )
    registry = TwoSolverRegistry()
    registry.register_executor(
        "solve.symbolic",
        SymbolicSolverAdapter(registry=ModelRegistry(str(models_dir))),
    )
    registry.register_executor("solve.math", MathSolverAdapter())
    world = WorldModel(
        cognitive_graph=None,
        baseline_store=BaselineStore(":memory:"),
        profile="DEFAULT",
    )
    runtime = AutonomyRuntime(
        world_model=world,
        capability_registry=registry,
        enable_magma=False,
        enable_persistence=True,
    )
    assert runtime.capability_confidence is not None
    assert runtime.prediction_ledger is not None
    return runtime


def _close(runtime):
    for store in (
        runtime.world_store,
        runtime.procedural_store,
        runtime.case_store,
        runtime.verifier_store,
    ):
        if store is not None and hasattr(store, "close"):
            store.close()


def _cold_confidence(capability_id: str) -> float:
    from waggledance.core.learning.capability_confidence import (
        CapabilityConfidenceTracker,
    )

    return CapabilityConfidenceTracker().get_confidence(capability_id)


def _last_verifier(runtime):
    results = runtime.verifier.recent_results()
    assert results, "the solver path did not reach the verifier"
    return results[-1]


def test_r1_missing_model_failure_leaves_confidence_unchanged(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch, with_zero_model=False)
    tracker = runtime.capability_confidence
    before = tracker.get_confidence("solve.symbolic")

    runtime.handle_query("formula missing model", {"model_available": True})

    verdict = _last_verifier(runtime)
    assert verdict.passed is False
    assert verdict.details["first_stop"] == "unsuccessful"
    assert tracker.get_confidence("solve.symbolic") == before
    ledger = runtime.prediction_ledger.recent(10)
    assert ledger and ledger[-1].actual_outcome == "fail"
    _close(runtime)
    assert _cold_confidence("solve.symbolic") == before


def test_r2_zero_result_is_a_verified_success(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch, with_zero_model=True)
    tracker = runtime.capability_confidence
    before = tracker.get_confidence("solve.symbolic")

    runtime.handle_query("formula zero model", {"model_available": True})

    verdict = _last_verifier(runtime)
    assert verdict.passed is True
    after = tracker.get_confidence("solve.symbolic")
    assert after > before
    _close(runtime)
    assert _cold_confidence("solve.symbolic") == pytest.approx(after)


def test_r3_math_failure_never_raises_confidence(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch, with_zero_model=False)
    tracker = runtime.capability_confidence
    before = tracker.get_confidence("solve.math")

    runtime.handle_query("calculate 2 +", {"numbers_present": True})

    verdict = _last_verifier(runtime)
    assert verdict.passed is False
    assert verdict.details["first_stop"] == "missing result"
    assert tracker.get_confidence("solve.math") <= before
    _close(runtime)
    assert _cold_confidence("solve.math") <= before


# -- dream helper: failed verification is not a success --------------------


def test_dream_helper_scores_failed_verification_as_zero(tmp_path, monkeypatch):
    from waggledance.core.autonomy.runtime import AutonomyRuntime
    from waggledance.core.domain.autonomy import CaseTrajectory, Goal, QualityGrade
    from waggledance.core.learning import dream_mode

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(dream_mode, "compute_insight_score", lambda session: 0.0)
    runtime = AutonomyRuntime(
        profile="TEST", enable_magma=False, enable_persistence=False
    )
    cap = MagicMock()
    cap.success_criteria = ["success"]
    runtime.capability_registry = MagicMock()
    runtime.capability_registry.get.return_value = cap
    runtime.action_bus = MagicMock()
    runtime.action_bus.submit.return_value = MagicMock(
        executed=True, result={"success": False, "error": "Model not found"}
    )
    traj = CaseTrajectory(
        goal=Goal(description="formula missing model"),
        quality_grade=QualityGrade.BRONZE,
        verifier_result={"outcome": "inconclusive"},
        counterfactual_alternatives=["solve.symbolic"],
    )
    session = MagicMock()
    session.simulated_trajectories = [traj]

    runtime._evaluate_dream_alternatives(session)

    runtime.action_bus.submit.assert_called_once()
    assert traj.verifier_result["outcome"] == "failure"
    assert traj.verifier_result["real_eval_score"] == 0.0
    assert traj.quality_grade is QualityGrade.BRONZE
