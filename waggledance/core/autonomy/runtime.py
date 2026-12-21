# SPDX-License-Identifier: BUSL-1.1
"""
Autonomy Runtime — main entry point for the solver-first autonomy engine.

Integrates all Phase 1-6 components into a cohesive runtime:
  - GoalEngine: lifecycle management
  - Planner: capability chain building
  - SolverRouter: solver-first routing
  - PolicyEngine: deny-by-default evaluation
  - SafeActionBus: safe execution
  - Verifier: outcome validation
  - CaseTrajectoryBuilder: learning data capture
  - WorldModel: unified situation picture
  - WorkingMemory: short-term context
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional

from waggledance.core.actions.action_bus import SafeActionBus
from waggledance.core.autonomy import background_scheduler as bg
from waggledance.core.autonomy_growth.runtime_hint_extractor import (
    RESULT_DERIVED,
    derive_low_risk_autonomy_hint,
)
from waggledance.core.capabilities.registry import CapabilityRegistry
from waggledance.core.domain.autonomy import (
    Action,
    CapabilityCategory,
    Goal,
    QualityGrade,
)
from waggledance.core.goals.goal_engine import GoalEngine
from waggledance.core.learning.case_builder import CaseTrajectoryBuilder
from waggledance.core.memory.working_memory import WorkingMemory
from waggledance.core.planning.planner import Planner
from waggledance.core.policy.policy_engine import PolicyEngine
from waggledance.core.reasoning.solver_router import SolverRouter
from waggledance.core.reasoning.independent_check import check_solver_result
from waggledance.core.reasoning.verifier import Verifier
from waggledance.core.world.world_model import WorldModel

try:
    from waggledance.core.magma.audit_projector import AuditEntry
except ImportError:
    AuditEntry = None

log = logging.getLogger("waggledance.autonomy.runtime")


import concurrent.futures

_ASYNC_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="autonomy-async",
)


def _run_maybe_async(result):
    """If *result* is a coroutine, run it to completion and return the value."""
    if not inspect.isawaitable(result):
        return result
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        return asyncio.run(result)
    # Already inside an event loop — run in shared pool to avoid deadlock
    return _ASYNC_POOL.submit(asyncio.run, result).result()


def _runtime_receipt_nonnegative_int(value: Any) -> int:
    if type(value) is not int:
        return 0
    return max(value, 0)


def _make_adapter_executor(adapter):
    """Bridge adapter.execute(...) to ActionBus Executor(action) protocol.

    ActionBus calls ``executor(action: Action) -> dict``.
    Adapters expose ``adapter.execute(query=..., **kwargs) -> dict``.
    This bridge extracts the payload from the Action and forwards it.
    Handles both sync and async adapter.execute() transparently.
    """

    def executor(action: Action) -> Dict[str, Any]:
        payload = action.payload or {}
        # Try full payload as kwargs (most flexible — works for
        # specialized adapters that accept metric=, entity=, etc.)
        try:
            result = adapter.execute(**payload)
        except TypeError:
            # Fallback: positional query string (MathSolverAdapter etc.)
            query = payload.get("query", "")
            result = adapter.execute(query)
        return _run_maybe_async(result)

    return executor


def _is_solver_category(capability: Any) -> bool:
    """Solver answers (SOLVE/DETECT) are subject to the independent check."""
    return getattr(capability, "category", None) in (
        CapabilityCategory.SOLVE, CapabilityCategory.DETECT,
    )


# Capabilities that have an independent answer check (independent_check.py).
# Other SOLVE/DETECT capabilities keep the established field-check contract
# and are recorded with independent_check "not_available".
INDEPENDENTLY_CHECKED_CAPABILITIES = frozenset({"solve.math", "solve.symbolic"})
NO_INDEPENDENT_CHECK = "not_available"


def _independent_check_status(verifier_result: Any) -> Optional[str]:
    details = getattr(verifier_result, "details", None) or {}
    return details.get("independent_check")


class AutonomyRuntime:
    """
    Main autonomy runtime that orchestrates all components.

    Two primary call paths:
      1. handle_query() — single query → solver-first → response
      2. execute_mission() — goal → plan → execute → verify
    """

    def __init__(
        self,
        profile: str = "DEFAULT",
        world_model: Optional[WorldModel] = None,
        capability_registry: Optional[CapabilityRegistry] = None,
        policy_engine: Optional[PolicyEngine] = None,
        goal_engine: Optional[GoalEngine] = None,
        planner: Optional[Planner] = None,
        solver_router: Optional[SolverRouter] = None,
        verifier: Optional[Verifier] = None,
        case_builder: Optional[CaseTrajectoryBuilder] = None,
        working_memory: Optional[WorkingMemory] = None,
        resource_kernel=None,
        enable_magma: bool = True,
        enable_persistence: bool = True,
        enable_hex_canary_mirror: bool = False,
        runtime_receipt_sink: Optional[Callable[[dict[str, Any]], Any]] = None,
        night_procedures_path: Optional[str] = "data/night_procedures.db",
    ):
        self.profile = profile
        self.runtime_receipt_sink = runtime_receipt_sink
        self._runtime_receipt_handle_query_total = 0
        self._runtime_receipt_solver_trace_present_total = 0
        self._runtime_receipt_sink_not_configured_total = 0
        self._runtime_receipt_attempt_total = 0
        self._runtime_receipt_success_total = 0
        self._runtime_receipt_failure_total = 0
        self._runtime_receipt_verifier_ok_total = 0
        self._runtime_receipt_verifier_not_ok_total = 0
        self._runtime_receipt_verified_query_total = 0
        self._runtime_receipt_receipt_count_total = 0
        self._runtime_receipt_last_solver_trace_count = 0
        self._runtime_receipt_last_result_present = False
        self._runtime_receipt_last_verifier_ok = False
        self._runtime_receipt_last_receipt_count = 0
        self._deterministic_route_attempt_total = 0
        self._deterministic_route_selected_total = 0
        self._deterministic_route_fallback_total = 0
        self._deterministic_builtin_verified_success_total = 0
        self._deterministic_hint_skipped_builtin_precedence_total = 0
        self._deterministic_last_selected_count = 0
        self._deterministic_last_fallback_used = False
        self._deterministic_last_builtin_solver_succeeded = False

        # Core components — let WorldModel use _UNSET sentinel for proper
        # CognitiveGraph lazy-init when persistence is enabled. Dry-run-safe
        # callers can disable persistence to avoid implicit data/*.db writes.
        if world_model is not None:
            self.world_model = world_model
        elif enable_persistence:
            self.world_model = WorldModel(profile=profile)
        else:
            from waggledance.core.world.baseline_store import BaselineStore
            self.world_model = WorldModel(
                cognitive_graph=None,
                baseline_store=BaselineStore(":memory:"),
                profile=profile,
            )
        self.capability_registry = capability_registry or CapabilityRegistry()
        self.policy_engine = policy_engine or PolicyEngine(profile=profile)
        self.action_bus = SafeActionBus(self.policy_engine)
        self.goal_engine = goal_engine or GoalEngine(profile=profile)
        self.planner = planner or Planner(registry=self.capability_registry)
        self.working_memory = working_memory or WorkingMemory()
        self.solver_router = solver_router or SolverRouter(
            registry=self.capability_registry,
            working_memory=self.working_memory,
        )
        self.verifier = verifier or Verifier()
        self.case_builder = case_builder or CaseTrajectoryBuilder(profile=profile)

        # GraphBuilder — records query→capability relationships
        self.graph_builder = None
        try:
            from waggledance.core.world.graph_builder import GraphBuilder
            if self.world_model.graph is not None:
                self.graph_builder = GraphBuilder(self.world_model.graph)
                self.graph_builder.ensure_capability_nodes(self.capability_registry)
        except Exception as exc:
            log.debug("GraphBuilder unavailable: %s", exc)

        # Seed self-entity in the CognitiveGraph
        if self.world_model.graph is not None:
            self.world_model.ensure_self_entity(profile=profile)

        # Seed user entity (v3.3)
        if self.world_model.graph is not None:
            self.world_model.ensure_user_entity()

        # Executor binding
        self._query_count = 0
        # Hex-mesh canary mirror (opt-in, read-only; storyboard slice 2):
        # bounded buffer of mesh-vs-production route comparisons. OFF by
        # default -> zero behaviour change unless explicitly enabled.
        # Strict identity check: only literal True enables (never coercion).
        self._canary_mirror_enabled = enable_hex_canary_mirror is True
        self._canary_comparisons: deque = deque(maxlen=256)
        self._canary_mirror_failures = 0
        self._graph_health_logged = False
        self._executor_count = 0
        try:
            from waggledance.bootstrap.capability_loader import bind_executors
            self._executor_count = bind_executors(self.capability_registry)
        except Exception as exc:
            log.debug("Capability loader unavailable: %s", exc)

        # Wire registry executors → action bus (bridge adapter interface)
        for cap_id in self.capability_registry.executor_ids():
            adapter = self.capability_registry.get_executor(cap_id)
            if adapter is not None:
                self.action_bus.register_executor(
                    cap_id, _make_adapter_executor(adapter)
                )

        # MAGMA adapters (audit, event log, trust)
        self.audit = None
        self.event_log = None
        self.trust = None
        if enable_magma:
            try:
                from waggledance.core.magma.audit_projector import AuditProjector
                self.audit = AuditProjector()
            except Exception as exc:
                log.debug("AuditProjector unavailable: %s", exc)
            try:
                from waggledance.core.magma.event_log_adapter import EventLogAdapter
                self.event_log = EventLogAdapter()
            except Exception as exc:
                log.debug("EventLogAdapter unavailable: %s", exc)
            try:
                from waggledance.core.magma.trust_adapter import TrustAdapter
                self.trust = TrustAdapter()
            except Exception as exc:
                log.debug("TrustAdapter unavailable: %s", exc)
        self.replay = None
        if enable_magma:
            try:
                from waggledance.core.magma.replay_engine import ReplayAdapter
                self.replay = ReplayAdapter()
            except Exception as exc:
                log.debug("ReplayAdapter unavailable: %s", exc)
        self.provenance = None
        if enable_magma:
            try:
                from waggledance.core.magma.provenance import ProvenanceAdapter
                self.provenance = ProvenanceAdapter()
            except Exception as exc:
                log.debug("ProvenanceAdapter unavailable: %s", exc)

        # Persistence adapters
        self.world_store = None
        self.procedural_store = None
        self.case_store = None
        self.verifier_store = None
        if enable_persistence:
            try:
                from waggledance.adapters.persistence.sqlite_world_store import SQLiteWorldStore
                self.world_store = SQLiteWorldStore()
            except Exception as exc:
                log.debug("SQLiteWorldStore unavailable: %s", exc)
            try:
                from waggledance.adapters.persistence.sqlite_procedural_store import SQLiteProceduralStore
                self.procedural_store = SQLiteProceduralStore()
            except Exception as exc:
                log.debug("SQLiteProceduralStore unavailable: %s", exc)
            try:
                from waggledance.adapters.persistence.sqlite_case_store import SQLiteCaseStore
                self.case_store = SQLiteCaseStore()
            except Exception as exc:
                log.debug("SQLiteCaseStore unavailable: %s", exc)
            try:
                from waggledance.adapters.persistence.sqlite_verifier_store import SQLiteVerifierStore
                self.verifier_store = SQLiteVerifierStore()
            except Exception as exc:
                log.debug("SQLiteVerifierStore unavailable: %s", exc)

        # Domain capsule (profile-specific reasoning config)
        self.capsule = None
        try:
            from core.domain_capsule import DomainCapsule
            self.capsule = DomainCapsule.load(profile.lower())
        except Exception as exc:
            log.debug("DomainCapsule unavailable for %s: %s", profile, exc)

        magma_ok = any([self.audit, self.event_log, self.trust, self.replay, self.provenance])
        persist_ok = any([self.world_store, self.procedural_store,
                          self.case_store, self.verifier_store])
        log.info(
            "%d executors bound, MAGMA: %s, persistence: %s, capsule: %s",
            self._executor_count,
            "yes" if magma_ok else "no",
            "yes" if persist_ok else "no",
            self.capsule.domain if self.capsule else "none",
        )

        self._night_procedures_path = night_procedures_path if enable_persistence else None
        self._night_pipeline = None  # lazy-initialized on first night learning run

        # Prediction Error Ledger + Capability Confidence
        self.prediction_ledger = None
        self.capability_confidence = None
        if enable_persistence:
            try:
                from waggledance.core.learning.prediction_error_ledger import PredictionErrorLedger
                self.prediction_ledger = PredictionErrorLedger()
            except Exception as exc:
                log.debug("PredictionErrorLedger unavailable: %s", exc)
            try:
                from waggledance.core.learning.capability_confidence import CapabilityConfidenceTracker
                self.capability_confidence = CapabilityConfidenceTracker()
            except Exception as exc:
                log.debug("CapabilityConfidenceTracker unavailable: %s", exc)

        # ResourceKernel + AdmissionControl (load management)
        self.resource_kernel = None
        self.admission_control = None
        try:
            from waggledance.core.autonomy.resource_kernel import (
                AdmissionControl,
                ResourceKernel,
            )
            self.resource_kernel = resource_kernel or ResourceKernel()
            self.admission_control = AdmissionControl(kernel=self.resource_kernel)
        except Exception as exc:
            log.debug("ResourceKernel unavailable: %s", exc)

        # ResourceGuard — OOM protection + throttling
        self.resource_guard = None
        try:
            from core.resource_guard import ResourceGuard
            self.resource_guard = ResourceGuard()
        except Exception as exc:
            log.debug("ResourceGuard unavailable: %s", exc)

        self._started = False
        log.info("AutonomyRuntime initialised (profile=%s)", profile)

    # ── Lifecycle ─────────────────────────────────────────

    def start(self):
        """Start the runtime."""
        if self.resource_kernel:
            self.resource_kernel.start()
        self._started = True
        log.info("AutonomyRuntime started")

    def stop(self):
        """Stop the runtime and persist state."""
        self._started = False
        if self.resource_kernel:
            self.resource_kernel.stop()
        self.world_model.save()
        for store_name in ("world_store", "procedural_store",
                           "case_store", "verifier_store"):
            store = getattr(self, store_name, None)
            if store:
                self._persist_safe(f"close.{store_name}", store.close)
        _ASYNC_POOL.shutdown(wait=False)
        log.info("AutonomyRuntime stopped")

    @property
    def is_running(self) -> bool:
        return self._started

    # ── MAGMA helpers ─────────────────────────────────────

    def _magma_safe(self, label: str, fn, *args, **kwargs):
        """Call a MAGMA adapter method safely — never break the hot path."""
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            log.debug("MAGMA %s failed: %s", label, exc)
            return None

    def _persist_safe(self, label: str, fn, *args, **kwargs):
        """Call a persistence adapter method safely — never break the hot path."""
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            log.debug("Persist %s failed: %s", label, exc)
            return None

    def _canary_mirror_safe(self, query: str, intent: str, route_result) -> None:
        """Mirror one production routing decision through the hex mesh.

        Read-only shadow comparison (storyboard slice 2): records what the
        mesh WOULD have decided next to what production routing DID decide.
        The production decision is never altered, and a mirror failure must
        never break the query path (fail-open isolation, counted).
        """
        try:
            from waggledance.core.hex_topology.canary_mirror import (
                build_canary_route_comparison,
            )

            selected = route_result.selection.selected
            if (
                route_result.autonomy_consult is not None
                and route_result.autonomy_served
            ):
                consult = route_result.autonomy_consult
                capability_id = (
                    f"autonomy_consult:{consult.solver_name or 'served'}"
                )
                quality_path = "autonomy_consult"
            elif selected:
                capability_id = selected[0].capability_id
                quality_path = str(route_result.quality_path)
            else:
                capability_id = "none"
                quality_path = "bronze"
            self._canary_comparisons.append(
                build_canary_route_comparison(
                    query=query,
                    intent=intent,
                    production_capability_id=capability_id,
                    quality_path=quality_path,
                )
            )
        except Exception as exc:  # noqa: BLE001 — never break the hot path
            self._canary_mirror_failures += 1
            log.debug("hex canary mirror failed; ignored: %r", exc)

    def hex_canary_mirror_snapshot(self) -> dict[str, Any]:
        """Read-only digest-bound aggregate of the canary mirror buffer.

        Grants no authority and changes no routing; the report is
        re-derivable from the recorded comparisons (fail-closed aggregation
        in ``summarize_canary_mirror``).
        """
        from waggledance.core.hex_topology.canary_mirror import (
            summarize_canary_mirror,
        )

        return {
            "enabled": self._canary_mirror_enabled,
            "mirror_failure_count": self._canary_mirror_failures,
            "report": summarize_canary_mirror(list(self._canary_comparisons)),
        }

    def _record_query_runtime_receipt(
        self,
        *,
        query: str,
        context: Dict[str, Any],
        intent: str,
        quality_path: str,
        primary_cap,
        action: Action,
        action_result,
        verifier_result,
        snapshot_before,
        case,
        elapsed_ms: float,
        result_keys: list[str],
        solver_call_trace: list[dict[str, Any]] | None = None,
    ):
        """Emit an opt-in sanitized runtime summary receipt."""
        self._runtime_receipt_handle_query_total += 1
        solver_trace_count = len(solver_call_trace or [])
        self._runtime_receipt_last_solver_trace_count = solver_trace_count
        if solver_trace_count > 0:
            self._runtime_receipt_solver_trace_present_total += 1

        if self.runtime_receipt_sink is None:
            self._runtime_receipt_sink_not_configured_total += 1
            self._runtime_receipt_last_result_present = False
            self._runtime_receipt_last_verifier_ok = False
            self._runtime_receipt_last_receipt_count = 0
            return None
        from waggledance.core.magma.runtime_summary_receipt import (
            build_handle_query_runtime_summary,
        )

        summary = build_handle_query_runtime_summary(
            query=query,
            context=context,
            profile=self.profile,
            intent=intent,
            quality_path=quality_path,
            capability_id=primary_cap.capability_id,
            action_id=action.action_id,
            approved=action_result.decision.approved,
            executed=action_result.executed,
            needs_approval=action_result.decision.needs_approval,
            decision_reason=action_result.decision.reason or "",
            elapsed_ms=elapsed_ms,
            snapshot_id=snapshot_before.snapshot_id,
            case_id=f"case:autonomy_runtime:{case.trajectory_id}",
            verifier_passed=(
                verifier_result.passed if verifier_result is not None else None
            ),
            verifier_confidence=(
                verifier_result.confidence if verifier_result is not None else None
            ),
            result_keys=result_keys,
            solver_call_trace=solver_call_trace,
        )
        self._runtime_receipt_attempt_total += 1
        try:
            receipt = self.runtime_receipt_sink(summary)
        except Exception:
            self._runtime_receipt_failure_total += 1
            self._runtime_receipt_last_result_present = False
            self._runtime_receipt_last_verifier_ok = False
            self._runtime_receipt_last_receipt_count = 0
            raise
        self._runtime_receipt_success_total += 1
        self._runtime_receipt_last_result_present = receipt is not None
        verifier_report = (
            receipt.get("verifier_report", {}) if isinstance(receipt, dict) else {}
        )
        verifier_ok = (
            verifier_report.get("ok") is True
            if isinstance(verifier_report, dict)
            else False
        )
        receipt_count = 0
        verifier_receipt_count = 0
        if isinstance(receipt, dict) and "receipt_count" in receipt:
            receipt_count = _runtime_receipt_nonnegative_int(
                receipt.get("receipt_count")
            )
        if isinstance(verifier_report, dict) and "receipt_count" in verifier_report:
            verifier_receipt_count = _runtime_receipt_nonnegative_int(
                verifier_report.get("receipt_count")
            )
        if (
            not verifier_ok
            or receipt_count == 0
            or receipt_count != verifier_receipt_count
        ):
            receipt_count = 0
        self._runtime_receipt_last_verifier_ok = verifier_ok
        self._runtime_receipt_last_receipt_count = receipt_count
        self._runtime_receipt_receipt_count_total += receipt_count
        if verifier_ok:
            self._runtime_receipt_verifier_ok_total += 1
            if receipt_count > 0:
                self._runtime_receipt_verified_query_total += 1
        else:
            self._runtime_receipt_verifier_not_ok_total += 1
        return receipt

    def runtime_receipt_metrics_snapshot(self) -> Dict[str, Any]:
        """Return payload-free, process-local runtime receipt counters.

        ``coverage_ratio`` counts finalized queries only when the receipt sink
        returned a strictly verified, non-empty receipt result.  Sink transport
        success alone is not receipt coverage.  These counters are operational
        process data, not named-window or ``claim_safe`` evidence.
        """
        total = self._runtime_receipt_handle_query_total
        solver_trace_total = self._runtime_receipt_solver_trace_present_total
        success_total = self._runtime_receipt_success_total
        verifier_ok_total = self._runtime_receipt_verifier_ok_total
        verified_query_total = self._runtime_receipt_verified_query_total
        verifier_attempt_total = (
            verifier_ok_total + self._runtime_receipt_verifier_not_ok_total
        )
        route_attempt_total = self._deterministic_route_attempt_total
        route_selected_total = self._deterministic_route_selected_total
        builtin_success_total = self._deterministic_builtin_verified_success_total
        return {
            "sink_configured": self.runtime_receipt_sink is not None,
            "handle_query_total": total,
            "solver_trace_present_total": solver_trace_total,
            "sink_not_configured_total": self._runtime_receipt_sink_not_configured_total,
            "attempt_total": self._runtime_receipt_attempt_total,
            "success_total": success_total,
            "failure_total": self._runtime_receipt_failure_total,
            "verifier_ok_total": verifier_ok_total,
            "verifier_not_ok_total": self._runtime_receipt_verifier_not_ok_total,
            "verified_receipt_query_total": verified_query_total,
            "receipt_count_total": self._runtime_receipt_receipt_count_total,
            "last_solver_trace_count": self._runtime_receipt_last_solver_trace_count,
            "last_result_present": self._runtime_receipt_last_result_present,
            "last_verifier_ok": self._runtime_receipt_last_verifier_ok,
            "last_receipt_count": self._runtime_receipt_last_receipt_count,
            "coverage_ratio": (verified_query_total / total) if total else 0.0,
            "solver_trace_presence_ratio": (
                solver_trace_total / total if total else 0.0
            ),
            "verifier_ok_ratio": (
                verifier_ok_total / verifier_attempt_total
                if verifier_attempt_total
                else 0.0
            ),
            "deterministic_route_attempt_total": route_attempt_total,
            "deterministic_route_selected_total": route_selected_total,
            "deterministic_route_fallback_total": (
                self._deterministic_route_fallback_total
            ),
            "deterministic_builtin_verified_success_total": builtin_success_total,
            "deterministic_hint_skipped_builtin_precedence_total": (
                self._deterministic_hint_skipped_builtin_precedence_total
            ),
            "deterministic_last_selected_count": (
                self._deterministic_last_selected_count
            ),
            "deterministic_last_fallback_used": (
                self._deterministic_last_fallback_used
            ),
            "deterministic_last_builtin_solver_succeeded": (
                self._deterministic_last_builtin_solver_succeeded
            ),
            "deterministic_selected_ratio": (
                route_selected_total / route_attempt_total
                if route_attempt_total
                else 0.0
            ),
            "deterministic_builtin_success_ratio": (
                builtin_success_total / route_attempt_total
                if route_attempt_total
                else 0.0
            ),
            "default_runtime_receipt_emission_changed": False,
            "runtime_authority_changed": False,
            "payloads_exported_by_metrics": False,
        }

    def _record_mission_lifecycle_audit(self, event: dict[str, Any]) -> None:
        """Project a mission-queue lifecycle event into MAGMA audit."""
        if not self.audit or AuditEntry is None:
            return
        payload = dict(event)
        event_type = str(payload.pop("event_type", "mission.lifecycle_changed"))
        mission_id = str(payload.get("mission_id") or "")
        self._magma_safe(
            "audit.mission.lifecycle",
            self.audit.record,
            AuditEntry(
                event_type=event_type,
                payload=payload,
                goal_id=mission_id,
            ),
        )

    def _record_mission_lifecycle_replay(self, event: dict[str, Any]) -> None:
        """Project a mission-queue lifecycle event into MAGMA replay."""
        if not self.replay:
            return
        payload = dict(event)
        event_type = str(payload.pop("event_type", "mission.lifecycle_changed"))
        mission_id = str(payload.get("mission_id") or "")
        self._magma_safe(
            "replay.mission.lifecycle",
            self.replay.record_mission_event,
            mission_id,
            event_type,
            payload=payload,
            step_order=0,
        )

    def schedule_missions(self, *,
                          state,
                          missions,
                          hard_rules,
                          adaptive_rules=(),
                          max_dispatched: int = 20) -> bg.DispatchReport:
        """Schedule mission-queue entries through runtime observability.

        This wraps the Phase 9 scheduler and records lifecycle transitions to
        MAGMA sinks when they are available. It does not execute missions.
        """
        audit_sink = (
            self._record_mission_lifecycle_audit
            if self.audit and AuditEntry is not None else None
        )
        replay_sink = self._record_mission_lifecycle_replay if self.replay else None
        return bg.schedule_one_tick(
            state=state,
            missions=missions,
            hard_rules=hard_rules,
            adaptive_rules=adaptive_rules,
            max_dispatched=max_dispatched,
            lifecycle_audit_sink=audit_sink,
            lifecycle_replay_sink=replay_sink,
        )

    # ── Query path ────────────────────────────────────────

    def handle_query(
        self,
        query: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Main query path: query → solver-first → response.

        Steps:
          1. Intent classification
          2. World model context enrichment
          3. Capability selection (solver-first, LLM-last)
          4. Policy check
          5. Execution
          6. Verification
          7. Case trajectory recording
        """
        context = context or {}
        t0 = time.time()

        # 0. Admission check (resource-gated)
        if self.admission_control:
            from waggledance.core.autonomy.resource_kernel import AdmissionDecision
            admission = self.admission_control.check(work_type="query")
            if admission.decision == AdmissionDecision.REJECT:
                return {
                    "intent": "unknown",
                    "error": f"Rejected: {admission.reason}",
                    "deferred": False,
                    "elapsed_ms": round((time.time() - t0) * 1000, 2),
                }
            elif admission.decision == AdmissionDecision.DEFER:
                return {
                    "intent": "unknown",
                    "error": f"Deferred: {admission.reason}",
                    "deferred": True,
                    "wait_ms": admission.wait_ms,
                    "elapsed_ms": round((time.time() - t0) * 1000, 2),
                }

        # ResourceGuard — OOM protection
        if self.resource_guard:
            if self.resource_guard.is_critical():
                self.resource_guard.trigger_emergency_gc()
                log.warning("ResourceGuard: critical memory — emergency GC triggered")

        # Track task start for load management
        if self.resource_kernel:
            self.resource_kernel.record_task_start()

        # 1. Intent classification
        intent = SolverRouter.classify_intent(query)

        # 1b. Capsule decision matching (enriches context for routing)
        capsule_match = None
        if self.capsule:
            try:
                capsule_match = self.capsule.match_decision(query)
                if capsule_match:
                    context["capsule_decision"] = capsule_match.decision_id
                    context["capsule_layer"] = capsule_match.layer
                    context["capsule_confidence"] = capsule_match.confidence
            except Exception as exc:
                log.debug("Capsule match failed: %s", exc)

        # 2. World model enrichment
        snapshot_before = self.world_model.take_snapshot()
        context["profile"] = self.profile

        # Persist: save snapshot_before
        if self.world_store:
            self._persist_safe("world.snapshot_before",
                self.world_store.save_snapshot,
                snapshot_before.snapshot_id,
                snapshot_before.to_dict(),
                profile=self.profile,
                source_type="observed")

        # 2c. Phase 15 — deterministic runtime hint extractor.
        # When the caller's structured_request payload describes a
        # low-risk-family-shaped query, derive an autonomy consult
        # hint and drop it into context. The default SolverRouter
        # (no autonomy_consult wired) ignores the hint, so callers
        # without the consult lane see no behaviour change.
        # Failures here MUST NOT break the production path.
        try:
            if context.get("builtin_solver_succeeded") is True:
                context.pop("low_risk_autonomy_query", None)
                context["low_risk_autonomy_hint_kind"] = (
                    "skipped_builtin_precedence"
                )
                self._deterministic_hint_skipped_builtin_precedence_total += 1
            else:
                hint_result = derive_low_risk_autonomy_hint(query, context)
                if hint_result.kind == RESULT_DERIVED and hint_result.hint is not None:
                    context["low_risk_autonomy_query"] = dict(hint_result.hint)
                    context["low_risk_autonomy_hint_kind"] = "derived"
                else:
                    context["low_risk_autonomy_hint_kind"] = hint_result.kind
        except Exception as exc:  # noqa: BLE001 — never break runtime
            log.debug("hint extractor raised; ignored: %r", exc)
            context["low_risk_autonomy_hint_kind"] = "extractor_error"

        # 3. Capability selection
        route_result = self.solver_router.route(intent, query, context)
        selected_caps = list(route_result.selection.selected or [])
        fallback_used = bool(getattr(route_result.selection, "fallback_used", False))
        self._deterministic_route_attempt_total += 1
        self._deterministic_last_selected_count = len(selected_caps)
        self._deterministic_last_fallback_used = fallback_used
        self._deterministic_last_builtin_solver_succeeded = False
        if selected_caps:
            self._deterministic_route_selected_total += 1
        if fallback_used:
            self._deterministic_route_fallback_total += 1

        # MAGMA: record capability selection
        if self.audit and AuditEntry is not None:
            cap_ids = [c.capability_id for c in route_result.selection.selected]
            primary_cap_id = cap_ids[0] if cap_ids else ""
            solver_call_trace = list(
                getattr(route_result, "solver_call_trace", []) or []
            )
            self._magma_safe("audit.capability_selected", self.audit.record,
                AuditEntry(
                    event_type="capability.selected",
                    payload={"intent": intent, "capabilities": cap_ids,
                             "quality_path": route_result.quality_path,
                             "cap_id": primary_cap_id,
                             "solver_call_trace": solver_call_trace},
                    capability_id=primary_cap_id,
                ))

        # Hex-mesh canary mirror (opt-in, read-only; storyboard slice 2):
        # placed BEFORE the consult/no-capability early returns so every
        # routed query is mirrored. Fail-open — never affects the path.
        if self._canary_mirror_enabled:
            self._canary_mirror_safe(query, intent, route_result)

        # 3b. Phase 15 — if the autonomy consult lane served the query,
        # surface it as the response. Built-in solver precedence is
        # preserved: the consult only fires inside SolverRouter.route
        # when selection.fallback_used is True. A served consult means
        # the deterministic low-risk lane returned a usable answer
        # before any LLM fallback would have kicked in.
        if (
            route_result.autonomy_consult is not None
            and route_result.autonomy_served
        ):
            consult = route_result.autonomy_consult
            return {
                "intent": intent,
                "quality_path": "autonomy_consult",
                "response": consult.output,
                "autonomy_consult": {
                    "served": True,
                    "source": consult.source,
                    "solver_name": consult.solver_name,
                    "solver_id": consult.solver_id,
                    "artifact_id": consult.artifact_id,
                },
                "low_risk_autonomy_hint_kind": context.get(
                    "low_risk_autonomy_hint_kind"
                ),
                "elapsed_ms": round((time.time() - t0) * 1000, 2),
            }

        # 4. Create action for first selected capability
        if not route_result.selection.selected:
            response = {
                "intent": intent,
                "quality_path": "bronze",
                "response": None,
                "error": "No capabilities available",
                "elapsed_ms": round((time.time() - t0) * 1000, 2),
            }
            # Surface autonomy_consult miss/skip outcome for observability
            if route_result.autonomy_consult is not None:
                response["autonomy_consult"] = {
                    "served": False,
                    "source": route_result.autonomy_consult.source,
                    "miss_reason": route_result.autonomy_consult.miss_reason,
                }
            response["low_risk_autonomy_hint_kind"] = context.get(
                "low_risk_autonomy_hint_kind"
            )
            return response

        primary_cap = route_result.selection.selected[0]
        action = Action(
            capability_id=primary_cap.capability_id,
            payload={"query": query},
        )

        # 5. Submit through action bus (policy + execution)
        action_result = self.action_bus.submit(
            action, primary_cap,
            quality_path=route_result.quality_path,
            context=context,
        )

        # MAGMA: record policy decision + action outcome
        decision_str = "approved" if action_result.decision.approved else "denied"
        if self.audit:
            self._magma_safe("audit.policy", self.audit.record_policy_decision,
                action.action_id, decision_str,
                reason=action_result.decision.reason or "")
            action_status = "executed" if action_result.executed else "denied"
            self._magma_safe("audit.action", self.audit.record_action_event,
                action.action_id, action_status,
                capability_id=primary_cap.capability_id)
        if self.event_log:
            self._magma_safe("event_log.policy", self.event_log.log_policy_decision,
                action.action_id, decision_str,
                reason=action_result.decision.reason or "")

        # 6. Verification (if executed)
        verifier_result = None
        if action_result.executed:
            verifier_result = self._verify_capability_result(
                primary_cap, query, action_result.result,
            )
            # MAGMA: record verification outcome
            if self.audit and verifier_result and AuditEntry is not None:
                if verifier_result.passed:
                    v_status = "passed"
                elif verifier_result.unverified:
                    v_status = "unverified"
                else:
                    v_status = "failed"
                self._magma_safe("audit.verification", self.audit.record,
                    AuditEntry(
                        event_type=f"verification.{v_status}",
                        payload={"confidence": verifier_result.confidence,
                                 "independent_check": _independent_check_status(
                                     verifier_result)},
                        action_id=action.action_id,
                        capability_id=primary_cap.capability_id,
                    ))

        # Persist: save verifier result (with the independent check status,
        # which to_dict does not carry)
        if self.verifier_store and verifier_result:
            stored_verdict = verifier_result.to_dict()
            if _independent_check_status(verifier_result) is not None:
                stored_verdict["independent_check"] = _independent_check_status(
                    verifier_result)
            self._persist_safe("verifier.result",
                self.verifier_store.save_result,
                stored_verdict,
                action_id=action.action_id,
                capability_id=primary_cap.capability_id)

        verified_ok = verifier_result.passed if verifier_result else False
        if (
            not fallback_used
            and action_result.executed
            and verified_ok
        ):
            already_skipped_builtin_precedence = (
                context.get("low_risk_autonomy_hint_kind")
                == "skipped_builtin_precedence"
            )
            context["builtin_solver_succeeded"] = True
            context.pop("low_risk_autonomy_query", None)
            context["low_risk_autonomy_hint_kind"] = (
                "skipped_builtin_precedence"
            )
            self._deterministic_builtin_verified_success_total += 1
            self._deterministic_last_builtin_solver_succeeded = True
            if not already_skipped_builtin_precedence:
                self._deterministic_hint_skipped_builtin_precedence_total += 1

        # 6b. Record prediction error + update capability confidence
        unverified = bool(verifier_result is not None and verifier_result.unverified)
        if action_result.executed:
            v_confidence = verifier_result.confidence if verifier_result else 0.0
            if self.prediction_ledger and not unverified:
                self._persist_safe("ledger.record",
                    self.prediction_ledger.record,
                    query_id=action.action_id,
                    solver_used=primary_cap.capability_id,
                    verified=verified_ok,
                    confidence=v_confidence,
                    intent=intent)
            # Capability confidence moves only on evidence about the answer:
            # a verified answer raises it, a rejected one (including a
            # self-reported failure such as R3) lowers it. It stays unchanged
            # when the answer is explicitly unverified, or when the solver
            # independently had nothing to evaluate (its adapter cannot
            # handle the query, e.g. the R1 missing model): the router's
            # precondition was wrong, not the capability.
            no_evaluable_input = not self._adapter_can_handle(
                primary_cap.capability_id, query
            )
            if (
                self.capability_confidence
                and not unverified
                and not no_evaluable_input
            ):
                self._persist_safe("confidence.update",
                    self.capability_confidence.update,
                    primary_cap.capability_id, verified_ok)
                # Sync confidence scores to solver_router for tiebreaking
                conf_all = self.capability_confidence.get_all()
                self.solver_router.set_capability_confidence(conf_all)
                # Sync to self-entity in CognitiveGraph
                self._persist_safe("confidence.sync_self_entity",
                    self.capability_confidence.sync_to_self_entity,
                    self.world_model)

            # 6b-ii. Track verification failures on user entity (v3.3)
            if (
                not verified_ok
                and not unverified
                and self.world_model.graph is not None
            ):
                user_ent = self.world_model.get_user_entity()
                if user_ent:
                    self._persist_safe("user_entity.vfail",
                        self.world_model.update_user_entity,
                        verification_fail_count=user_ent.get("verification_fail_count", 0) + 1)

        # 7. Case trajectory
        case = self.case_builder.build(
            query=query,
            intent=intent,
            capabilities=route_result.selection.selected,
            actions=[action],
            verifier_result=verifier_result,
            snapshot_before=snapshot_before,
        )
        # Keep the independent check status on the saved case; to_dict does
        # not carry details, and grading does not read this key.
        if _independent_check_status(verifier_result) is not None:
            case.verifier_result["independent_check"] = _independent_check_status(
                verifier_result)

        # MAGMA: record case + trust + provenance
        if self.audit:
            self._magma_safe("audit.case", self.audit.record_case,
                case.trajectory_id, case.quality_grade.value,
                detail={"intent": intent, "capability": primary_cap.capability_id})
        if self.event_log:
            self._magma_safe("event_log.case", self.event_log.log_case_trajectory,
                case.trajectory_id, case.quality_grade.value,
                intent=intent, capability=primary_cap.capability_id)
        if self.trust and not unverified:
            self._magma_safe("trust.capability", self.trust.record_observation,
                "capability", primary_cap.capability_id,
                success=action_result.executed and verified_ok,
                quality_path=route_result.quality_path)
        if self.provenance:
            if verified_ok and _independent_check_status(verifier_result) != NO_INDEPENDENT_CHECK:
                src = "confirmed_by_verifier"
            elif verified_ok or unverified:
                # field checks only, or explicitly unverified: never
                # recorded as confirmed
                src = "inferred_by_solver"
            else:
                src = "proposed_by_llm"
            conf = verifier_result.confidence if verifier_result else 0.5
            self._magma_safe("provenance.case", self.provenance.record_provenance,
                fact_id=f"case:{case.trajectory_id}",
                source_type=src,
                capability_id=primary_cap.capability_id,
                quality_grade=case.quality_grade.value,
                confidence=conf)

        # 8. Record in CognitiveGraph
        if self.graph_builder:
            self._magma_safe("graph.record", self.graph_builder.record,
                query=query, intent=intent,
                capability_id=primary_cap.capability_id,
                executed=action_result.executed,
                quality_grade=case.quality_grade.value,
                quality_path=route_result.quality_path)

        # 8b. Update graph with entity + confidence from verifier
        if self.graph_builder and self.world_model.graph is not None:
            self._update_graph_from_result(
                query, intent, primary_cap.capability_id,
                action_result, verifier_result,
            )

        # Persist: save case trajectory
        if self.case_store:
            self._persist_safe("case.trajectory",
                self.case_store.save_case,
                case.to_dict(),
                intent=intent,
                elapsed_ms=round((time.time() - t0) * 1000, 2))

        # Graph health check — log once after 10 queries
        self._query_count += 1
        if self._query_count == 10 and not self._graph_health_logged:
            self._graph_health_logged = True
            self._check_graph_health()

        # 6c. Update user entity (v3.3)
        if self.world_model.graph is not None:
            promise_ids = [g.goal_id for g in self.goal_engine.get_promises_to_user()]
            user_ent = self.world_model.get_user_entity()
            old_interactions = user_ent.get("interaction_count", 0) if user_ent else 0
            self._persist_safe("user_entity.update",
                self.world_model.update_user_entity,
                interaction_count=old_interactions + 1,
                last_interaction_at=time.time(),
                pending_promise_goal_ids=promise_ids,
                last_promise_sync_at=time.time())

        elapsed = round((time.time() - t0) * 1000, 2)

        # Track task end for load management
        if self.resource_kernel:
            self.resource_kernel.record_task_end(
                latency_ms=elapsed, success=action_result.executed)

        result = {
            "intent": intent,
            "quality_path": route_result.quality_path,
            "capability": primary_cap.capability_id,
            "executed": action_result.executed,
            "result": action_result.result,
            "approved": action_result.decision.approved,
            "elapsed_ms": elapsed,
        }
        solver_call_trace = getattr(route_result, "solver_call_trace", None)
        if solver_call_trace:
            result["solver_call_trace"] = list(solver_call_trace)
        if capsule_match:
            result["capsule_decision"] = capsule_match.decision_id
            result["capsule_layer"] = capsule_match.layer
        runtime_receipt = self._record_query_runtime_receipt(
            query=query,
            context=context,
            intent=intent,
            quality_path=route_result.quality_path,
            primary_cap=primary_cap,
            action=action,
            action_result=action_result,
            verifier_result=verifier_result,
            snapshot_before=snapshot_before,
            case=case,
            elapsed_ms=elapsed,
            result_keys=list(result.keys()),
            solver_call_trace=list(solver_call_trace or []),
        )
        if runtime_receipt is not None:
            result["runtime_receipt"] = runtime_receipt
        return result

    # ── Mission path ──────────────────────────────────────

    def execute_mission(
        self,
        goal_type: str,
        description: str,
        priority: int = 50,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Goal-based action: goal → plan → execute → verify.

        Steps:
          1. Goal creation and acceptance
          2. Plan generation
          3. Step-by-step execution via action bus
          4. Verification per step
          5. World model update
          6. Case trajectory recording
        """
        context = context or {}
        t0 = time.time()

        # 1. Create and accept goal
        goal = self.goal_engine.propose(goal_type, description, priority)
        if self.audit:
            self._magma_safe("audit.goal.proposed", self.audit.record_goal_event,
                goal.goal_id, "proposed",
                {"type": goal_type, "priority": priority})
        self.goal_engine.accept(goal.goal_id)
        if self.audit:
            self._magma_safe("audit.goal.accepted", self.audit.record_goal_event,
                goal.goal_id, "accepted")
        if self.replay:
            self._magma_safe("replay.goal.proposed", self.replay.record_mission_event,
                goal.goal_id, "goal.proposed",
                payload={"type": goal_type, "description": description[:200]},
                step_order=0)

        # 2. Create plan
        plan = self.planner.create_plan(goal, context)
        self.goal_engine.mark_planned(goal.goal_id)
        if self.audit and AuditEntry is not None:
            self._magma_safe("audit.plan.created", self.audit.record,
                AuditEntry(
                    event_type="plan.created",
                    payload={"steps": len(plan.steps)},
                    goal_id=goal.goal_id,
                ))
            self._magma_safe("audit.goal.planned", self.audit.record_goal_event,
                goal.goal_id, "planned")
        if self.replay:
            self._magma_safe("replay.plan", self.replay.record_mission_event,
                goal.goal_id, "plan.created",
                payload={"steps": len(plan.steps)},
                step_order=0)

        # 3. Take snapshot before execution
        snapshot_before = self.world_model.take_snapshot()

        # Persist: save snapshot_before
        if self.world_store:
            self._persist_safe("mission.snapshot_before",
                self.world_store.save_snapshot,
                snapshot_before.snapshot_id,
                snapshot_before.to_dict(),
                profile=self.profile,
                source_type="observed")

        self.goal_engine.start_execution(goal.goal_id)
        if self.audit:
            self._magma_safe("audit.goal.executing", self.audit.record_goal_event,
                goal.goal_id, "executing")
        if self.replay:
            try:
                sb_dict = snapshot_before.to_dict()
            except Exception:
                sb_dict = {"snapshot_id": getattr(snapshot_before, "snapshot_id", "")}
            self._magma_safe("replay.snapshot_before", self.replay.set_mission_metadata,
                goal.goal_id, goal_type=goal_type, status="executing",
                world_before=sb_dict)

        # 4. Execute steps
        executed_actions: List[Action] = []
        all_succeeded = True

        # (capability_id, status, verifier result or None) per step, for the
        # mission's saved verification evidence.
        step_records: List[tuple] = []
        for step_idx, step in enumerate(plan.steps):
            cap = self.capability_registry.get(step.capability_id)
            if cap is None:
                log.warning("Capability not found: %s (step %d/%d)",
                            step.capability_id, step_idx + 1, len(plan.steps))
                step_records.append((step.capability_id, "not_run", None))
                all_succeeded = False
                break

            action = Action(
                capability_id=step.capability_id,
                goal_id=goal.goal_id,
                payload={"query": description},
            )

            result = self.action_bus.submit(
                action, cap,
                quality_path=self.planner.estimate_quality_path(plan),
                context=context,
            )
            executed_actions.append(action)

            # MAGMA: record step execution
            action_status = "executed" if result.executed else "denied"
            if self.audit:
                self._magma_safe("audit.step", self.audit.record_action_event,
                    action.action_id, action_status,
                    capability_id=step.capability_id)
            # Execution is not success. A solver (SOLVE/DETECT) step succeeds
            # only when its answer is independently verified against the
            # step's input; an uncheckable answer is unverified (no trust
            # record, no completion). Other capabilities keep the legacy
            # contract (execution), unless the result reports failure itself.
            step_status, step_verdict = self._mission_step_status(
                cap, description, result,
            )
            step_records.append((step.capability_id, step_status, step_verdict))
            step_ok = step_status in ("passed", "no_check", "legacy")
            if self.trust and step_status != "unverified":
                self._magma_safe("trust.step", self.trust.record_observation,
                    "capability", step.capability_id,
                    success=step_ok,
                    quality_path=self.planner.estimate_quality_path(plan))
            if self.replay:
                self._magma_safe("replay.step", self.replay.record_mission_event,
                    goal.goal_id, f"action.{action_status}",
                    payload={"capability_id": step.capability_id,
                             "verification": (
                                 "no_independent_check"
                                 if step_status == "no_check" else step_status
                             )},
                    step_order=step_idx + 1,
                    capability_id=step.capability_id,
                    action_id=action.action_id,
                    result="ok" if result.executed else "failed")
            if self.audit and AuditEntry is not None:
                self._magma_safe("audit.mission.step_checkpoint",
                    self.audit.record,
                    AuditEntry(
                        event_type="mission.step_checkpoint",
                        payload={
                            "step_index": step_idx + 1,
                            "step_count": len(plan.steps),
                            "status": action_status,
                            "capability_id": step.capability_id,
                            "action_id": action.action_id,
                        },
                        goal_id=goal.goal_id,
                        action_id=action.action_id,
                        capability_id=step.capability_id,
                    ))

            if step_ok:
                step.completed = True
            else:
                all_succeeded = False
                break  # Stop on first failure

        # 5. Take snapshot after
        snapshot_after = self.world_model.take_snapshot()

        # Persist: save snapshot_after
        if self.world_store:
            self._persist_safe("mission.snapshot_after",
                self.world_store.save_snapshot,
                snapshot_after.snapshot_id,
                snapshot_after.to_dict(),
                profile=self.profile,
                source_type="observed")

        # 6. Verify and update goal status
        if all_succeeded and plan.is_complete:
            self.goal_engine.mark_verified(goal.goal_id)
            if self.audit:
                self._magma_safe("audit.goal.verified", self.audit.record_goal_event,
                    goal.goal_id, "verified")
        elif not all_succeeded:
            self.goal_engine.mark_failed(goal.goal_id, "Step execution failed")
            if self.audit:
                self._magma_safe("audit.goal.failed", self.audit.record_goal_event,
                    goal.goal_id, "failed",
                    {"reason": "Step execution failed"})

        # MAGMA: finalize replay metadata
        elapsed_ms = round((time.time() - t0) * 1000, 2)
        if self.replay:
            try:
                sa_dict = snapshot_after.to_dict()
            except Exception:
                sa_dict = {"snapshot_id": getattr(snapshot_after, "snapshot_id", "")}
            final_status = goal.status.value
            self._magma_safe("replay.finalize", self.replay.set_mission_metadata,
                goal.goal_id, status=final_status,
                world_after=sa_dict, duration_ms=elapsed_ms)

        # 7. Record case trajectory
        quality_path = self.planner.estimate_quality_path(plan)
        mission_verdict, mission_evidence = self._mission_verifier_result(
            step_records, len(plan.steps),
        )
        case = self.case_builder.build(
            query=description,
            intent=goal_type,
            capabilities=[self.capability_registry.get(s.capability_id)
                          for s in plan.steps
                          if self.capability_registry.get(s.capability_id)],
            actions=executed_actions,
            verifier_result=mission_verdict,
            snapshot_before=snapshot_before,
            snapshot_after=snapshot_after,
            goal=goal,
        )
        # VerifierResult.to_dict carries no details; keep the per-step
        # evidence on the saved case (grading does not read these keys).
        case.verifier_result.update(mission_evidence)

        # MAGMA: record case + event log + provenance
        if self.audit:
            self._magma_safe("audit.case", self.audit.record_case,
                case.trajectory_id, case.quality_grade.value,
                goal_id=goal.goal_id,
                detail={"quality_path": quality_path,
                        "steps": len(plan.steps)})
        if self.event_log:
            self._magma_safe("event_log.case", self.event_log.log_case_trajectory,
                case.trajectory_id, case.quality_grade.value,
                intent=goal_type, goal_id=goal.goal_id)
        if self.provenance:
            self._magma_safe("provenance.case", self.provenance.record_provenance,
                fact_id=f"mission:{case.trajectory_id}",
                source_type="learned_from_case",
                quality_grade=case.quality_grade.value,
                confidence=0.75 if all_succeeded else 0.3)
        if self.replay:
            self._magma_safe("replay.grade", self.replay.set_mission_metadata,
                goal.goal_id, quality_grade=case.quality_grade.value)

        # Persist: save case trajectory
        if self.case_store:
            self._persist_safe("mission.case",
                self.case_store.save_case,
                case.to_dict(),
                intent=goal_type,
                elapsed_ms=elapsed_ms)

        return {
            "goal_id": goal.goal_id,
            "status": goal.status.value,
            "plan_steps": len(plan.steps),
            "steps_completed": sum(1 for s in plan.steps if s.completed),
            "quality_path": quality_path,
            "quality_grade": case.quality_grade.value,
        }

    # ── Proactive goals ────────────────────────────────────

    def check_proactive_goals(
        self,
        observations: Optional[Dict[str, float]] = None,
        threshold: float = 2.0,
    ) -> List[Goal]:
        """Check world model residuals and propose proactive goals for deviations.

        Args:
            observations: {entity.metric: current_value} readings
            threshold: absolute residual above which a goal is proposed

        Returns:
            List of newly proposed Goal objects.
        """
        if not observations:
            return []

        residuals = self.world_model.compute_all_residuals(observations)
        proposed: List[Goal] = []

        for key, residual in residuals.items():
            if abs(residual) < threshold:
                continue
            parts = key.split(".", 1)
            entity_id = parts[0] if parts else key
            metric = parts[1] if len(parts) > 1 else "metric"

            direction = "high" if residual > 0 else "low"
            goal = self.goal_engine.propose(
                goal_type="diagnose",
                description=(
                    f"Investigate {entity_id}.{metric}: "
                    f"residual {residual:+.2f} ({direction})"
                ),
                priority=70 if abs(residual) > threshold * 2 else 50,
            )
            proposed.append(goal)

            if self.audit:
                self._magma_safe(
                    "audit.proactive_goal",
                    self.audit.record_goal_event,
                    goal.goal_id, "proposed",
                    {"proactive": True, "entity": entity_id,
                     "metric": metric, "residual": residual},
                )

        if proposed:
            log.info("Proposed %d proactive goals from %d residuals",
                     len(proposed), len(residuals))
        return proposed

    # ── Night learning ─────────────────────────────────────

    def run_night_learning(
        self,
        legacy_records: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        """Drain accumulated day cases and run a night learning cycle.

        Includes advisory Dream Mode counterfactual simulation. Dream output
        is reported only: this production path does not execute alternative
        capabilities or write routing hints.

        Returns the NightLearningResult as a dict.
        """
        from waggledance.core.learning.night_learning_pipeline import (
            NightLearningPipeline,
        )

        if self._night_pipeline is None:
            self._night_pipeline = NightLearningPipeline(
                profile=self.profile,
                procedural_persist_path=self._night_procedures_path,
                case_builder=self.case_builder,
            )

        day_cases = self.case_builder.drain_cases()

        # Build confidence trends for morning report
        confidence_trends = None
        if self.capability_confidence:
            improving, degrading = self.capability_confidence.get_trends(3)
            confidence_trends = {
                "improving": [
                    {"solver": c, "delta": round(d, 4)} for c, d in improving
                ],
                "degrading": [
                    {"solver": c, "delta": round(d, 4)} for c, d in degrading
                ],
            }

        # Analyze prediction error ledger
        if self.prediction_ledger:
            analysis = self.prediction_ledger.analyze()
            if analysis.total_entries > 0:
                log.info(
                    "Ledger analysis: %d entries, error_rate=%.2f, "
                    "improving=%s, degrading=%s",
                    analysis.total_entries, analysis.overall_error_rate,
                    analysis.improving_solvers[:3],
                    analysis.degrading_solvers[:3],
                )

        # Unfulfilled promises for morning report (v3.3)
        unfulfilled = [
            g.description for g in self.goal_engine.get_promises_to_user()
        ]

        result = self._night_pipeline.run_cycle(
            day_cases=day_cases,
            legacy_records=legacy_records,
            confidence_trends=confidence_trends,
            unfulfilled_promises=unfulfilled,
        )

        # ── Dream Mode ──────────────────────────────────────────
        from waggledance.core.learning.dream_mode import run_dream_session
        available_caps = [c.capability_id for c in self.capability_registry.list_all()]
        conf_scores = (
            self.capability_confidence.get_all()
            if self.capability_confidence else None
        )
        dream_session = run_dream_session(
            day_trajectories=day_cases,
            available_capabilities=available_caps,
            graph_builder=self.graph_builder,
            capability_confidence=conf_scores,
        )

        # Update epistemic uncertainty with current capability confidence
        if self.capability_confidence:
            self._persist_safe("uncertainty.compute",
                self.world_model.compute_epistemic_uncertainty,
                capability_confidence=conf_scores)

        log.info(
            "Night learning: %d cases → %d gold, %d silver, %d bronze, %d quarantine; "
            "dream: %d simulations, %d insights (score=%.2f)",
            len(day_cases),
            result.gold_count,
            result.silver_count,
            result.bronze_count,
            result.quarantine_count,
            dream_session.simulations_run,
            dream_session.insights_found,
            dream_session.insight_score,
        )
        result_dict = result.to_dict()
        result_dict["dream"] = {
            "night_id": dream_session.night_id,
            "simulations_run": dream_session.simulations_run,
            "insights_found": dream_session.insights_found,
            "insight_score": dream_session.insight_score,
            "authority": "none",
            "real_solver_evaluation_applied": False,
            "routing_hints_applied": 0,
        }
        return result_dict

    def _evaluate_dream_alternatives(self, dream_session) -> Any:
        """Legacy explicit evaluation helper; not used by night learning.

        For each simulated trajectory with a non-empty alternative chain,
        attempt real execution (marked synthetic=True) and compare verifier
        scores against the original outcome.

        This method invokes the ActionBus. It must not be reintroduced into
        the production Dream path without a separate authority review.
        """
        from waggledance.core.learning.dream_mode import DreamSession

        for traj in dream_session.simulated_trajectories:
            alt_chain = traj.counterfactual_alternatives or []
            if not alt_chain:
                continue

            # Get original query from goal description
            query = traj.goal.description if traj.goal else ""
            if not query:
                continue

            # Each step of the chain is "passed", "rejected", "unverified" or
            # "skipped"; only passed steps score. A chain counts as a success
            # (and may be promoted) only when every step passed, so a
            # rejected, unverified or skipped step can never be averaged
            # away.
            alt_scores: List[float] = []
            alt_status: List[str] = []
            for cap_id in alt_chain:
                cap = self.capability_registry.get(cap_id)
                if cap is None:
                    alt_status.append("skipped")
                    continue
                action = Action(
                    capability_id=cap_id,
                    payload={"query": query},
                )
                try:
                    action_result = self.action_bus.submit(
                        action, cap,
                        quality_path="bronze",
                        context={"synthetic": True, "trajectory_origin": "simulated"},
                    )
                    if action_result.executed:
                        v_result = self._verify_capability_result(
                            cap, query, action_result.result,
                        )
                        if (v_result.passed and _independent_check_status(v_result)
                                != NO_INDEPENDENT_CHECK):
                            alt_status.append("passed")
                            alt_scores.append(v_result.confidence)
                        elif v_result.passed:
                            # field checks only: never promotes a Dream chain
                            alt_status.append("unverified")
                            alt_scores.append(0.0)
                        else:
                            alt_status.append(
                                "unverified" if v_result.unverified else "rejected"
                            )
                            alt_scores.append(0.0)
                    else:
                        alt_status.append("skipped")
                except Exception as exc:
                    alt_status.append("skipped")
                    log.debug("Dream eval failed for %s: %s", cap_id, exc)

            # Re-score the trajectory based on real execution
            if alt_scores:
                avg_score = sum(alt_scores) / len(alt_status)
                traj.verifier_result["real_eval_score"] = round(avg_score, 3)
                if all(s == "passed" for s in alt_status) and avg_score >= 0.3:
                    traj.verifier_result["outcome"] = "success"
                    # Upgrade quality grade if real eval succeeded; never
                    # over a quarantined or better trajectory.
                    if (avg_score >= 0.6
                            and traj.quality_grade == QualityGrade.BRONZE):
                        traj.quality_grade = QualityGrade.SILVER
                elif "rejected" in alt_status:
                    traj.verifier_result["outcome"] = "failure"
                else:
                    traj.verifier_result["outcome"] = "inconclusive"

        # Recompute insight score after real evaluation
        from waggledance.core.learning.dream_mode import compute_insight_score
        dream_session.insight_score = compute_insight_score(dream_session)
        dream_session.insights_found = sum(
            1 for t in dream_session.simulated_trajectories
            if t.verifier_result.get("outcome") != "inconclusive"
        )
        return dream_session

    # ── Independent verification inputs (P0.1) ─────────────

    def _verify_capability_result(self, cap, query: str, result: Any):
        """Field checks plus, for solver capabilities, the independent check.

        ``query`` is the input the capability was asked (trusted input);
        the expected answer never comes from ``result``. Returns a
        ``VerifierResult`` that is passed, rejected, or explicitly
        unverified. A passed result of a SOLVE/DETECT capability without an
        independent checker carries ``details["independent_check"] ==
        "not_available"``: it passed the field checks only.
        """
        raw = result if isinstance(result, dict) else {}
        verdict = self.verifier.verify_simple(
            raw, expected_fields=cap.success_criteria,
        )
        if verdict.passed and _is_solver_category(cap):
            if cap.capability_id in INDEPENDENTLY_CHECKED_CAPABILITIES:
                verdict = self.verifier.apply_independent_check(
                    verdict,
                    check_solver_result(
                        cap.capability_id, query, raw,
                        model_lookup=self._symbolic_model_lookup(),
                    ),
                )
            else:
                # No independent checker exists: the established field-check
                # pass stands, marked so it is never read as confirmed.
                verdict.details["independent_check"] = NO_INDEPENDENT_CHECK
        return verdict

    def _mission_step_status(self, cap, step_input: str, result: Any) -> tuple:
        """``(status, verifier result or None)`` for one mission step.

        ``status`` is ``not_run``, ``passed`` (independently verified),
        ``no_check`` (field checks passed, no independent checker exists),
        ``rejected``, ``unverified`` or ``legacy`` (non-solver, execution).
        """
        if not result.executed:
            return "not_run", None
        if _is_solver_category(cap):
            verdict = self._verify_capability_result(cap, step_input, result.result)
            if verdict.passed:
                if _independent_check_status(verdict) == NO_INDEPENDENT_CHECK:
                    return "no_check", verdict
                return "passed", verdict
            return ("unverified" if verdict.unverified else "rejected"), verdict
        raw = result.result if isinstance(result.result, dict) else {}
        status = raw.get("success")
        if status is not None and status is not True:
            return "rejected", None
        return "legacy", None

    def _mission_verifier_result(self, step_records: List[tuple], step_count: int):
        """``(VerifierResult, evidence)`` for the mission's saved case.

        Passed only when every planned step ran and was independently
        verified; rejected when any step was rejected or did not run;
        otherwise (legacy, no-check or unverified steps) explicitly
        unverified: completion without an independent check never makes the
        mission verified.
        ``evidence`` holds ``mission_steps`` (per step: capability, status
        and the independent verdict) and, when not passed, ``first_stop``.
        """
        from waggledance.core.reasoning.verifier import VerifierResult

        steps = []
        verdicts = []
        for capability_id, status, verdict in step_records:
            entry = {"capability_id": capability_id, "status": status}
            if verdict is not None:
                verdicts.append(verdict)
                for key in ("independent_check", "independent_expected",
                            "first_stop"):
                    if key in verdict.details:
                        entry[key] = verdict.details[key]
            steps.append(entry)
        statuses = [s["status"] for s in steps]
        conflict = any(v.conflict for v in verdicts)
        hallucination = any(v.hallucination for v in verdicts)
        details: Dict[str, Any] = {"mission_steps": steps}

        if statuses and len(statuses) == step_count and all(
            s == "passed" for s in statuses
        ):
            return VerifierResult(
                passed=True,
                confidence=min(v.confidence for v in verdicts),
                conflict=conflict, hallucination=hallucination,
                details=dict(details),
            ), details
        if "rejected" in statuses or "not_run" in statuses or not statuses:
            details["first_stop"] = (
                "step rejected" if "rejected" in statuses else "step not run"
            )
            return VerifierResult(
                passed=False, confidence=0.3,
                conflict=conflict, hallucination=hallucination,
                details=dict(details),
            ), details
        details["first_stop"] = "unverified"
        return VerifierResult(
            passed=False, confidence=0.5, unverified=True,
            conflict=conflict, hallucination=hallucination,
            details=dict(details),
        ), details

    def _adapter_can_handle(self, capability_id: str, query: str) -> bool:
        """Whether the capability's adapter can evaluate this query at all.

        Uses the adapter's own ``can_handle`` (for ``solve.symbolic`` a
        model-registry lookup, for ``solve.math`` an expression test), never
        the solver's result. Returns ``True`` when that cannot be decided, so
        the confidence exemption is never granted by default.
        """
        try:
            adapter = self.capability_registry.get_executor(capability_id)
        except Exception:
            return True
        can_handle = getattr(adapter, "can_handle", None)
        if not callable(can_handle):
            return True
        try:
            return bool(can_handle(query))
        except Exception:
            return True

    def _symbolic_model_lookup(self):
        """Read-only model definition lookup for the independent check.

        Reads the configured model registry that the ``solve.symbolic``
        adapter was built with; the solver itself is not called. ``None``
        when no registry is available, which leaves answers unverified.
        """
        try:
            adapter = self.capability_registry.get_executor("solve.symbolic")
        except Exception:
            return None
        registry = getattr(adapter, "_registry", None)
        get = getattr(registry, "get", None)
        if not callable(get):
            return None
        return get

    # ── Graph updates ─────────────────────────────────────

    def _update_graph_from_result(
        self,
        query: str,
        intent: str,
        capability_id: str,
        action_result,
        verifier_result,
    ):
        """Update CognitiveGraph nodes from a query/response cycle.

        Creates a query-entity node and edges to the capability used.
        Updates confidence on the capability edge from verifier outcome.
        """
        g = self.world_model.graph
        if g is None:
            return

        # Create a query-entity node (keyed by query count to avoid collision)
        query_node_id = f"query:{self._query_count}"
        g.add_node(
            query_node_id,
            node_type="query",
            text=query[:200],
            intent=intent,
        )

        # Edge: query → capability (input_to)
        cap_node_id = f"capability:{capability_id}"
        if g.has_node(cap_node_id):
            confidence = 0.5
            if verifier_result is not None:
                confidence = verifier_result.confidence
            g.add_edge(
                query_node_id, cap_node_id,
                link_type="input_to",
                executed=action_result.executed if action_result else False,
                confidence=confidence,
            )

        # If action result contains entity references, register them
        if action_result and action_result.executed and action_result.result:
            result_data = action_result.result
            if isinstance(result_data, dict):
                entity_id = result_data.get("entity_id")
                if entity_id and not g.has_node(entity_id):
                    g.add_node(
                        entity_id,
                        node_type="entity",
                        discovered_by=capability_id,
                    )

    def ingest_sensor_observation(self, observation: Dict[str, Any]):
        """Ingest a sensor observation into WorldModel + CognitiveGraph.

        Updates baselines and registers/updates entity and metric nodes
        in the graph so Dream Mode has real-world data to simulate against.
        """
        entity_id = observation.get("entity_id", "")
        metric = observation.get("metric", "")
        value = observation.get("value")
        source = observation.get("source", "sensor")
        quality = observation.get("quality", 0.8)

        if not entity_id or value is None:
            return

        # Update baseline in world model
        self.world_model.update_baseline(
            entity_id, metric, float(value),
            source_type="observed", confidence=quality,
        )

        # Register entity in world model (idempotent)
        self.world_model.register_entity(
            entity_id, entity_type="sensor_entity",
            attributes={"source": source},
        )

        # Update CognitiveGraph node with latest reading
        g = self.world_model.graph
        if g is not None:
            g.add_node(
                entity_id,
                node_type="sensor_entity",
                latest_metric=metric,
                latest_value=float(value),
                source=source,
            )

    # ── Graph health ──────────────────────────────────────

    def _check_graph_health(self):
        """Log a graph health summary after initial queries."""
        g = self.world_model.graph
        if g is None:
            log.error("Graph health: CognitiveGraph is None — learning loop inactive")
            return
        stats = g.stats()
        nodes = stats.get("nodes", 0)
        edges = stats.get("edges", 0)
        # System nodes (self, intent:*, capability:*) don't count as user-created
        user_nodes = 0
        for nid in g.graph.nodes:
            ndata = g.graph.nodes[nid]
            ntype = ndata.get("node_type", ndata.get("entity_type", ""))
            if ntype not in ("system", "intent", "capability", "user"):
                user_nodes += 1
        if user_nodes == 0:
            log.error(
                "Graph health: 0 user-created nodes after %d queries "
                "(total %d nodes, %d edges) — CognitiveGraph is not being populated",
                self._query_count, nodes, edges,
            )
        elif edges == 0:
            log.warning("Graph health: %d nodes, 0 edges after %d queries — graph may not be recording",
                        nodes, self._query_count)
        else:
            log.info("Graph health: %d nodes, %d edges after %d queries — OK",
                     nodes, edges, self._query_count)

    # ── Stats ─────────────────────────────────────────────

    def stats(self) -> dict:
        s = {
            "profile": self.profile,
            "running": self._started,
            "capsule": self.capsule.to_dict() if self.capsule else None,
            "goals": self.goal_engine.stats(),
            "capabilities": self.capability_registry.stats(),
            "policy": self.policy_engine.stats(),
            "action_bus": self.action_bus.stats(),
            "solver_router": self.solver_router.stats(),
            "verifier": self.verifier.stats(),
            "cases": self.case_builder.stats(),
            "world_model": self.world_model.stats(),
            "working_memory": self.working_memory.stats(),
        }
        if self.resource_kernel:
            s["resource_kernel"] = self.resource_kernel.stats()
        if self.admission_control:
            s["admission_control"] = self.admission_control.stats()
        if self.resource_guard:
            s["resource_guard"] = self.resource_guard.stats
        if self.audit:
            s["magma_audit"] = self._magma_safe("stats.audit", self.audit.stats) or {}
        if self.event_log:
            s["magma_event_log"] = self._magma_safe("stats.event_log", self.event_log.stats) or {}
        if self.trust:
            s["magma_trust"] = self._magma_safe("stats.trust", self.trust.stats) or {}
        if self.replay:
            s["magma_replay"] = self._magma_safe("stats.replay", self.replay.stats) or {}
        if self.provenance:
            s["magma_provenance"] = self._magma_safe("stats.provenance", self.provenance.stats) or {}
        if self.world_store:
            s["persist_world"] = self._persist_safe("stats.world_store", self.world_store.stats) or {}
        if self.procedural_store:
            s["persist_procedural"] = self._persist_safe("stats.procedural_store", self.procedural_store.stats) or {}
        if self.case_store:
            s["persist_cases"] = self._persist_safe("stats.case_store", self.case_store.stats) or {}
        if self.verifier_store:
            s["persist_verifier"] = self._persist_safe("stats.verifier_store", self.verifier_store.stats) or {}
        if self.prediction_ledger:
            s["prediction_ledger"] = self.prediction_ledger.stats()
        if self.capability_confidence:
            s["capability_confidence"] = self.capability_confidence.stats()
        return s
