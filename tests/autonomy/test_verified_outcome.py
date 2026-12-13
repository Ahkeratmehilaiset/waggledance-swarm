# SPDX-License-Identifier: Apache-2.0
"""P0.1: a solver result is verified only when its answer is independently right.

Covers the verify_simple / verify field checks and the runtime path:

* ``success`` must be exactly ``True``; presence alone no longer passes.
* ``value`` must be a finite number or a non-empty, finite-looking string.
* Valid zero results and optional ``None`` fields pass.
* A solver answer that passes those checks is verified only when an
  independent check against the original query (``solve.math``) or the
  configured model formula (``solve.symbolic``) confirms it. A wrong answer
  is rejected; an uncheckable answer stays explicitly unverified.
* Capability confidence rises only on a verified answer, falls on a rejected
  one (R3, wrong value, missing status), and stays unchanged for an
  unverified answer or when the adapter had nothing to evaluate (R1).
* A mission step counts as success only when its result passes its checks.

The runtime cases use the real ``solve.math`` and ``solve.symbolic``
adapters, a temporary working directory and file persistence there; no
services are started.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from waggledance.core.domain.autonomy import (
    Action,
    CapabilityCategory,
    CapabilityContract,
    QualityGrade,
)
from waggledance.core.reasoning.verifier import Verifier


# -- verify_simple field checks -------------------------------------------


def _check(result, fields):
    return Verifier().verify_simple(result, expected_fields=fields)


@pytest.mark.parametrize(
    "result",
    [
        {"success": True, "value": "10"},
        {"success": True, "value": "0"},
        {"success": True, "value": 0},
        {"success": True, "value": 0.0},
        {"success": True, "value": -2.5},
        {"success": True, "value": "10", "error": None, "note": None},
    ],
)
def test_valid_results_pass(result):
    v = _check(result, ["success", "value"])
    assert v.passed is True
    assert v.unverified is False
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
        ({"success": True, "value": ""}, ["success", "value"], "wrong result type", "value"),
        ({"success": True, "value": "   "}, ["success", "value"], "wrong result type", "value"),
        ({"success": True, "value": float("nan")}, ["success", "value"], "wrong result type", "value"),
        ({"success": True, "value": float("inf")}, ["success", "value"], "wrong result type", "value"),
        ({"success": True, "value": "NaN"}, ["success", "value"], "wrong result type", "value"),
        ({"success": True, "value": "-Infinity"}, ["success", "value"], "wrong result type", "value"),
        ({"success": True, "value": []}, ["success", "value"], "wrong result type", "value"),
        ({"success": True, "value": {}}, ["success", "value"], "wrong result type", "value"),
        ({"success": False, "error": "Model not found"}, ["success"], "unsuccessful", "success"),
        ({"success": False, "error": "Could not evaluate"}, ["success", "value"], "missing result", "value"),
    ],
)
def test_invalid_results_fail_with_first_stop(result, fields, first_stop, failed_field):
    v = _check(result, fields)
    assert v.passed is False
    assert v.unverified is False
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


def test_legacy_non_solver_contracts_keep_presence_semantics():
    assert _check({"answer": 42}, ["answer"]).passed is True
    assert _check({"answer": 0}, ["answer"]).passed is True
    assert _check({"data_received": "yes"}, ["data_received"]).passed is True
    assert _check({"success": True, "hits": []}, ["success"]).passed is True


def test_caller_dict_is_not_modified():
    original = {"success": False, "value": "10"}
    snapshot = dict(original)
    v = _check(original, ["success", "value"])
    assert original == snapshot
    assert v.details is not original


# -- full verify() uses the same field checks ------------------------------


def _full(result, criteria):
    cap = CapabilityContract("solve.math", CapabilityCategory.SOLVE,
                             success_criteria=criteria)
    return Verifier().verify(Action(capability_id="solve.math"), cap,
                             action_result=result)


def test_full_verify_has_no_substring_match():
    v = _full({"error": "Unsuccessful run", "value": 2}, ["success", "value"])
    assert v.passed is False
    assert "success" in v.success_criteria_failed


def test_full_verify_accepts_valid_zero():
    assert _full({"success": True, "value": 0}, ["success", "value"]).passed is True


def test_full_verify_rejects_success_false_and_bad_value():
    assert _full({"success": False, "value": 2}, ["success", "value"]).passed is False
    assert _full({"success": True, "value": float("nan")}, ["success", "value"]).passed is False


# -- apply_independent_check ----------------------------------------------


class _Verdict:
    def __init__(self, status, expected=None):
        self.status = status
        self.reason = "test"
        self.expected = expected


def test_independent_confirmed_keeps_pass():
    v = Verifier()
    envelope = v.verify_simple({"success": True, "value": "10"}, ["success", "value"])
    combined = v.apply_independent_check(envelope, _Verdict("confirmed", "10"))
    assert combined.passed is True and combined.unverified is False
    assert combined.details["independent_check"] == "confirmed"
    assert v.stats()["total"] == 1


def test_independent_contradicted_rejects():
    v = Verifier()
    envelope = v.verify_simple({"success": True, "value": "11"}, ["success", "value"])
    combined = v.apply_independent_check(envelope, _Verdict("contradicted", "10"))
    assert combined.passed is False and combined.unverified is False
    assert combined.details["first_stop"] == "wrong result"
    assert combined.details["independent_expected"] == "10"
    assert "value" in combined.success_criteria_failed
    assert v.stats()["failed"] == 1


def test_independent_unsupported_is_unverified_not_rejected():
    v = Verifier()
    envelope = v.verify_simple({"success": True, "value": "4"}, ["success", "value"])
    combined = v.apply_independent_check(envelope, _Verdict("unsupported"))
    assert combined.passed is False and combined.unverified is True
    assert combined.details["first_stop"] == "unverified"
    assert combined.to_dict()["unverified"] is True
    stats = v.stats()
    assert stats["unverified"] == 1 and stats["failed"] == 0 and stats["passed"] == 0


def test_independent_check_never_rescues_a_failed_envelope():
    v = Verifier()
    envelope = v.verify_simple({"success": False, "value": "10"}, ["success", "value"])
    assert v.apply_independent_check(envelope, _Verdict("confirmed", "10")) is envelope


# -- runtime: handle_query with cold reload --------------------------------


def _runtime(tmp_path: Path, monkeypatch, models=None):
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
    for name, model in (models or {}).items():
        (models_dir / f"{name}.yaml").write_text(json.dumps(model), encoding="utf-8")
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
    runtime.trust = MagicMock()
    runtime.provenance = MagicMock()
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


def _run(runtime, query, context, capability_id):
    tracker = runtime.capability_confidence
    before = tracker.get_confidence(capability_id)
    ledger_before = len(runtime.prediction_ledger.recent(1000))
    runtime.handle_query(query, dict(context))
    results = runtime.verifier.recent_results()
    assert results, "the solver path did not reach the verifier"
    case = runtime.case_builder._cases[-1]
    assert case.selected_capabilities[0].capability_id == capability_id
    after = tracker.get_confidence(capability_id)
    ledger_after = len(runtime.prediction_ledger.recent(1000))
    _close(runtime)
    return results[-1], case, before, after, ledger_after - ledger_before


def _provenance_source(runtime):
    call = runtime.provenance.record_provenance.call_args
    return call.kwargs["source_type"]


def _trust_calls(runtime):
    return runtime.trust.record_observation.call_args_list


_ZERO_MODEL = {"model_id": "formula zero model",
               "formulas": [{"name": "constant_zero", "formula": "7 - 7"}]}
_TEN_MODEL = {"model_id": "formula ten model",
              "formulas": [{"name": "ten", "formula": "(9 - 4) * 2"}]}


def test_r1_missing_model_failure_leaves_confidence_unchanged(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    verdict, case, before, after, ledger_rows = _run(
        runtime, "formula missing model", {"model_available": True}, "solve.symbolic")
    assert verdict.passed is False
    assert verdict.details["first_stop"] == "unsuccessful"
    assert after == before
    assert _cold_confidence("solve.symbolic") == before
    assert case.quality_grade is QualityGrade.BRONZE
    assert ledger_rows == 1
    assert runtime.prediction_ledger.recent(1)[-1].actual_outcome == "fail"
    assert _trust_calls(runtime)[-1].kwargs["success"] is False
    assert _provenance_source(runtime) != "confirmed_by_verifier"


def test_r2_symbolic_zero_is_independently_verified(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch, {"zero": _ZERO_MODEL})
    verdict, case, before, after, _ = _run(
        runtime, "formula zero model", {"model_available": True}, "solve.symbolic")
    assert verdict.passed is True
    assert verdict.details["independent_check"] == "confirmed"
    assert verdict.details["independent_expected"] == "0"
    assert after > before
    assert _cold_confidence("solve.symbolic") == pytest.approx(after)
    assert case.quality_grade is QualityGrade.GOLD
    assert _provenance_source(runtime) == "confirmed_by_verifier"


def test_r3_math_failure_lowers_confidence(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    verdict, case, before, after, ledger_rows = _run(
        runtime, "calculate 2 +", {"numbers_present": True}, "solve.math")
    assert verdict.passed is False
    assert verdict.details["first_stop"] == "missing result"
    assert after < before
    assert _cold_confidence("solve.math") == pytest.approx(after)
    assert case.quality_grade is QualityGrade.BRONZE
    assert ledger_rows == 1


def test_math_correct_answer_is_verified(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    verdict, case, before, after, _ = _run(
        runtime, "calculate (9-4)*2", {"numbers_present": True}, "solve.math")
    assert verdict.passed is True
    assert verdict.details["independent_check"] == "confirmed"
    assert after > before
    assert case.quality_grade is QualityGrade.GOLD


def test_math_genuine_zero_is_verified(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    verdict, case, before, after, _ = _run(
        runtime, "calculate 7 - 7", {"numbers_present": True}, "solve.math")
    assert verdict.passed is True
    assert verdict.details["independent_expected"] == "0"
    assert after > before
    assert case.quality_grade is QualityGrade.GOLD


def test_math_wrong_value_with_success_true_is_rejected(tmp_path, monkeypatch):
    """Truth-sheet P06 shape: success=True, well-formed value, wrong answer."""
    from core.math_solver import MathSolver

    monkeypatch.setattr(MathSolver, "solve", classmethod(lambda cls, text: "11"))
    runtime = _runtime(tmp_path, monkeypatch)
    verdict, case, before, after, ledger_rows = _run(
        runtime, "calculate (9-4)*2", {"numbers_present": True}, "solve.math")
    assert verdict.passed is False
    assert verdict.unverified is False
    assert verdict.details["first_stop"] == "wrong result"
    assert verdict.details["independent_expected"] == "10"
    assert after < before
    assert case.quality_grade is QualityGrade.BRONZE
    assert ledger_rows == 1
    assert _trust_calls(runtime)[-1].kwargs["success"] is False
    assert _provenance_source(runtime) == "proposed_by_llm"


def test_symbolic_wrong_value_is_rejected(tmp_path, monkeypatch):
    from core.symbolic_solver import SymbolicSolver

    original = SymbolicSolver.solve

    def wrong(self, model_id, inputs=None):
        result = original(self, model_id, inputs)
        result.value = 11
        return result

    monkeypatch.setattr(SymbolicSolver, "solve", wrong)
    runtime = _runtime(tmp_path, monkeypatch, {"ten": _TEN_MODEL})
    verdict, case, before, after, _ = _run(
        runtime, "formula ten model", {"model_available": True}, "solve.symbolic")
    assert verdict.passed is False
    assert verdict.details["first_stop"] == "wrong result"
    assert after < before
    assert case.quality_grade is QualityGrade.BRONZE


def test_math_missing_success_on_result_bearing_path_is_rejected(tmp_path, monkeypatch):
    from waggledance.adapters.capabilities.math_solver_adapter import MathSolverAdapter

    monkeypatch.setattr(MathSolverAdapter, "execute",
                        lambda self, query: {"value": "10", "capability_id": "solve.math"})
    runtime = _runtime(tmp_path, monkeypatch)
    verdict, case, before, after, _ = _run(
        runtime, "calculate (9-4)*2", {"numbers_present": True}, "solve.math")
    assert verdict.passed is False
    assert verdict.details["first_stop"] == "missing status"
    assert after < before
    assert case.quality_grade is QualityGrade.BRONZE


def test_math_optional_none_fields_still_verify(tmp_path, monkeypatch):
    from waggledance.adapters.capabilities.math_solver_adapter import MathSolverAdapter

    monkeypatch.setattr(
        MathSolverAdapter, "execute",
        lambda self, query: {"success": True, "value": "10", "error": None,
                             "unit": None, "capability_id": "solve.math"})
    runtime = _runtime(tmp_path, monkeypatch)
    verdict, case, before, after, _ = _run(
        runtime, "calculate (9-4)*2", {"numbers_present": True}, "solve.math")
    assert verdict.passed is True
    assert after > before
    assert case.quality_grade is QualityGrade.GOLD


def test_uncheckable_math_answer_stays_unverified(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, monkeypatch)
    verdict, case, before, after, ledger_rows = _run(
        runtime, "calculate sqrt(16)", {"numbers_present": True}, "solve.math")
    assert verdict.passed is False
    assert verdict.unverified is True
    assert verdict.details["first_stop"] == "unverified"
    assert after == before
    assert _cold_confidence("solve.math") == before
    assert case.quality_grade is QualityGrade.BRONZE
    assert ledger_rows == 0
    assert _trust_calls(runtime) == []
    assert _provenance_source(runtime) == "inferred_by_solver"


def test_symbolic_model_with_inputs_stays_unverified(tmp_path, monkeypatch):
    model = {"model_id": "formula input model",
             "variables": {"x": {"default": 3}},
             "formulas": [{"name": "double", "formula": "x * 2"}]}
    runtime = _runtime(tmp_path, monkeypatch, {"input": model})
    verdict, case, before, after, _ = _run(
        runtime, "formula input model", {"model_available": True}, "solve.symbolic")
    assert verdict.passed is False
    assert verdict.unverified is True
    assert after == before
    assert case.quality_grade is QualityGrade.BRONZE


# -- mission path: positive step only on a verified answer -----------------


def _mission_run(tmp_path, monkeypatch, capability_ids, description, results):
    from waggledance.core.autonomy.runtime import AutonomyRuntime

    monkeypatch.chdir(tmp_path)
    runtime = AutonomyRuntime(profile="TEST", enable_magma=False,
                              enable_persistence=False)
    runtime.trust = MagicMock()
    runtime.replay = MagicMock()
    runtime.case_store = MagicMock()
    if isinstance(capability_ids, str):
        capability_ids = [capability_ids] * len(results)
    steps = [MagicMock(capability_id=cid, completed=False)
             for cid in capability_ids]
    plan = MagicMock(steps=steps, is_complete=False)
    runtime.planner = MagicMock()
    runtime.planner.create_plan.return_value = plan
    runtime.planner.estimate_quality_path.return_value = "bronze"
    runtime.action_bus = MagicMock()
    runtime.action_bus.submit.side_effect = [
        MagicMock(executed=executed, result=result) for executed, result in results
    ]
    runtime.execute_mission("act", description)
    return runtime, steps


def _mission(tmp_path, monkeypatch, capability_id, description, results):
    runtime, steps = _mission_run(tmp_path, monkeypatch, capability_id,
                                  description, results)
    trust = [c.kwargs["success"] for c in runtime.trust.record_observation.call_args_list]
    replay = [
        (c.kwargs.get("result"), (c.kwargs.get("payload") or {}).get("verification"))
        for c in runtime.replay.record_mission_event.call_args_list
        if c.args[1].startswith("action.")
    ]
    return steps, trust, replay


def test_mission_solver_wrong_value_is_not_a_step_success(tmp_path, monkeypatch):
    """RCO2 B2: success=True with value 11 for (9-4)*2 must not count."""
    steps, trust, replay = _mission(
        tmp_path, monkeypatch, "solve.math", "calculate (9-4)*2",
        [(True, {"success": True, "value": "11"})])
    assert trust == [False]
    assert steps[0].completed is False
    assert replay == [("ok", "rejected")]


def test_mission_solver_failed_result_is_not_a_step_success(tmp_path, monkeypatch):
    steps, trust, replay = _mission(
        tmp_path, monkeypatch, "solve.math", "calculate 2 +",
        [(True, {"success": False, "error": "Could not evaluate"})])
    assert trust == [False]
    assert steps[0].completed is False
    assert replay == [("ok", "rejected")]


def test_mission_solver_verified_answer_is_a_step_success(tmp_path, monkeypatch):
    steps, trust, replay = _mission(
        tmp_path, monkeypatch, "solve.math", "calculate 2 + 2",
        [(True, {"success": True, "value": "4"})])
    assert trust == [True]
    assert steps[0].completed is True
    assert replay == [("ok", "passed")]


def test_mission_solver_genuine_zero_is_a_step_success(tmp_path, monkeypatch):
    steps, trust, replay = _mission(
        tmp_path, monkeypatch, "solve.math", "calculate 7 - 7",
        [(True, {"success": True, "value": "0"})])
    assert trust == [True]
    assert steps[0].completed is True


def test_mission_solver_uncheckable_answer_is_unverified(tmp_path, monkeypatch):
    steps, trust, replay = _mission(
        tmp_path, monkeypatch, "solve.math", "calculate sqrt(16)",
        [(True, {"success": True, "value": "4"})])
    assert trust == []
    assert steps[0].completed is False
    assert replay == [("ok", "unverified")]


def test_mission_not_executed_step(tmp_path, monkeypatch):
    steps, trust, replay = _mission(
        tmp_path, monkeypatch, "solve.math", "calculate 2 + 2", [(False, None)])
    assert trust == [False]
    assert steps[0].completed is False
    assert replay == [("failed", "not_run")]


def test_mission_non_solver_keeps_legacy_contract(tmp_path, monkeypatch):
    """RCO1 N1: a non-solver step that omits its criteria keys still completes."""
    steps, trust, replay = _mission(
        tmp_path, monkeypatch, "sense.mqtt_ingest", "read sensors",
        [(True, {"topic": "hive/1"}), (True, {})])
    assert trust == [True, True]
    assert [s.completed for s in steps] == [True, True]
    assert replay == [("ok", "legacy"), ("ok", "legacy")]


def test_mission_non_solver_explicit_failure_is_not_success(tmp_path, monkeypatch):
    steps, trust, replay = _mission(
        tmp_path, monkeypatch, "retrieve.hot_cache", "look up",
        [(True, {"success": False})])
    assert trust == [False]
    assert steps[0].completed is False
    assert replay == [("ok", "rejected")]


# -- mission case: persisted verification evidence and grade -----------------


def _saved_mission_case(tmp_path, monkeypatch, capability_ids, description, results):
    runtime, _steps = _mission_run(tmp_path, monkeypatch, capability_ids,
                                   description, results)
    saved = runtime.case_store.save_case.call_args.args[0]
    assert saved == runtime.case_builder._cases[-1].to_dict()
    return saved


def _step_checks(saved):
    return [(s["capability_id"], s["status"], s.get("independent_check"),
             s.get("independent_expected"))
            for s in saved["verifier_result"]["mission_steps"]]


def test_mission_case_keeps_verified_evidence(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "solve.math", "calculate (9-4)*2",
        [(True, {"success": True, "value": "10", "error": None, "unit": None})])
    vr = saved["verifier_result"]
    assert vr["passed"] is True and vr["unverified"] is False
    assert _step_checks(saved) == [("solve.math", "passed", "confirmed", "10")]
    assert saved["quality_grade"] == "gold"


def test_mission_case_keeps_verified_zero(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "solve.math", "calculate 7 - 7",
        [(True, {"success": True, "value": "0"})])
    assert saved["verifier_result"]["passed"] is True
    assert _step_checks(saved) == [("solve.math", "passed", "confirmed", "0")]
    assert saved["quality_grade"] == "gold"


def test_mission_case_multi_step_all_verified(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "solve.math", "calculate (9-4)*2",
        [(True, {"success": True, "value": "10"}),
         (True, {"success": True, "value": 10})])
    assert saved["verifier_result"]["passed"] is True
    assert [c[1] for c in _step_checks(saved)] == ["passed", "passed"]
    assert saved["quality_grade"] == "gold"


def test_mission_case_wrong_answer_is_rejected(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "solve.math", "calculate (9-4)*2",
        [(True, {"success": True, "value": "11"})])
    vr = saved["verifier_result"]
    assert vr["passed"] is False and vr["unverified"] is False
    assert vr["first_stop"] == "step rejected"
    assert _step_checks(saved) == [("solve.math", "rejected", "contradicted", "10")]
    assert saved["quality_grade"] == "bronze"


def test_mission_case_partial_chain_is_rejected(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "solve.math", "calculate (9-4)*2",
        [(True, {"success": True, "value": "10"}),
         (True, {"success": True, "value": "11"})])
    vr = saved["verifier_result"]
    assert vr["passed"] is False
    assert [c[1] for c in _step_checks(saved)] == ["passed", "rejected"]
    assert saved["quality_grade"] == "bronze"


def test_mission_case_denied_step_is_not_run(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "solve.math", "calculate (9-4)*2", [(False, None)])
    vr = saved["verifier_result"]
    assert vr["passed"] is False and vr["unverified"] is False
    assert vr["first_stop"] == "step not run"
    assert saved["quality_grade"] == "bronze"


def test_mission_case_unverified_answer_is_not_promoted(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "solve.math", "calculate sqrt(16)",
        [(True, {"success": True, "value": "4"})])
    vr = saved["verifier_result"]
    assert vr["passed"] is False and vr["unverified"] is True
    assert saved["quality_grade"] == "bronze"


def test_mission_case_legacy_steps_are_not_verified(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "sense.mqtt_ingest", "read sensors",
        [(True, {"topic": "hive/1"})])
    vr = saved["verifier_result"]
    assert vr["passed"] is False and vr["unverified"] is True
    assert _step_checks(saved) == [("sense.mqtt_ingest", "legacy", None, None)]
    assert saved["quality_grade"] == "bronze"


def test_mission_case_mixed_verified_and_legacy_is_not_verified(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, ["solve.math", "sense.mqtt_ingest"],
        "calculate (9-4)*2",
        [(True, {"success": True, "value": "10"}), (True, {"topic": "hive/1"})])
    vr = saved["verifier_result"]
    assert vr["passed"] is False and vr["unverified"] is True
    assert [c[1] for c in _step_checks(saved)] == ["passed", "legacy"]
    assert saved["quality_grade"] == "bronze"


def test_mission_case_conflict_is_quarantined(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, "solve.math", "calculate (9-4)*2",
        [(True, {"success": True, "value": "10", "conflict": True})])
    vr = saved["verifier_result"]
    assert vr["passed"] is False and vr["conflict"] is True
    assert saved["quality_grade"] == "quarantine"


# -- Dream helper: no promotion without verified answers --------------------


def _dream(tmp_path, monkeypatch, query, chain, results, grade=None):
    from types import SimpleNamespace

    from waggledance.core.autonomy.runtime import AutonomyRuntime
    from waggledance.core.learning import dream_mode

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(dream_mode, "compute_insight_score", lambda session: 0.0)
    runtime = AutonomyRuntime(profile="TEST", enable_magma=False,
                              enable_persistence=False)
    runtime.action_bus = MagicMock()
    runtime.action_bus.submit.side_effect = [
        MagicMock(executed=executed, result=result) for executed, result in results
    ]
    traj = SimpleNamespace(
        goal=SimpleNamespace(description=query),
        counterfactual_alternatives=list(chain),
        verifier_result={},
        quality_grade=grade or QualityGrade.BRONZE,
    )
    session = SimpleNamespace(simulated_trajectories=[traj], insight_score=0.0,
                              insights_found=0)
    runtime._evaluate_dream_alternatives(session)
    return traj


def test_dream_contradicted_answer_is_not_promoted(tmp_path, monkeypatch):
    """RCO2 B1: success=True with a wrong value must not reach SILVER."""
    traj = _dream(tmp_path, monkeypatch, "calculate (9-4)*2", ["solve.math"],
                  [(True, {"success": True, "value": "11"})])
    assert traj.verifier_result["outcome"] == "failure"
    assert traj.quality_grade is QualityGrade.BRONZE


def test_dream_failed_chain_does_not_reach_the_success_line(tmp_path, monkeypatch):
    """RCO2 B1: a failed check's 0.3 confidence no longer counts as success."""
    traj = _dream(tmp_path, monkeypatch, "calculate 2 +", ["solve.math"],
                  [(True, {"success": False, "value": 0})])
    assert traj.verifier_result["outcome"] == "failure"
    assert traj.verifier_result["real_eval_score"] == 0.0
    assert traj.quality_grade is QualityGrade.BRONZE


