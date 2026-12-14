"""Compact regression tests for P1.2 AutonomyService learning guards."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from waggledance.application.services.autonomy_service import AutonomyService
from waggledance.core.domain.autonomy import (
    CapabilityCategory,
    CapabilityContract,
    CaseTrajectory,
    Goal,
    GoalType,
    QualityGrade,
)
from waggledance.core.learning.legacy_converter import LegacyRecord
from waggledance.core.learning.night_learning_pipeline import NightLearningResult


class _ProfileStore:
    """Fake implementing P1.2 ProfileLearningMixin methods + forbidden legacy traps."""

    def __init__(self, log: Optional[List[str]] = None):
        self._rows: Dict[str, List[Dict[str, Any]]] = {}
        self._acked: Dict[str, set[tuple[str, int]]] = {}
        self.log: List[str] = log if log is not None else []
        self.fetch_calls: List[tuple[str, int]] = []
        self.ack_calls: List[tuple[str, List[Dict[str, Any]]]] = []
        self.count_calls: List[str] = []
        self.legacy_calls: List[str] = []
        self.fail_fetch: Optional[Exception] = None
        self.fail_ack: Optional[Exception] = None
        self.fail_count: Optional[Exception] = None
        self.ack_override: Any = ...
        self.count_override: Any = ...
        self.override_rows: Dict[str, List[Dict[str, Any]]] = {}

    def add(
        self,
        profile: str,
        tid: str,
        *,
        version: int = 1,
        goal_profile: Optional[str] = None,
    ) -> Dict[str, Any]:
        row = {
            "trajectory_id": tid,
            "goal": {
                "type": "diagnose",
                "description": tid,
                "profile": profile if goal_profile is None else goal_profile,
            },
            "selected_capabilities": [
                {"capability_id": "solve.math", "category": "solve"}
            ],
            "verifier_result": {"passed": True, "confidence": 0.95},
            "quality_grade": "gold",
            "profile": profile,
            "created_at": "2026-12-14T08:00:00+00:00",
            "_stored_at": float(version * 100),
            "_row_version": version,
        }
        self._rows.setdefault(profile, []).append(row)
        return row

    def fetch_pending_profile(self, profile: str, limit: int = 5000) -> List[Dict[str, Any]]:
        self.log.append(f"fetch:{profile}")
        self.fetch_calls.append((profile, limit))
        if self.fail_fetch is not None:
            raise self.fail_fetch
        if profile in self.override_rows:
            return list(self.override_rows[profile])
        acked = self._acked.get(profile, set())
        return [
            r for r in self._rows.get(profile, [])
            if (r["trajectory_id"], r.get("_row_version", 1)) not in acked
        ][:limit]

    def acknowledge_profile(self, profile: str, rows: List[Dict[str, Any]]) -> Any:
        self.log.append(f"ack:{profile}:{len(rows)}")
        self.ack_calls.append((profile, list(rows)))
        if self.fail_ack is not None:
            raise self.fail_ack
        if self.ack_override is not ...:
            return self.ack_override
        acked = self._acked.setdefault(profile, set())
        for r in rows:
            acked.add((r["trajectory_id"], r.get("_row_version", 1)))
        return len(rows)

    def pending_count_profile(self, profile: str) -> Any:
        self.log.append(f"count:{profile}")
        self.count_calls.append(profile)
        if self.fail_count is not None:
            raise self.fail_count
        if self.count_override is not ...:
            return self.count_override
        acked = self._acked.get(profile, set())
        return sum(
            1 for r in self._rows.get(profile, [])
            if (r["trajectory_id"], r.get("_row_version", 1)) not in acked
        )

    def fetch_pending(self, limit: int = 5000):
        self.legacy_calls.append("fetch_pending")
        raise AssertionError("Legacy fetch_pending must never be called")

    def set_watermark(self, ts: float):
        self.legacy_calls.append("set_watermark")
        raise AssertionError("Legacy set_watermark must never be called")

    def pending_count(self):
        self.legacy_calls.append("pending_count")
        raise AssertionError("Legacy pending_count must never be called")

    def grade_distribution(self) -> Dict[str, int]:
        return {}


class _Pipeline:
    def __init__(
        self,
        profile: Any = "HOME",
        *,
        result: Optional[NightLearningResult] = None,
        exc: Optional[Exception] = None,
        log: Optional[List[str]] = None,
    ):
        self._profile = profile
        self._history: List[NightLearningResult] = []
        self.is_running = False
        self.calls: List[Dict[str, Any]] = []
        self._result = result
        self._exc = exc
        self.log: List[str] = log if log is not None else []

    def run_cycle(self, day_cases=None, legacy_records=None) -> NightLearningResult:
        self.log.append("run_cycle")
        self.calls.append({"day_cases": day_cases, "legacy_records": legacy_records})
        if self._exc is not None:
            raise self._exc
        if self._result is not None:
            res = self._result
        else:
            n = len(day_cases) if day_cases else 0
            res = NightLearningResult(
                cases_built=n,
                gold_count=n,
                procedures_learned=n,
                canary_results={"route_classifier": "promoted"} if n else {},
            )
        self._history.append(res)
        return res

    def last_result(self) -> Optional[NightLearningResult]:
        return self._history[-1] if self._history else None

    def stats(self) -> Dict[str, Any]:
        return {"profile": self._profile}


class _Metrics:
    def __init__(
        self,
        log: Optional[List[str]] = None,
        *,
        fail_pred: Optional[Exception] = None,
        fail_grade: Optional[Exception] = None,
    ):
        self.log: List[str] = log if log is not None else []
        self.preds: List[tuple[str, bool]] = []
        self.grades: List[tuple[str, int]] = []
        self._fail_pred = fail_pred
        self._fail_grade = fail_grade

    def record_specialist_prediction(self, model_id: str, correct: bool) -> None:
        self.log.append(f"pred:{model_id}")
        if self._fail_pred is not None:
            raise self._fail_pred
        self.preds.append((model_id, correct))

    def record_case_grade(self, grade: str, count: int = 1) -> None:
        self.log.append(f"grade:{grade}:{count}")
        if self._fail_grade is not None:
            raise self._fail_grade
        self.grades.append((grade, count))


def _svc(
    *,
    profile: str = "HOME",
    pipeline: Any,
    store: Any,
    metrics: Any = None,
    rt_profile: Optional[str] = None,
) -> AutonomyService:
    rt = SimpleNamespace(case_store=store)
    if rt_profile is not None:
        rt.profile = rt_profile
    svc = AutonomyService(runtime=rt, profile=profile, night_pipeline=pipeline)
    svc.stop_learning_scheduler()
    svc._metrics = metrics
    return svc


def _case(tid: str, profile: str = "HOME", goal_profile: Optional[str] = None) -> CaseTrajectory:
    return CaseTrajectory(
        trajectory_id=tid,
        goal=Goal(
            type=GoalType.DIAGNOSE,
            description=tid,
            profile=profile if goal_profile is None else goal_profile,
        ),
        selected_capabilities=[CapabilityContract("solve.math", CapabilityCategory.SOLVE)],
        verifier_result={"passed": True, "confidence": 0.9},
        quality_grade=QualityGrade.GOLD,
        profile=profile,
    )


class TestProfileScopedStoreAndIsolation:
    def test_profile_store_exact_rows_and_order(self):
        log: List[str] = []
        store = _ProfileStore(log=log)
        raw_home = store.add("HOME", "h1", version=7)
        store.add("FACTORY", "f1", version=3)
        pipe, metrics = _Pipeline("HOME", log=log), _Metrics(log=log)
        svc = _svc(profile="HOME", pipeline=pipe, store=store, metrics=metrics)

        res = svc.run_learning_cycle()

        assert res["success"] is True and res["acknowledged"] is True
        assert store.fetch_calls == [("HOME", 5000)] and store.legacy_calls == []
        assert store.ack_calls == [("HOME", [raw_home])]
        assert store.pending_count_profile("HOME") == 0
        assert store.pending_count_profile("FACTORY") == 1
        assert log.index("fetch:HOME") < log.index("run_cycle") < log.index("ack:HOME:1") < log.index("pred:route_classifier")

    def test_five_profiles_isolated_and_namespace_holder(self):
        profiles = ("HOME", "FACTORY", "COTTAGE", "GADGET", "DEFAULT")
        store = _ProfileStore()
        for i, p in enumerate(profiles, 1):
            store.add(p, f"c-{p.lower()}", version=i)

        for p in profiles:
            pipe = _Pipeline(p)
            holder = SimpleNamespace(
                _night_pipeline=pipe,
                _runtime=SimpleNamespace(case_store=store),
                _metrics=None,
                _error_count=0,
            )
            res = AutonomyService.run_learning_cycle(holder)
            assert res["success"] is True
            assert [c.trajectory_id for c in pipe.calls[0]["day_cases"]] == [f"c-{p.lower()}"]
            assert store.pending_count_profile(p) == 0

    def test_scheduler_and_status_use_pending_count_profile(self):
        store = _ProfileStore()
        for i in range(15):
            store.add("FACTORY", f"f-{i}")
        for i in range(3):
            store.add("HOME", f"h-{i}")
        pipe = _Pipeline("HOME")
        svc = _svc(profile="HOME", pipeline=pipe, store=store)

        assert svc.get_learning_status()["pending_cases"] == 3
        svc._maybe_trigger_learning()
        assert pipe.calls == []

        for i in range(3, 10):
            store.add("HOME", f"h-{i}")
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 1
        assert store.pending_count_profile("HOME") == 0
        assert store.pending_count_profile("FACTORY") == 15

    def test_unknown_pending_count_never_reports_zero_on_failure(self):
        store = _ProfileStore()
        store.fail_count = OSError("db locked")
        svc = _svc(profile="HOME", pipeline=_Pipeline("HOME"), store=store)
        assert svc.get_learning_status()["pending_cases"] is None

        store.fail_count = None
        for bad_count in (True, -1, "5", None):
            store.count_override = bad_count
            assert svc.get_learning_status()["pending_cases"] is None
            svc._maybe_trigger_learning()

        class _LegacyOnlyStore:
            def pending_count(self):
                return 99

        svc_legacy = _svc(profile="HOME", pipeline=_Pipeline("HOME"), store=_LegacyOnlyStore())
        assert svc_legacy.get_learning_status()["pending_cases"] is None

        svc_bad_prof = _svc(profile="HOME", pipeline=_Pipeline(""), store=_ProfileStore())
        assert svc_bad_prof.get_learning_status()["pending_cases"] is None


class TestFailClosedInputsAndStoreGuards:
    @pytest.mark.parametrize("bad", ["", "  ", " HOME", "*", "all", "NONE", None, 123])
    def test_rejects_invalid_pipeline_profile(self, bad):
        store = _ProfileStore()
        store.add("HOME", "h1")
        pipe, metrics = _Pipeline(bad), _Metrics()
        svc = _svc(profile="HOME", pipeline=pipe, store=store, metrics=metrics)

        res = svc.run_learning_cycle()
        assert res["success"] is False and pipe.calls == [] and store.ack_calls == [] and metrics.grades == []

    @pytest.mark.parametrize("svc_p,pipe_p,rt_p", [
        ("FACTORY", "HOME", None),
        ("DEFAULT", "HOME", None),
        ("HOME", "DEFAULT", None),
        ("HOME", "HOME", "FACTORY"),
    ])
    def test_rejects_profile_mismatch(self, svc_p, pipe_p, rt_p):
        store = _ProfileStore()
        store.add(pipe_p, "p1")
        pipe = _Pipeline(pipe_p)
        svc = _svc(profile=svc_p, pipeline=pipe, store=store, rt_profile=rt_p)

        res = svc.run_learning_cycle()
        assert res["success"] is False and "mismatch" in res["error"].lower()
        assert pipe.calls == [] and store.fetch_calls == []

    def test_rejects_unscoped_legacy_store_without_profile_api(self):
        class _LegacyStore:
            def __init__(self):
                self.called = []

            def fetch_pending(self, limit=5000):
                self.called.append("fetch_pending")
                return [{"trajectory_id": "h1", "profile": "HOME", "_stored_at": 10.0}]

            def set_watermark(self, ts):
                self.called.append("set_watermark")

        legacy = _LegacyStore()
        pipe = _Pipeline("HOME")
        svc = _svc(profile="HOME", pipeline=pipe, store=legacy)

        res = svc.run_learning_cycle()
        assert res["success"] is False and pipe.calls == [] and legacy.called == []

    def test_rejects_foreign_unscoped_or_corrupt_store_rows_and_allows_empty_goal(self):
        store = _ProfileStore()
        base = store.add("HOME", "h1", goal_profile="")
        pipe = _Pipeline("HOME")
        svc = _svc(profile="HOME", pipeline=pipe, store=store)
        assert svc.run_learning_cycle()["success"] is True

        for bad_row in (
            dict(base, profile="FACTORY"),
            dict(base, profile=""),
            dict(base, goal={"type": "diagnose", "profile": "FACTORY"}),
            dict(base, goal="not-a-dict"),
            "not-a-dict",
        ):
            store.override_rows["HOME"] = [bad_row]
            prev_calls = len(pipe.calls)
            res = svc.run_learning_cycle()
            assert res["success"] is False and len(pipe.calls) == prev_calls

    def test_rejects_unscoped_or_cross_profile_explicit_inputs_and_never_acks_store(self):
        store = _ProfileStore()
        store.add("HOME", "stored-1")
        pipe = _Pipeline("HOME")
        svc = _svc(profile="HOME", pipeline=pipe, store=store)

        # Invalid explicit day_cases & legacy_records fail closed
        assert svc.run_learning_cycle(day_cases=[CaseTrajectory(trajectory_id="u1")])["success"] is False
        assert svc.run_learning_cycle(day_cases=[_case("f1", "FACTORY")])["success"] is False
        assert svc.run_learning_cycle(day_cases=[_case("fg", "HOME", "FACTORY")])["success"] is False
        assert svc.run_learning_cycle(
            legacy_records=[LegacyRecord(question="q", answer="a", metadata={"profile": "FACTORY"})]
        )["success"] is False
        assert pipe.calls == []

        # Valid explicit day_cases, empty day_cases, and legacy_records never fetch or ack store
        assert svc.run_learning_cycle(day_cases=[_case("e1", "HOME")])["success"] is True
        assert svc.run_learning_cycle(day_cases=[])["success"] is True
        assert svc.run_learning_cycle(
            legacy_records=[LegacyRecord(question="q", answer="a", metadata={"profile": "HOME"})]
        )["success"] is True
        assert store.fetch_calls == [] and store.ack_calls == [] and store.legacy_calls == []
        assert store.pending_count_profile("HOME") == 1


class TestErrorsAckCountAndMetricsGuards:
    def test_fetch_pipeline_and_partial_failures_never_ack_or_emit_metrics(self):
        store = _ProfileStore()
        store.add("HOME", "h1")
        metrics = _Metrics()

        # Fetch exception
        store.fail_fetch = OSError("read err")
        svc = _svc(profile="HOME", pipeline=_Pipeline("HOME"), store=store, metrics=metrics)
        assert svc.run_learning_cycle()["success"] is False
        store.fail_fetch = None

        # Pipeline exception
        svc_exc = _svc(profile="HOME", pipeline=_Pipeline("HOME", exc=RuntimeError("boom")), store=store, metrics=metrics)
        assert svc_exc.run_learning_cycle()["success"] is False

        # Partial cycle failure (errors present)
        failed = NightLearningResult(
            cases_built=1, gold_count=1, canary_results={"m1": "promoted"}, errors=["train fail"]
        )
        svc_part = _svc(profile="HOME", pipeline=_Pipeline("HOME", result=failed), store=store, metrics=metrics)
        res = svc_part.run_learning_cycle()
        assert res["success"] is False and res["acknowledged"] is False
        assert store.ack_calls == [] and metrics.preds == [] and metrics.grades == []

    @pytest.mark.parametrize("bad_ack", [0, 1, 3, True, False, None, "2"])
    def test_ack_must_return_exact_int_matching_batch_count(self, bad_ack):
        store = _ProfileStore()
        store.add("HOME", "h1")
        store.add("HOME", "h2")
        store.ack_override = bad_ack
        metrics = _Metrics()
        svc = _svc(profile="HOME", pipeline=_Pipeline("HOME"), store=store, metrics=metrics)

        res = svc.run_learning_cycle()
        assert res["success"] is False and res["acknowledged"] is False
        assert metrics.preds == [] and metrics.grades == []

    def test_ack_exception_applies_bounded_backoff_and_preserves_last_success(self, monkeypatch):
        import waggledance.application.services.autonomy_service as svc_mod

        now = [10000.0]
        monkeypatch.setattr(svc_mod.time, "time", lambda: now[0])

        store = _ProfileStore()
        for i in range(10):
            store.add("HOME", f"h-{i}")
        store.fail_ack = OSError("sqlite readonly")
        pipe, metrics = _Pipeline("HOME"), _Metrics()
        svc = _svc(profile="HOME", pipeline=pipe, store=store, metrics=metrics)
        svc._learning_failure_backoff_base = 60.0
        svc._learning_failure_backoff_max = 150.0
        svc._last_auto_trigger_time = 1000.0  # prior successful auto-trigger

        # 1st failure: sets 60s backoff, does NOT override prior last success or emit metrics
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 1
        assert svc._last_auto_trigger_time == 1000.0
        assert metrics.grades == []
        status = svc.get_learning_status()["scheduler"]
        assert status["consecutive_failures"] == 1
        assert status["next_retry_at"] == 10060.0

        # Immediate tick and tick at +59s are suppressed by cooldown
        svc._maybe_trigger_learning()
        now[0] = 10059.0
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 1

        # At +60s, 2nd failure doubles backoff to 120s (still < max 150s)
        now[0] = 10060.0
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 2
        assert svc._last_auto_trigger_time == 1000.0
        assert svc.get_learning_status()["scheduler"]["consecutive_failures"] == 2
        assert svc.get_learning_status()["scheduler"]["next_retry_at"] == 10180.0

        # At +120s, 3rd failure is bounded at max=150s (not 240s)
        now[0] = 10180.0
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 3
        assert svc.get_learning_status()["scheduler"]["consecutive_failures"] == 3
        assert svc.get_learning_status()["scheduler"]["next_retry_at"] == 10330.0

        # Recovery after cooldown expires resets backoff and updates last success
        store.fail_ack = None
        now[0] = 10329.0
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 3
        now[0] = 10330.0
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 4
        assert svc._last_auto_trigger_time == 10330.0
        assert svc.get_learning_status()["scheduler"]["consecutive_failures"] == 0
        assert svc.get_learning_status()["scheduler"]["next_retry_at"] == 0.0
        assert store.pending_count_profile("HOME") == 0

    def test_manual_retry_allowed_during_failure_cooldown_and_resets_backoff_on_success(self, monkeypatch):
        import waggledance.application.services.autonomy_service as svc_mod

        now = [20000.0]
        monkeypatch.setattr(svc_mod.time, "time", lambda: now[0])

        store = _ProfileStore()
        for i in range(10):
            store.add("HOME", f"h-{i}")
        store.fail_ack = OSError("transient lock")
        pipe = _Pipeline("HOME")
        svc = _svc(profile="HOME", pipeline=pipe, store=store)
        svc._last_auto_trigger_time = 5000.0

        # Trigger scheduler failure -> enters cooldown
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 1
        assert svc.get_learning_status()["scheduler"]["consecutive_failures"] == 1

        # Scheduler tick blocked, but explicit manual retry still runs immediately
        svc._maybe_trigger_learning()
        assert len(pipe.calls) == 1
        store.fail_ack = None
        res = svc.run_learning_cycle()
        assert res["success"] is True and res["acknowledged"] is True
        assert len(pipe.calls) == 2
        # Manual success resets failure backoff without overwriting last auto-trigger success
        assert svc._last_auto_trigger_time == 5000.0
        assert svc.get_learning_status()["scheduler"]["consecutive_failures"] == 0
        assert svc.get_learning_status()["scheduler"]["next_retry_at"] == 0.0
        assert store.pending_count_profile("HOME") == 0

    def test_metrics_errors_and_invalid_values_never_cause_replay_or_bad_emissions(self):
        # 1) Failing metrics sink never prevents ack or causes replay
        for kwargs in (
            {"fail_pred": RuntimeError("pred down")},
            {"fail_grade": RuntimeError("grade down")},
        ):
            store = _ProfileStore()
            store.add("HOME", "h1")
            pipe = _Pipeline("HOME")
            svc = _svc(profile="HOME", pipeline=pipe, store=store, metrics=_Metrics(**kwargs))
            r1 = svc.run_learning_cycle()
            assert r1["success"] is True and r1["acknowledged"] is True and "metrics_error" in r1
            assert store.pending_count_profile("HOME") == 0
            r2 = svc.run_learning_cycle()
            assert r2["success"] is True and pipe.calls[1]["day_cases"] is None

        # 2) Unknown canary outcomes and invalid grade counts are never emitted
        store = _ProfileStore()
        store.add("HOME", "h1")
        weird = NightLearningResult(
            cases_built=1,
            gold_count=-1,  # invalid negative
            silver_count=True,  # type: ignore[arg-type]  # invalid bool
            bronze_count=0,
            quarantine_count=0,
            canary_results={
                "m_ok": "promoted",
                "m_rb": "rolled_back",
                "m_unknown": "inconclusive",
                "": "promoted",
            },
        )
        metrics = _Metrics()
        svc = _svc(profile="HOME", pipeline=_Pipeline("HOME", result=weird), store=store, metrics=metrics)
        res = svc.run_learning_cycle()
        assert res["success"] is True and res["acknowledged"] is True
        assert metrics.preds == [("m_ok", True), ("m_rb", False)]
        assert metrics.grades == []
