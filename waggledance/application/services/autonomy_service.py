"""
Autonomy Service — application-layer facade for the autonomy runtime.

Exposes the autonomy runtime's capabilities to API endpoints:
  - Query handling (solver-first, LLM-last)
  - Mission execution (goal → plan → execute → verify)
  - Runtime status and health
  - Night learning control
  - Resource monitoring

This service wraps AutonomyRuntime with request validation,
error handling, and response formatting.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

from waggledance.core.autonomy.compatibility import CompatibilityLayer
from waggledance.core.autonomy.lifecycle import AutonomyLifecycle, RuntimeState
from waggledance.core.autonomy.resource_kernel import (
    AdmissionControl,
    AdmissionDecision,
    ResourceKernel,
)
from waggledance.core.autonomy.runtime import AutonomyRuntime
from waggledance.core.autonomy_growth.upstream_structured_request_extractor import (
    UPSTREAM_DERIVED,
    UPSTREAM_REJECTED_AMBIGUOUS,
    UPSTREAM_SKIPPED,
    UPSTREAM_SKIPPED_BUILTIN_PRECEDENCE,
    apply_upstream_structured_request,
)

log = logging.getLogger("waggledance.application.autonomy_service")

_BAD_PROFILES = frozenset({"*", "all", "any", "none", "null", "unknown"})
_CANARY_OUTCOMES = frozenset({"promoted", "rolled_back"})


def _valid_profile(val: Any) -> bool:
    return (
        isinstance(val, str)
        and bool(val)
        and val == val.strip()
        and "\x00" not in val
        and val.lower() not in _BAD_PROFILES
    )


def _resolve_learning_profile(service: Any) -> tuple[Optional[str], Optional[str]]:
    pipe_p = getattr(getattr(service, "_night_pipeline", None), "_profile", None)
    if not _valid_profile(pipe_p):
        return None, f"Invalid or unscoped pipeline profile: {pipe_p!r}"
    if hasattr(service, "_profile"):
        svc_p = service._profile
        if not _valid_profile(svc_p):
            return None, f"Invalid service profile: {svc_p!r}"
        if svc_p != pipe_p:
            return None, f"Profile mismatch: service={svc_p!r} != pipeline={pipe_p!r}"
    rt_p = getattr(getattr(service, "_runtime", None), "profile", None)
    if isinstance(rt_p, str):
        if not _valid_profile(rt_p):
            return None, f"Invalid runtime profile: {rt_p!r}"
        if rt_p != pipe_p:
            return None, f"Profile mismatch: runtime={rt_p!r} != pipeline={pipe_p!r}"
    return pipe_p, None


def _check_case_profile(item: Any, expected: str, *, as_dict: bool) -> Optional[str]:
    if as_dict:
        if not isinstance(item, dict):
            return f"Expected dict case row, got {type(item).__name__}"
        prof, goal = item.get("profile"), item.get("goal")
        if goal is not None and not isinstance(goal, dict):
            return f"Invalid goal payload: {type(goal).__name__}"
    else:
        prof, goal = getattr(item, "profile", None), getattr(item, "goal", None)
    if not _valid_profile(prof) or prof != expected:
        return f"Unscoped or cross-profile case: {prof!r} != {expected!r}"
    if goal is not None:
        gp = goal.get("profile") if isinstance(goal, dict) else getattr(goal, "profile", None)
        if gp is not None and gp != "" and (not _valid_profile(gp) or gp != expected):
            return f"Invalid or cross-profile goal: {gp!r} != {expected!r}"
    return None


def _check_legacy_records(records: Any, expected: str) -> Optional[str]:
    if not isinstance(records, (list, tuple)):
        return f"legacy_records must be a list or tuple, got {type(records).__name__}"
    for rec in records:
        rp = rec.get("profile") if isinstance(rec, dict) else getattr(rec, "profile", None)
        if rp is not None and (not _valid_profile(rp) or rp != expected):
            return f"Cross-profile legacy_record: {rp!r} != {expected!r}"
        meta = rec.get("metadata") if isinstance(rec, dict) else getattr(rec, "metadata", None)
        if isinstance(meta, dict) and "profile" in meta:
            mp = meta["profile"]
            if not _valid_profile(mp) or mp != expected:
                return f"Cross-profile legacy_record metadata: {mp!r} != {expected!r}"
    return None


def _pending_count_profile(case_store: Any, profile: str) -> Optional[int]:
    fn = getattr(case_store, "pending_count_profile", None)
    if not callable(fn):
        return None
    try:
        val = fn(profile)
    except Exception:
        return None
    return val if type(val) is int and val >= 0 else None


def _fail_learning(
    service: Any,
    reason: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    acked: Optional[bool] = None,
) -> Dict[str, Any]:
    service._error_count = getattr(service, "_error_count", 0) + 1
    out = dict(payload) if isinstance(payload, dict) else {}
    errs = list(out["errors"]) if isinstance(out.get("errors"), (list, tuple)) else []
    if reason not in errs:
        errs.append(reason)
    out.update({"success": False, "error": reason, "errors": errs})
    if acked is not None:
        out["acknowledged"] = acked
    return out


def _emit_learning_metrics(metrics: Any, result: Any) -> Optional[str]:
    try:
        canaries = getattr(result, "canary_results", None)
        if isinstance(canaries, dict):
            for mid, outcome in canaries.items():
                if isinstance(mid, str) and mid and outcome in _CANARY_OUTCOMES:
                    metrics.record_specialist_prediction(mid, correct=(outcome == "promoted"))
        counts = [
            (name, getattr(result, f"{name}_count", 0))
            for name in ("gold", "silver", "bronze", "quarantine")
        ]
        if all(type(c) is int and c >= 0 for _, c in counts) and sum(c for _, c in counts) > 0:
            for name, c in counts:
                metrics.record_case_grade(name, count=c)
    except Exception as exc:
        return str(exc)
    return None


class AutonomyService:
    """
    Application service for the autonomy runtime.

    Provides a clean API for external consumers (REST, WebSocket, CLI).
    """

    def __init__(
        self,
        runtime: Optional[AutonomyRuntime] = None,
        lifecycle: Optional[AutonomyLifecycle] = None,
        resource_kernel: Optional[ResourceKernel] = None,
        compatibility: Optional[CompatibilityLayer] = None,
        profile: str = "DEFAULT",
        night_pipeline=None,
    ):
        self._profile = profile
        self._runtime = runtime or AutonomyRuntime(profile=profile)
        self._lifecycle = lifecycle or AutonomyLifecycle(profile=profile)
        # Prefer runtime's resource kernel to avoid split-brain
        self._resource_kernel = (
            resource_kernel
            or getattr(self._runtime, "resource_kernel", None)
            or ResourceKernel()
        )
        self._compatibility = compatibility or CompatibilityLayer(
            runtime=self._runtime,
        )
        self._request_count = 0
        self._error_count = 0

        # Phase 16A — upstream structured_request derivation counters.
        # Aggregate-only; no per-query state or raw-text persistence.
        self._upstream_structured_requests_derived_total = 0
        self._upstream_structured_requests_rejected_total = 0
        self._upstream_structured_requests_skipped_total = 0
        self._upstream_extractor_errors_total = 0
        self._upstream_rejection_counts_by_kind: Dict[str, int] = {}

        # Night learning pipeline (Priority 1)
        self._night_pipeline = night_pipeline

        # Admission control
        self._admission = AdmissionControl(kernel=self._resource_kernel)

        # Autonomy KPI metrics
        self._metrics = None
        try:
            from waggledance.core.autonomy.metrics import AutonomyMetrics
            self._metrics = AutonomyMetrics()
        except Exception:
            pass

        # Seed KPI metrics with historical data from persistent stores
        self._seed_historical_metrics()

        # Learning scheduler — checks for pending cases periodically
        self._learning_scheduler_interval = 600  # 10 minutes
        self._learning_min_pending = 10  # minimum cases before triggering
        self._learning_scheduler_stop = threading.Event()
        self._learning_scheduler_thread: Optional[threading.Thread] = None
        self._last_auto_trigger_time = 0.0
        self._learning_failure_backoff_base = 60.0
        self._learning_failure_backoff_max = 3600.0
        self._learning_consecutive_failures = 0
        self._learning_next_retry_time = 0.0
        # Auto-start scheduler if night pipeline is configured
        if self._night_pipeline is not None:
            self.start_learning_scheduler()

    def _seed_historical_metrics(self) -> None:
        """Seed KPI counters with historical data from persistent stores.

        Without this, KPI case_grades show all zeros on startup even
        when the persistent case store contains thousands of graded
        records from prior sessions.  Only counters are seeded (not
        rate samples, which are session-scoped by design).
        """
        if not self._metrics:
            return

        # Seed case grade counters from the persistent case store
        case_store = getattr(self._runtime, "case_store", None)
        if case_store is not None:
            try:
                grades = case_store.grade_distribution()
                for grade, count in grades.items():
                    self._metrics.increment(f"case_grade_{grade}", count)
                total = sum(grades.values())
                if total:
                    log.info(
                        "Seeded KPI case grade counters with %d historical cases",
                        total,
                    )
            except Exception as exc:
                log.warning("Failed to seed case grade metrics: %s", exc)

    # ── Learning scheduler ────────────────────────────────

    def start_learning_scheduler(self) -> None:
        """Start the background learning scheduler.

        Periodically checks for pending cases and triggers a learning
        cycle when conditions are met:
        - pending_cases >= min_pending (default 10)
        - resource kernel allows learning (idle/light load)
        - night pipeline is not already running
        - at least interval seconds since last auto-trigger
        """
        if self._learning_scheduler_thread is not None:
            return  # already running
        self._learning_scheduler_stop.clear()
        self._learning_scheduler_thread = threading.Thread(
            target=self._learning_scheduler_loop,
            name="learning-scheduler",
            daemon=True,
        )
        self._learning_scheduler_thread.start()
        log.info(
            "Learning scheduler started (interval=%ds, min_pending=%d)",
            self._learning_scheduler_interval,
            self._learning_min_pending,
        )

    def stop_learning_scheduler(self) -> None:
        """Stop the background learning scheduler."""
        self._learning_scheduler_stop.set()
        t = self._learning_scheduler_thread
        if t is not None:
            t.join(timeout=5)
            self._learning_scheduler_thread = None
        log.info("Learning scheduler stopped")

    def _learning_scheduler_loop(self) -> None:
        """Background loop that checks for pending cases."""
        while not self._learning_scheduler_stop.is_set():
            self._learning_scheduler_stop.wait(self._learning_scheduler_interval)
            if self._learning_scheduler_stop.is_set():
                break
            try:
                self._maybe_trigger_learning()
            except Exception as e:
                log.warning("Learning scheduler tick error: %s", e)

    def _maybe_trigger_learning(self) -> None:
        """Check conditions and trigger learning if appropriate."""
        if self._night_pipeline is None:
            return
        if self._night_pipeline.is_running:
            return
        if not self._resource_kernel.can_accept_learning():
            return

        case_store = getattr(self._runtime, "case_store", None)
        if case_store is None:
            return

        profile, profile_err = _resolve_learning_profile(self)
        if profile_err or profile is None:
            log.warning("Learning scheduler skipped: %s", profile_err)
            return

        pending = _pending_count_profile(case_store, profile)
        if pending is None or pending < self._learning_min_pending:
            return

        now = time.time()
        if now - self._last_auto_trigger_time < self._learning_scheduler_interval:
            return
        if now < self._learning_next_retry_time:
            return

        log.info("Learning scheduler (%s): %d pending cases, triggering cycle", profile, pending)
        result = self.run_learning_cycle()
        now_after = time.time()
        if result.get("success") is True:
            self._last_auto_trigger_time = now_after
            self._learning_consecutive_failures = 0
            self._learning_next_retry_time = 0.0
        else:
            self._learning_consecutive_failures += 1
            backoff = min(
                self._learning_failure_backoff_max,
                self._learning_failure_backoff_base * (2 ** min(self._learning_consecutive_failures - 1, 20)),
            )
            self._learning_next_retry_time = now_after + backoff
        log.info(
            "Learning scheduler cycle result: success=%s, cases_built=%s, models_trained=%s",
            result.get("success", False),
            result.get("cases_built", 0),
            result.get("models_trained", 0),
        )

    # ── Lifecycle ──────────────────────────────────────────

    def start(self) -> Dict[str, Any]:
        """Start the autonomy service."""
        # Register components for health tracking
        self._lifecycle.register_component("runtime", True)
        self._lifecycle.register_component("resource_kernel", True)

        self._lifecycle.start()
        self._runtime.start()
        self._resource_kernel.start()

        return {
            "status": "started",
            "state": self._lifecycle.state.value,
            "profile": self._profile,
            "primary": self._lifecycle.primary.value,
            "compatibility_mode": self._lifecycle.compatibility_mode,
        }

    def stop(self) -> Dict[str, Any]:
        """Stop the autonomy service."""
        self._runtime.stop()
        self._resource_kernel.stop()
        self._lifecycle.stop()

        return {
            "status": "stopped",
            "requests_served": self._request_count,
            "errors": self._error_count,
        }

    @property
    def is_running(self) -> bool:
        return self._lifecycle.state in (
            RuntimeState.RUNNING, RuntimeState.DEGRADED,
        )

    # ── Query handling ─────────────────────────────────────

    def handle_query(
        self,
        query: str,
        context: Optional[Dict[str, Any]] = None,
        priority: int = 50,
    ) -> Dict[str, Any]:
        """Handle a user query through the autonomy runtime."""
        self._request_count += 1
        t0 = time.time()

        # Admission control check
        admission = self._admission.check(work_type="query", priority=priority)
        if admission.decision == AdmissionDecision.REJECT:
            return {
                "error": "rejected",
                "reason": admission.reason,
                "elapsed_ms": round((time.time() - t0) * 1000, 2),
            }
        if admission.decision == AdmissionDecision.DEFER:
            return {
                "error": "deferred",
                "reason": admission.reason,
                "wait_ms": admission.wait_ms,
                "elapsed_ms": round((time.time() - t0) * 1000, 2),
            }

        try:
            self._resource_kernel.record_task_start()
            self._admission.record_enqueue()

            # Phase 16A — upstream structured_request derivation.
            # Caller's natural flat domain payload (operation + flat
            # fields) is lifted into context["structured_request"]
            # before the runtime's hint extractor runs. Errors in the
            # extractor are recorded and isolated; they never crash
            # the production path.
            ctx_for_lift: Dict[str, Any] = context if context is not None else {}
            try:
                upstream_result = apply_upstream_structured_request(
                    query, ctx_for_lift,
                )
                self._record_upstream_extraction(upstream_result.kind)
                # Bypass-refusal enforcement: when the upstream extractor
                # detects that the caller tried to pass
                # `structured_request` or `low_risk_autonomy_query`
                # directly, strip those forbidden keys before handing
                # context to the runtime layer. This makes the upstream
                # extractor the only legitimate producer of those fields.
                if upstream_result.kind == UPSTREAM_REJECTED_AMBIGUOUS:
                    for forbidden in (
                        "structured_request",
                        "low_risk_autonomy_query",
                    ):
                        ctx_for_lift.pop(forbidden, None)
                context = ctx_for_lift
            except Exception as upstream_exc:  # pragma: no cover - defensive
                self._upstream_extractor_errors_total += 1
                log.warning(
                    "upstream_structured_request_extractor error: %s",
                    upstream_exc,
                )
                context = ctx_for_lift  # do not bypass downstream

            # Route through compatibility layer
            result = self._compatibility.handle_query(query, context)

            elapsed = round((time.time() - t0) * 1000, 2)
            result["service_elapsed_ms"] = elapsed

            # Record all metrics
            if self._metrics:
                is_error = bool(result.get("error"))
                quality_path = result.get("quality_path", "")

                # Route accuracy + LLM fallback
                self._metrics.record_route_decision(
                    success=not is_error,
                    was_fallback=quality_path == "bronze",
                    route_type=result.get("intent", ""),
                    latency_ms=elapsed,
                )

                # Capability chain success
                self._metrics.record_capability_chain(
                    success=result.get("executed", False),
                    chain_length=1,
                )

                # Verification (if result contains verifier data)
                if "verified" in result or "verifier_passed" in result:
                    self._metrics.record_verification(
                        passed=result.get("verified", result.get("verifier_passed", False)),
                        confidence=result.get("verifier_confidence", 0.0),
                    )

                # Case quality grade
                grade = result.get("quality_grade") or result.get("quality_path")
                if grade:
                    self._metrics.record_case_grade(grade)

            return result

        except Exception as e:
            self._error_count += 1
            self._lifecycle.report_health("runtime", False, str(e))
            if self._metrics:
                elapsed = round((time.time() - t0) * 1000, 2)
                self._metrics.record_route_decision(
                    success=False, was_fallback=False, latency_ms=elapsed,
                )
                self._metrics.record_capability_chain(success=False, chain_length=0)
            return {
                "error": str(e),
                "elapsed_ms": round((time.time() - t0) * 1000, 2),
            }
        finally:
            self._admission.record_dequeue()
            self._resource_kernel.record_task_end(
                latency_ms=(time.time() - t0) * 1000,
            )

    # ── Mission handling ───────────────────────────────────

    def execute_mission(
        self,
        goal_type: str,
        description: str,
        priority: int = 50,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute a mission through the autonomy runtime."""
        self._request_count += 1
        t0 = time.time()

        # Admission control for mission work
        admission = self._admission.check(work_type="query", priority=priority)
        if admission.decision == AdmissionDecision.REJECT:
            return {
                "error": "rejected",
                "reason": admission.reason,
            }

        try:
            self._resource_kernel.record_task_start()
            self._admission.record_enqueue()

            result = self._runtime.execute_mission(
                goal_type=goal_type,
                description=description,
                priority=priority,
                context=context,
            )

            # Record mission metrics
            if self._metrics:
                elapsed = round((time.time() - t0) * 1000, 2)
                steps_completed = result.get("steps_completed", 0)
                plan_steps = result.get("plan_steps", 1)
                all_ok = steps_completed == plan_steps and plan_steps > 0

                self._metrics.record_route_decision(
                    success=all_ok,
                    was_fallback=result.get("quality_path") == "bronze",
                    route_type=goal_type,
                    latency_ms=elapsed,
                )
                self._metrics.record_capability_chain(
                    success=all_ok,
                    chain_length=plan_steps,
                )
                grade = result.get("quality_grade", "")
                if grade:
                    self._metrics.record_case_grade(grade)
                if result.get("status") == "verified":
                    self._metrics.record_verification(passed=True, confidence=0.8)

            return result
        except Exception as e:
            self._error_count += 1
            if self._metrics:
                elapsed = round((time.time() - t0) * 1000, 2)
                self._metrics.record_route_decision(
                    success=False, was_fallback=False,
                    route_type=goal_type, latency_ms=elapsed,
                )
                self._metrics.record_capability_chain(success=False, chain_length=0)
            return {"error": str(e)}
        finally:
            self._admission.record_dequeue()
            self._resource_kernel.record_task_end(
                latency_ms=(time.time() - t0) * 1000,
            )

    # ── Status and health ──────────────────────────────────

    def get_status(self) -> Dict[str, Any]:
        """Get comprehensive service status."""
        status = {
            "profile": self._profile,
            "lifecycle": self._lifecycle.stats(),
            "resource_kernel": self._resource_kernel.stats(),
            "admission": self._admission.stats(),
            "runtime": self._runtime.stats() if self._runtime.is_running else {},
            "compatibility": self._compatibility.stats(),
            "requests": self._request_count,
            "errors": self._error_count,
        }
        if self._metrics:
            status["kpis"] = self._metrics.get_kpis()
            status["metrics"] = self._metrics.stats()
        return status

    def validate_cutover(self) -> Dict[str, Any]:
        """Validate cutover readiness."""
        lifecycle_check = self._lifecycle.validate_cutover()

        # Additional service-level checks
        checks = {
            **lifecycle_check,
            "runtime_running": self._runtime.is_running,
            "resource_kernel_running": self._resource_kernel.is_running,
            "error_rate_ok": (
                self._error_count / max(1, self._request_count) < 0.1
            ),
        }

        checks["full_autonomy"] = all([
            checks.get("all_pass", False),
            checks["runtime_running"],
            checks["resource_kernel_running"],
            checks["error_rate_ok"],
        ])

        return checks

    def get_kpis(self) -> Dict[str, Any]:
        """Get autonomy KPIs from metrics tracker."""
        if self._metrics:
            return self._metrics.get_kpis()
        return {}

    # ── Night learning ─────────────────────────────────────

    def enable_night_mode(self) -> Dict[str, Any]:
        """Enable night learning mode."""
        self._resource_kernel.set_night_mode(True)
        return {
            "night_mode": True,
            "load_level": self._resource_kernel.load_level.value,
        }

    def disable_night_mode(self) -> Dict[str, Any]:
        """Disable night learning mode."""
        self._resource_kernel.set_night_mode(False)
        return {
            "night_mode": False,
            "load_level": self._resource_kernel.load_level.value,
        }

    # ── Night learning pipeline (Priority 1) ──────────────

    def run_learning_cycle(
        self,
        day_cases: Optional[List] = None,
        legacy_records: Optional[List] = None,
    ) -> Dict[str, Any]:
        """Run a profile-scoped night learning cycle with fail-closed guards."""
        if self._night_pipeline is None:
            return {"success": False, "error": "Night learning pipeline not configured"}

        profile, profile_err = _resolve_learning_profile(self)
        if profile_err or profile is None:
            return _fail_learning(self, profile_err or "Invalid learning profile")

        explicit_input = (day_cases is not None) or (legacy_records is not None)
        if day_cases is not None:
            if not isinstance(day_cases, (list, tuple)):
                return _fail_learning(self, f"day_cases must be a list or tuple, got {type(day_cases).__name__}")
            for c in day_cases:
                if err := _check_case_profile(c, profile, as_dict=isinstance(c, dict)):
                    return _fail_learning(self, err)
        if legacy_records is not None:
            if err := _check_legacy_records(legacy_records, profile):
                return _fail_learning(self, err)

        case_store = getattr(self._runtime, "case_store", None)
        pending_rows: List[Dict[str, Any]] = []
        loaded_from_store = False

        if not explicit_input and case_store is not None:
            fetch_fn = getattr(case_store, "fetch_pending_profile", None)
            ack_fn = getattr(case_store, "acknowledge_profile", None)
            if not (callable(fetch_fn) and callable(ack_fn)):
                return _fail_learning(self, "Case store lacks profile-scoped learning methods")
            try:
                raw_rows = fetch_fn(profile, limit=5000)
            except Exception as exc:
                return _fail_learning(self, f"Failed to load pending cases for {profile}: {exc}")
            if not isinstance(raw_rows, (list, tuple)):
                return _fail_learning(self, f"fetch_pending_profile returned {type(raw_rows).__name__}")
            pending_rows = list(raw_rows)
            for row in pending_rows:
                if err := _check_case_profile(row, profile, as_dict=True):
                    return _fail_learning(self, err)
            if pending_rows:
                try:
                    from waggledance.core.domain.autonomy import CaseTrajectory
                    day_cases = [CaseTrajectory.from_stored_dict(dict(r)) for r in pending_rows]
                except Exception as exc:
                    return _fail_learning(self, f"Failed to deserialize pending cases: {exc}")
                loaded_from_store = True

        try:
            result = self._night_pipeline.run_cycle(day_cases=day_cases, legacy_records=legacy_records)
            payload = result.to_dict()
            if not isinstance(payload, dict):
                raise TypeError(f"to_dict() returned {type(payload).__name__}")
        except Exception as exc:
            log.error("Learning cycle failed: %s", exc)
            return _fail_learning(self, str(exc), acked=False if loaded_from_store else None)

        raw_errors = getattr(result, "errors", None)
        has_errors = isinstance(raw_errors, (list, tuple)) and len(raw_errors) > 0
        if getattr(result, "success", False) is not True or has_errors or payload.get("success", True) is not True:
            reason = "; ".join(str(e) for e in raw_errors) if has_errors else "Learning cycle did not succeed"
            return _fail_learning(self, reason, payload=payload, acked=False if loaded_from_store else None)

        out = dict(payload)
        if loaded_from_store and pending_rows and case_store is not None:
            try:
                acked = case_store.acknowledge_profile(profile, pending_rows)
                if type(acked) is not int or acked != len(pending_rows):
                    raise RuntimeError(f"acknowledge_profile returned {acked!r}, expected {len(pending_rows)}")
            except Exception as exc:
                log.error("Failed to acknowledge cases for %s: %s", profile, exc)
                return _fail_learning(self, f"Failed to acknowledge cases: {exc}", payload=out, acked=False)
            out["acknowledged"] = True

        if metrics := getattr(self, "_metrics", None):
            if m_err := _emit_learning_metrics(metrics, result):
                log.warning("Failed to emit learning KPI metrics for %s: %s", profile, m_err)
                out["metrics_error"] = m_err

        if hasattr(self, "_learning_next_retry_time"):
            self._learning_consecutive_failures = 0
            self._learning_next_retry_time = 0.0
        out["success"] = True
        return out

    def get_learning_status(self) -> Dict[str, Any]:
        """Get night learning pipeline status."""
        if self._night_pipeline is None:
            return {"configured": False}
        last = self._night_pipeline.last_result()

        case_store = getattr(self._runtime, "case_store", None)
        if case_store is None:
            pending: Optional[int] = 0
        else:
            profile, profile_err = _resolve_learning_profile(self)
            pending = (
                _pending_count_profile(case_store, profile)
                if profile is not None and not profile_err
                else None
            )

        return {
            "configured": True,
            "running": self._night_pipeline.is_running,
            "total_cycles": len(self._night_pipeline._history),
            "pending_cases": pending,
            "scheduler": {
                "active": self._learning_scheduler_thread is not None
                    and self._learning_scheduler_thread.is_alive(),
                "interval_s": self._learning_scheduler_interval,
                "min_pending": self._learning_min_pending,
                "last_auto_trigger": self._last_auto_trigger_time,
                "consecutive_failures": self._learning_consecutive_failures,
                "next_retry_at": self._learning_next_retry_time,
            },
            "last_result": last.to_dict() if last else None,
            "pipeline_stats": self._night_pipeline.stats(),
        }

    # ── Proactive goals (Priority 3) ──────────────────────

    def check_proactive_goals(
        self,
        observations: Optional[Dict[str, float]] = None,
        threshold: float = 2.0,
    ) -> Dict[str, Any]:
        """Check world model for deviations and propose proactive goals."""
        try:
            goals = self._runtime.check_proactive_goals(
                observations=observations,
                threshold=threshold,
            )

            # Emit proactive goal metrics
            if self._metrics:
                for _ in goals:
                    self._metrics.record_proactive_goal()

            return {
                "goals_proposed": len(goals),
                "goal_ids": [g.goal_id for g in goals],
            }
        except Exception as e:
            self._error_count += 1
            return {"error": str(e)}

    # ── Capability confidence ─────────────────────────────

    def get_capability_confidence(self) -> Dict[str, Any]:
        """Get current capability confidence scores."""
        tracker = getattr(self._runtime, "capability_confidence", None)
        if tracker is None:
            return {"available": False}
        all_scores = tracker.get_all()
        lowest = tracker.get_lowest(5)
        improving, degrading = tracker.get_trends(3)
        return {
            "available": True,
            "scores": {k: round(v, 4) for k, v in all_scores.items()},
            "lowest": [{"capability": c, "confidence": round(v, 4)} for c, v in lowest],
            "improving": [{"capability": c, "delta": round(d, 4)} for c, d in improving],
            "degrading": [{"capability": c, "delta": round(d, 4)} for c, d in degrading],
        }

    # ── Prediction error ledger ─────────────────────────────

    def get_prediction_ledger_analysis(self) -> Dict[str, Any]:
        """Get prediction error ledger analysis."""
        ledger = getattr(self._runtime, "prediction_ledger", None)
        if ledger is None:
            return {"available": False}
        analysis = ledger.analyze()
        result = analysis.to_dict()
        result["available"] = True
        return result

    # ── User model (v3.3) ─────────────────────────────────

    def get_user_model(self) -> Dict[str, Any]:
        """Get lightweight user model from CognitiveGraph.

        Pending promises are derived from GoalEngine (source of truth),
        NOT from cached pending_promise_goal_ids on the user node.
        """
        user = self._runtime.world_model.get_user_entity()
        if user is None:
            return {"available": False}
        # GoalEngine is the source of truth for pending promises
        live_promises = []
        try:
            for g in self._runtime.goal_engine.get_promises_to_user():
                live_promises.append({
                    "goal_id": g.goal_id,
                    "description": g.description,
                    "priority": g.priority,
                    "status": g.status.value,
                })
        except Exception:
            pass
        return {
            "available": True,
            "interaction_count": user.get("interaction_count", 0),
            "explicit_correction_count": user.get("explicit_correction_count", 0),
            "verification_fail_count": user.get("verification_fail_count", 0),
            "promises_pending": live_promises,
            "preferred_language": user.get("preferred_language", ""),
            "last_interaction_at": user.get("last_interaction_at", 0.0),
            "last_user_correction_at": user.get("last_user_correction_at", 0.0),
        }

    # ── Safety cases (Priority 4) ─────────────────────────

    def get_safety_cases(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Get recent safety cases from the policy engine."""
        builder = getattr(self._runtime.policy_engine, "_safety_builder", None)
        if builder is None:
            return []
        return [c.to_dict() for c in builder.get_recent_cases(limit)]

    def get_safety_stats(self) -> Dict[str, Any]:
        """Get safety case statistics."""
        builder = getattr(self._runtime.policy_engine, "_safety_builder", None)
        if builder is None:
            return {"available": False}
        stats = builder.stats()
        stats["available"] = True
        return stats

    def stats(self) -> dict:
        return {
            "profile": self._profile,
            "requests": self._request_count,
            "errors": self._error_count,
            "is_running": self.is_running,
            "night_pipeline": self._night_pipeline is not None,
            "upstream_structured_request": self.upstream_structured_request_stats(),
        }

    # ── Phase 16A — upstream structured_request observability ──

    def upstream_structured_request_stats(self) -> Dict[str, Any]:
        """Aggregate counters for upstream structured_request derivation.

        Aggregate-only. No per-query state. No raw free-text. No
        per-solver explosion. Caller can read this for Reality View
        or other panels.
        """
        return {
            "derived_total": self._upstream_structured_requests_derived_total,
            "rejected_total": self._upstream_structured_requests_rejected_total,
            "skipped_total": self._upstream_structured_requests_skipped_total,
            "extractor_errors_total": self._upstream_extractor_errors_total,
            "rejection_counts_by_kind": dict(
                self._upstream_rejection_counts_by_kind,
            ),
        }

    def _record_upstream_extraction(self, kind: str) -> None:
        if kind == UPSTREAM_DERIVED:
            self._upstream_structured_requests_derived_total += 1
            return
        if kind in (UPSTREAM_SKIPPED, UPSTREAM_SKIPPED_BUILTIN_PRECEDENCE):
            self._upstream_structured_requests_skipped_total += 1
            return
        # Anything else is a rejection
        self._upstream_structured_requests_rejected_total += 1
        self._upstream_rejection_counts_by_kind[kind] = (
            self._upstream_rejection_counts_by_kind.get(kind, 0) + 1
        )