def test_dream_verified_chain_is_promoted(tmp_path, monkeypatch):
    traj = _dream(tmp_path, monkeypatch, "calculate (9-4)*2", ["solve.math"],
                  [(True, {"success": True, "value": "10"})])
    assert traj.verifier_result["outcome"] == "success"
    assert traj.quality_grade is QualityGrade.SILVER


def test_dream_genuine_zero_is_promoted(tmp_path, monkeypatch):
    traj = _dream(tmp_path, monkeypatch, "calculate 7 - 7", ["solve.math"],
                  [(True, {"success": True, "value": "0"})])
    assert traj.verifier_result["outcome"] == "success"
    assert traj.quality_grade is QualityGrade.SILVER


def test_dream_unverified_answer_is_inconclusive(tmp_path, monkeypatch):
    traj = _dream(tmp_path, monkeypatch, "calculate sqrt(16)", ["solve.math"],
                  [(True, {"success": True, "value": "4"})])
    assert traj.verifier_result["outcome"] == "inconclusive"
    assert traj.quality_grade is QualityGrade.BRONZE


def test_dream_partially_failed_chain_is_not_promoted_by_average(tmp_path, monkeypatch):
    traj = _dream(tmp_path, monkeypatch, "calculate (9-4)*2",
                  ["solve.math", "solve.math", "solve.math"],
                  [(True, {"success": True, "value": "10"}),
                   (True, {"success": True, "value": "10"}),
                   (True, {"success": True, "value": "11"})])
    assert traj.verifier_result["outcome"] == "failure"
    assert traj.quality_grade is QualityGrade.BRONZE


def test_dream_skipped_step_blocks_promotion(tmp_path, monkeypatch):
    traj = _dream(tmp_path, monkeypatch, "calculate (9-4)*2",
                  ["no.such.capability", "solve.math"],
                  [(True, {"success": True, "value": "10"})])
    assert traj.verifier_result["outcome"] == "inconclusive"
    assert traj.quality_grade is QualityGrade.BRONZE


def test_dream_never_overrides_quarantine(tmp_path, monkeypatch):
    traj = _dream(tmp_path, monkeypatch, "calculate (9-4)*2", ["solve.math"],
                  [(True, {"success": True, "value": "10"})],
                  grade=QualityGrade.QUARANTINE)
    assert traj.quality_grade is QualityGrade.QUARANTINE


def test_non_solver_capability_skips_independent_check():
    from waggledance.core.autonomy.runtime import _is_solver_category

    assert _is_solver_category(CapabilityContract("solve.math", CapabilityCategory.SOLVE))
    assert _is_solver_category(CapabilityContract("detect.anomaly", CapabilityCategory.DETECT))
    for category in (CapabilityCategory.RETRIEVE, CapabilityCategory.EXPLAIN,
                     CapabilityCategory.SENSE, CapabilityCategory.VERIFY):
        assert not _is_solver_category(CapabilityContract("x", category))


def test_nan_is_never_a_math_answer():
    assert _check({"success": True, "value": math.nan}, ["success", "value"]).passed is False


# -- the ten SOLVE/DETECT capabilities without an independent checker --------

_UNCHECKED = [
    "solve.constraints", "solve.pattern_match", "solve.neural_classifier",
    "solve.thermal", "solve.stats", "solve.causal", "solve.bee_domain",
    "detect.seasonal_rules", "detect.anomaly", "analyze.routing",
]


def _passing_result(capability_id):
    from waggledance.core.capabilities.registry import CapabilityRegistry

    cap = CapabilityRegistry().get(capability_id)
    result = {"result": "computed"}
    for key in cap.success_criteria:
        result[key] = True
    return result


def test_the_ten_are_exactly_the_unchecked_solver_capabilities():
    from waggledance.core.autonomy.runtime import (
        INDEPENDENTLY_CHECKED_CAPABILITIES,
        _is_solver_category,
    )
    from waggledance.core.capabilities.registry import CapabilityRegistry

    registry = CapabilityRegistry()
    solver_ids = {c.capability_id for c in registry.list_all() if _is_solver_category(c)}
    assert solver_ids - INDEPENDENTLY_CHECKED_CAPABILITIES == set(_UNCHECKED)
    assert {"solve.bee_domain", "analyze.routing"} <= set(_UNCHECKED)


@pytest.mark.parametrize("capability_id", _UNCHECKED)
def test_unchecked_capability_mission_completes_without_verified_evidence(
    tmp_path, monkeypatch, capability_id,
):
    runtime, steps = _mission_run(tmp_path, monkeypatch, capability_id,
                                  "assess the hive", [(True, _passing_result(capability_id))])
    assert steps[0].completed is True
    trust = [c.kwargs["success"] for c in runtime.trust.record_observation.call_args_list]
    assert trust == [True]
    replay = [(c.kwargs.get("payload") or {}).get("verification")
              for c in runtime.replay.record_mission_event.call_args_list
              if c.args[1].startswith("action.")]
    assert replay == ["no_independent_check"]
    saved = runtime.case_store.save_case.call_args.args[0]
    vr = saved["verifier_result"]
    assert vr["passed"] is False and vr["unverified"] is True
    assert _step_checks(saved) == [(capability_id, "no_check", "not_available", None)]
    assert saved["quality_grade"] == "bronze"


@pytest.mark.parametrize("capability_id", _UNCHECKED)
def test_unchecked_capability_explicit_failure_is_rejected(tmp_path, monkeypatch, capability_id):
    result = _passing_result(capability_id)
    result["success"] = False
    runtime, steps = _mission_run(tmp_path, monkeypatch, capability_id,
                                  "assess the hive", [(True, result)])
    assert steps[0].completed is False
    assert [c.kwargs["success"] for c in runtime.trust.record_observation.call_args_list] == [False]
    assert runtime.case_store.save_case.call_args.args[0]["verifier_result"]["first_stop"] == "step rejected"


@pytest.mark.parametrize("capability_id", _UNCHECKED)
def test_unchecked_capability_missing_evidence_is_rejected(tmp_path, monkeypatch, capability_id):
    runtime, steps = _mission_run(tmp_path, monkeypatch, capability_id,
                                  "assess the hive", [(True, {"result": "computed"})])
    assert steps[0].completed is False
    assert [c.kwargs["success"] for c in runtime.trust.record_observation.call_args_list] == [False]


@pytest.mark.parametrize("capability_id", _UNCHECKED)
def test_unchecked_capability_invalid_value_and_conflict_are_rejected(
    tmp_path, monkeypatch, capability_id,
):
    bad_value = dict(_passing_result(capability_id), value=float("nan"))
    conflicted = dict(_passing_result(capability_id), conflict=True)
    runtime, steps = _mission_run(tmp_path, monkeypatch, capability_id,
                                  "assess the hive", [(True, bad_value)])
    assert steps[0].completed is False
    runtime, steps = _mission_run(tmp_path, monkeypatch, capability_id,
                                  "assess the hive", [(True, conflicted)])
    assert steps[0].completed is False
    assert runtime.case_store.save_case.call_args.args[0]["quality_grade"] == "quarantine"


@pytest.mark.parametrize("capability_id", _UNCHECKED)
def test_unchecked_capability_never_promotes_a_dream_chain(tmp_path, monkeypatch, capability_id):
    traj = _dream(tmp_path, monkeypatch, "assess the hive", [capability_id],
                  [(True, _passing_result(capability_id))])
    assert traj.verifier_result["outcome"] == "inconclusive"
    assert traj.quality_grade is QualityGrade.BRONZE


@pytest.mark.parametrize("capability_id", _UNCHECKED)
def test_unchecked_capability_helper_marks_not_available(tmp_path, monkeypatch, capability_id):
    from waggledance.core.autonomy.runtime import AutonomyRuntime

    monkeypatch.chdir(tmp_path)
    runtime = AutonomyRuntime(profile="TEST", enable_magma=False, enable_persistence=False)
    cap = runtime.capability_registry.get(capability_id)
    verdict = runtime._verify_capability_result(cap, "assess the hive",
                                                _passing_result(capability_id))
    assert verdict.passed is True and verdict.unverified is False
    assert verdict.details["independent_check"] == "not_available"


def test_mixed_math_and_unchecked_mission_is_not_verified(tmp_path, monkeypatch):
    saved = _saved_mission_case(
        tmp_path, monkeypatch, ["solve.math", "solve.thermal"], "calculate (9-4)*2",
        [(True, {"success": True, "value": "10"}), (True, {"success": True})])
    vr = saved["verifier_result"]
    assert vr["passed"] is False and vr["unverified"] is True
    assert [c[1] for c in _step_checks(saved)] == ["passed", "no_check"]


def test_unchecked_capability_query_path_keeps_contract_without_confirmation(tmp_path, monkeypatch):
    """Query path: established contract (pass, trust, confidence), never 'confirmed'."""
    from types import SimpleNamespace

    from waggledance.core.autonomy.runtime import AutonomyRuntime
    from waggledance.core.capabilities.registry import CapabilityRegistry
    from waggledance.core.domain.autonomy import CapabilityContract

    monkeypatch.chdir(tmp_path)
    registry = CapabilityRegistry(load_builtins=False)
    cap = CapabilityContract(capability_id="solve.thermal",
                             category=CapabilityCategory.SOLVE,
                             success_criteria=["success"])
    registry.register(cap)
    runtime = AutonomyRuntime(capability_registry=registry, enable_persistence=False)
    runtime.trust = MagicMock()
    runtime.provenance = MagicMock()
    route = SimpleNamespace(
        selection=SimpleNamespace(selected=[cap], fallback_used=False),
        quality_path="gold", autonomy_consult=None, autonomy_served=False,
        solver_call_trace=[])
    runtime.solver_router.route = lambda _i, _q, _c: route
    runtime.action_bus.register_executor("solve.thermal",
                                         lambda _a: {"success": True, "value": 21.5})
    runtime.handle_query("thermal load")

    verdict = runtime.verifier.recent_results()[-1]
    assert verdict.passed is True
    assert verdict.details["independent_check"] == "not_available"
    case = runtime.case_builder._cases[-1]
    assert case.verifier_result["independent_check"] == "not_available"
    assert runtime.trust.record_observation.call_args.kwargs["success"] is True
    source = runtime.provenance.record_provenance.call_args.kwargs["source_type"]
    assert source == "inferred_by_solver"


# -- v13: full verify runs the field checks without criteria; reserved
#    evidence fields come only from the verifier ---------------------------

_EVIDENCE_MARK = "executor-marker-31c9"
_RAW_EVIDENCE = {
    "independent_check": "confirmed",
    "independent_reason": _EVIDENCE_MARK,
    "independent_expected": _EVIDENCE_MARK,
    "first_stop": _EVIDENCE_MARK,
}


def _cap_variant(kind):
    if kind == "absent":
        return None
    criteria = [] if kind == "empty" else ["value"]
    return CapabilityContract("solve.math", CapabilityCategory.SOLVE,
                              success_criteria=criteria)


@pytest.mark.parametrize("kind", ["absent", "empty", "value-only"])
@pytest.mark.parametrize("status", [False, 1, "true", 0])
def test_full_verify_rejects_non_true_status_without_criteria(kind, status):
    raw = {"success": status, "value": 3}
    v = Verifier().verify(Action(capability_id="solve.math"), _cap_variant(kind),
                          action_result=raw)
    assert v.passed is False
    assert "success" in v.success_criteria_failed
    expected_stop = "unsuccessful" if isinstance(status, bool) else "wrong status type"
    assert v.details["first_stop"] == expected_stop


@pytest.mark.parametrize("kind", ["absent", "empty", "value-only"])
@pytest.mark.parametrize("raw", [
    {"success": True, "value": 3},
    {"success": True, "value": 0},
    {"success": None, "value": 0},
    {"value": "0"},
    {"success": True, "value": None} ,
], ids=["true", "true-zero", "none-status", "no-status-text-zero", "none-value"])
def test_full_verify_keeps_valid_and_optional_none(kind, raw):
    if kind == "value-only" and raw.get("value") is None:
        pytest.skip("value is a required criterion here")
    v = Verifier().verify(Action(capability_id="solve.math"), _cap_variant(kind),
                          action_result=dict(raw))
    assert v.passed is True
    assert "first_stop" not in v.details


@pytest.mark.parametrize("kind", ["absent", "empty"])
def test_full_verify_rejects_bad_value_type_without_criteria(kind):
    v = Verifier().verify(Action(capability_id="solve.math"), _cap_variant(kind),
                          action_result={"success": True, "value": float("nan")})
    assert v.passed is False
    assert v.details["first_stop"] == "wrong result type"


@pytest.mark.parametrize("status", [True, False])
def test_full_verify_drops_executor_evidence_fields(status):
    raw = {"success": status, "value": 3, "unit": "kg", **_RAW_EVIDENCE}
    snapshot = json.loads(json.dumps(raw))
    v = Verifier().verify(Action(capability_id="solve.math"), _cap_variant("empty"),
                          action_result=raw)
    assert raw == snapshot
    assert v.details is not raw
    assert v.details["unit"] == "kg" and v.details["value"] == 3
    for key in ("independent_check", "independent_reason", "independent_expected"):
        assert key not in v.details
    if status:
        assert "first_stop" not in v.details
    else:
        assert v.details["first_stop"] == "unsuccessful"
    assert _EVIDENCE_MARK not in json.dumps(v.details)


@pytest.mark.parametrize("status", [True, False])
def test_verify_simple_drops_executor_evidence_fields(status):
    raw = {"success": status, "value": "10", "unit": None, **_RAW_EVIDENCE}
    snapshot = dict(raw)
    v = Verifier().verify_simple(raw, expected_fields=["success", "value"])
    assert raw == snapshot
    assert v.details["unit"] is None and v.details["value"] == "10"
    for key in ("independent_check", "independent_reason", "independent_expected"):
        assert key not in v.details
    if status:
        assert "first_stop" not in v.details
    else:
        assert v.details["first_stop"] == "unsuccessful"


def _mission_with_marks(tmp_path, monkeypatch, description, raw):
    saved = _saved_mission_case(tmp_path, monkeypatch, "solve.math", description,
                                [(True, {**raw, **_RAW_EVIDENCE})])
    assert _EVIDENCE_MARK not in json.dumps(saved)
    step = saved["verifier_result"]["mission_steps"][0]
    return saved, step


def test_rejected_envelope_mission_keeps_only_verifier_evidence(tmp_path, monkeypatch):
    saved, step = _mission_with_marks(tmp_path, monkeypatch, "calculate (9-4)*2",
                                      {"success": False, "value": "10"})
    assert step == {"capability_id": "solve.math", "status": "rejected",
                    "first_stop": "unsuccessful"}
    assert saved["verifier_result"]["passed"] is False
    assert saved["quality_grade"] == "bronze"


def test_contradicted_mission_keeps_only_verifier_evidence(tmp_path, monkeypatch):
    saved, step = _mission_with_marks(tmp_path, monkeypatch, "calculate (9-4)*2",
                                      {"success": True, "value": "11"})
    assert step == {"capability_id": "solve.math", "status": "rejected",
                    "independent_check": "contradicted", "independent_expected": "10",
                    "first_stop": "wrong result"}
    assert saved["quality_grade"] == "bronze"


def test_unsupported_mission_keeps_only_verifier_evidence(tmp_path, monkeypatch):
    saved, step = _mission_with_marks(tmp_path, monkeypatch, "calculate sqrt(16)",
                                      {"success": True, "value": "4"})
    assert step == {"capability_id": "solve.math", "status": "unverified",
                    "independent_check": "unsupported", "first_stop": "unverified"}
    assert saved["verifier_result"]["unverified"] is True
    assert saved["quality_grade"] == "bronze"


def test_valid_mission_keeps_only_verifier_evidence(tmp_path, monkeypatch):
    saved, step = _mission_with_marks(tmp_path, monkeypatch, "calculate (9-4)*2",
                                      {"success": True, "value": "10"})
    assert step == {"capability_id": "solve.math", "status": "passed",
                    "independent_check": "confirmed", "independent_expected": "10"}
    assert saved["verifier_result"]["passed"] is True
    assert saved["quality_grade"] == "gold"


def test_valid_mission_without_marks_is_unchanged(tmp_path, monkeypatch):
    saved = _saved_mission_case(tmp_path, monkeypatch, "solve.math", "calculate (9-4)*2",
                                [(True, {"success": True, "value": "10"})])
    assert saved["verifier_result"]["mission_steps"][0] == {
        "capability_id": "solve.math", "status": "passed",
        "independent_check": "confirmed", "independent_expected": "10"}
