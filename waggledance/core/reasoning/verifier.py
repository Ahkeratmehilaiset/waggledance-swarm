"""
Verifier — validates action outcomes against world state.

The verifier compares world snapshots before and after an action:
  - Did residuals improve?
  - Were success criteria met?
  - Any unexpected side effects?
  - Confidence in the outcome?

Returns VerifierResult used for CaseTrajectory quality grading.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from waggledance.core.domain.autonomy import (
    Action,
    CapabilityContract,
    WorldSnapshot,
)

log = logging.getLogger("waggledance.reasoning.verifier")


@dataclass
class VerifierResult:
    """Outcome of verification."""
    passed: bool
    confidence: float = 0.5  # 0-1
    residual_improvement: float = 0.0  # positive = improved
    success_criteria_met: List[str] = field(default_factory=list)
    success_criteria_failed: List[str] = field(default_factory=list)
    side_effects: List[str] = field(default_factory=list)
    conflict: bool = False
    hallucination: bool = False
    # True when the result passed its own checks but no independent check
    # could confirm the answer. It is not passed and never promoted; it is
    # recorded as unverified rather than failed (no trust, ledger or
    # confidence move), and graded like a rejection (BRONZE).
    unverified: bool = False
    details: Dict[str, Any] = field(default_factory=dict)
    verified_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "confidence": self.confidence,
            "residual_improvement": self.residual_improvement,
            "success_criteria_met": self.success_criteria_met,
            "success_criteria_failed": self.success_criteria_failed,
            "side_effects": self.side_effects,
            "conflict": self.conflict,
            "hallucination": self.hallucination,
            "unverified": self.unverified,
        }


_NON_FINITE_WORDS = frozenset({"nan", "+nan", "-nan", "inf", "+inf", "-inf",
                               "infinity", "+infinity", "-infinity"})


def _result_type_error(value: Any) -> bool:
    """True when ``value`` is not an acceptable result value.

    Accepted: a finite ``int`` or ``float`` (not ``bool``), or a non-empty
    string that does not spell a non-finite number. Rejected: ``bool``,
    empty or blank strings, NaN and infinities (as numbers or text), and
    containers such as lists and dicts.
    """
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return isinstance(value, float) and not math.isfinite(value)
    if isinstance(value, str):
        text = value.strip()
        return not text or text.lower() in _NON_FINITE_WORDS
    return True


# Evidence keys that only the verifier writes. An executor result that
# carries any of them (a stale or forged verdict) has them dropped from the
# copied details, so persisted evidence always comes from this verifier.
_VERIFIER_EVIDENCE_KEYS = frozenset({
    "independent_check", "independent_reason", "independent_expected",
    "first_stop",
})


def _evidence_copy(action_result: Dict[str, Any]) -> Dict[str, Any]:
    """Copy of ``action_result`` without the verifier-owned evidence keys."""
    return {k: v for k, v in action_result.items()
            if k not in _VERIFIER_EVIDENCE_KEYS}


def _check_fields(
    fields: List[str], result: Dict[str, Any],
) -> Tuple[List[str], List[str], Optional[str]]:
    """Field checks shared by ``verify_simple`` and ``verify``.

    Order: presence (``missing status`` / ``missing result``), then the
    status flag (``wrong status type`` / ``unsuccessful``), then the result
    type (``wrong result type``). Returns ``(met, failed, first_stop)``.
    """
    met: List[str] = []
    failed: List[str] = []
    first_stop: Optional[str] = None

    for f in fields:
        if result.get(f) is None:
            failed.append(f)
            if first_stop is None:
                first_stop = "missing status" if f == "success" else "missing result"
        else:
            met.append(f)

    def _fail(name: str, stop: str) -> None:
        nonlocal first_stop
        if first_stop is None:
            first_stop = stop
        if name in met:
            met.remove(name)
        if name not in failed:
            failed.append(name)

    if "success" in result and result["success"] is not None:
        status = result["success"]
        if not isinstance(status, bool):
            _fail("success", "wrong status type")
        elif status is not True:
            _fail("success", "unsuccessful")

    if "value" in result and result["value"] is not None:
        if _result_type_error(result["value"]):
            _fail("value", "wrong result type")

    return met, failed, first_stop


class Verifier:
    """
    Validates action outcomes by comparing world state before and after.

    Verification layers:
      1. Residual comparison (did the metric improve?)
      2. Success criteria check (did the capability meet its contract?)
      3. Side effect detection (did anything unexpected change?)
      4. Conflict detection (do results contradict each other?)
    """

    def __init__(self, residual_threshold: float = 0.05):
        self._residual_threshold = residual_threshold
        self._verification_log: List[VerifierResult] = []

    def verify(
        self,
        action: Action,
        capability: Optional[CapabilityContract] = None,
        snapshot_before: Optional[WorldSnapshot] = None,
        snapshot_after: Optional[WorldSnapshot] = None,
        action_result: Optional[Dict[str, Any]] = None,
    ) -> VerifierResult:
        """
        Verify an action's outcome.

        Args:
            action: the executed action
            capability: the capability contract (for success criteria)
            snapshot_before: world state before action
            snapshot_after: world state after action
            action_result: result dict from executor
        """
        action_result = action_result or {}

        # 1. Check residual improvement
        residual_improvement = 0.0
        if snapshot_before and snapshot_after:
            residual_improvement = self._compare_residuals(
                snapshot_before, snapshot_after
            )

        # 2. Check success criteria. The field checks always run: without
        # criteria (or without a capability) a present ``success`` flag must
        # still be exactly True and a present ``value`` must have a valid
        # type, the same as in ``verify_simple``.
        criteria = list(capability.success_criteria or []) if capability else []
        criteria_met, criteria_failed, first_stop = _check_fields(
            criteria, action_result,
        )

        # 3. Detect side effects
        side_effects = []
        if snapshot_before and snapshot_after:
            side_effects = self._detect_side_effects(
                snapshot_before, snapshot_after, action.capability_id
            )

        # 4. Check for conflicts
        conflict = action_result.get("conflict", False)
        hallucination = action_result.get("hallucination", False)

        # 5. Determine pass/fail
        passed = self._determine_pass(
            criteria_met, criteria_failed,
            residual_improvement, conflict, hallucination,
        )

        # 6. Compute confidence
        confidence = self._compute_confidence(
            passed, criteria_met, criteria_failed,
            residual_improvement, conflict, hallucination,
        )

        details = _evidence_copy(action_result)
        if not passed:
            if first_stop is None and conflict:
                first_stop = "conflict"
            if first_stop is None and hallucination:
                first_stop = "hallucination"
            if first_stop is not None:
                details["first_stop"] = first_stop

        result = VerifierResult(
            passed=passed,
            confidence=confidence,
            residual_improvement=residual_improvement,
            success_criteria_met=criteria_met,
            success_criteria_failed=criteria_failed,
            side_effects=side_effects,
            conflict=conflict,
            hallucination=hallucination,
            details=details,
        )

        self._verification_log.append(result)
        return result

    def verify_simple(
        self,
        action_result: Dict[str, Any],
        expected_fields: Optional[List[str]] = None,
    ) -> VerifierResult:
        """Simplified verification without world snapshots.

        A result passes only when every expected field is present and not
        ``None``, a ``success`` flag (expected or not) is exactly ``True``,
        a ``value`` field satisfies the result type contract (see
        ``_result_type_error``), and neither ``conflict`` nor
        ``hallucination`` is set. Valid zero results such as ``0`` or
        ``"0"`` pass, and fields that are not expected may be ``None``.

        A ``success`` flag is the solver's self-report, not proof that the
        answer is correct; ``apply_independent_check`` adds that proof
        where an independent check exists.

        The first failing check is recorded in ``details["first_stop"]``
        (one of ``missing status``, ``missing result``, ``wrong status
        type``, ``unsuccessful``, ``wrong result type``, ``conflict``,
        ``hallucination``); ``details`` is a copy, the caller's dict is not
        modified. Evidence keys the verifier owns (``independent_check``,
        ``independent_reason``, ``independent_expected``, ``first_stop``)
        are never copied from ``action_result``.
        """
        met, failed, first_stop = _check_fields(expected_fields or [], action_result)

        conflict = bool(action_result.get("conflict", False))
        hallucination = bool(action_result.get("hallucination", False))
        if first_stop is None and conflict:
            first_stop = "conflict"
        if first_stop is None and hallucination:
            first_stop = "hallucination"

        passed = first_stop is None
        details = _evidence_copy(action_result)
        if first_stop is not None:
            details["first_stop"] = first_stop

        result = VerifierResult(
            passed=passed,
            confidence=0.8 if passed else 0.3,
            success_criteria_met=met,
            success_criteria_failed=failed,
            conflict=conflict,
            hallucination=hallucination,
            details=details,
        )
        self._verification_log.append(result)
        return result

    def apply_independent_check(
        self, result: VerifierResult, verdict: Any,
    ) -> VerifierResult:
        """Combine a passed envelope check with an independent verdict.

        ``verdict`` has ``status`` (``confirmed``, ``contradicted`` or
        ``unsupported``), ``reason`` and ``expected``. A result that already
        failed is returned unchanged. ``contradicted`` becomes a rejection
        (``first_stop`` ``wrong result``); ``unsupported`` becomes an
        explicitly unverified result that is neither passed nor rejected.
        The combined result replaces the envelope result in the log.
        """
        if not result.passed:
            return result
        status = getattr(verdict, "status", "unsupported")
        details = dict(result.details)
        details["independent_check"] = status
        details["independent_reason"] = getattr(verdict, "reason", "")
        expected = getattr(verdict, "expected", None)
        if expected is not None:
            details["independent_expected"] = expected

        if status == "confirmed":
            combined = VerifierResult(
                passed=True, confidence=result.confidence,
                success_criteria_met=list(result.success_criteria_met),
                success_criteria_failed=list(result.success_criteria_failed),
                conflict=result.conflict, hallucination=result.hallucination,
                details=details,
            )
        elif status == "contradicted":
            details["first_stop"] = "wrong result"
            combined = VerifierResult(
                passed=False, confidence=0.3,
                success_criteria_met=[
                    f for f in result.success_criteria_met if f != "value"
                ],
                success_criteria_failed=list(result.success_criteria_failed) + (
                    ["value"] if "value" in result.success_criteria_met else []
                ),
                conflict=result.conflict, hallucination=result.hallucination,
                details=details,
            )
        else:
            details["first_stop"] = "unverified"
            combined = VerifierResult(
                passed=False, confidence=0.5, unverified=True,
                success_criteria_met=list(result.success_criteria_met),
                success_criteria_failed=list(result.success_criteria_failed),
                conflict=result.conflict, hallucination=result.hallucination,
                details=details,
            )
        if self._verification_log and self._verification_log[-1] is result:
            self._verification_log[-1] = combined
        else:
            self._verification_log.append(combined)
        return combined

    def recent_results(self, limit: int = 50) -> List[VerifierResult]:
        return self._verification_log[-limit:]

    def stats(self) -> dict:
        total = len(self._verification_log)
        passed = sum(1 for r in self._verification_log if r.passed)
        conflicts = sum(1 for r in self._verification_log if r.conflict)
        hallucinations = sum(1 for r in self._verification_log if r.hallucination)
        unverified = sum(1 for r in self._verification_log if r.unverified)
        return {
            "total": total,
            "passed": passed,
            "failed": total - passed - unverified,
            "unverified": unverified,
            "pass_rate": passed / total if total > 0 else 0.0,
            "conflicts": conflicts,
            "hallucinations": hallucinations,
        }

    # ── Internal ──────────────────────────────────────────

    def _compare_residuals(
        self, before: WorldSnapshot, after: WorldSnapshot
    ) -> float:
        """Compare residuals between snapshots. Positive = improved."""
        if not before.residuals or not after.residuals:
            return 0.0

        improvements = []
        for key in before.residuals:
            if key in after.residuals:
                before_abs = abs(before.residuals[key])
                after_abs = abs(after.residuals[key])
                if before_abs > self._residual_threshold:
                    improvement = (before_abs - after_abs) / before_abs
                    improvements.append(improvement)

        return sum(improvements) / len(improvements) if improvements else 0.0

    def _check_criteria(
        self, criteria: List[str], result: Dict[str, Any]
    ) -> tuple:
        """Check which success criteria are met.

        Same field rules as ``verify_simple``: a criterion is met only when
        its key is present with an acceptable value. There is no substring
        or truthiness fallback, so ``{"error": "Unsuccessful run"}`` does
        not meet ``success`` and a valid ``value`` of ``0`` is met.
        """
        met, failed, _first_stop = _check_fields(criteria, result)
        return met, failed

    def _detect_side_effects(
        self, before: WorldSnapshot, after: WorldSnapshot,
        capability_id: str,
    ) -> List[str]:
        """Detect unexpected changes in world state."""
        side_effects = []

        # Check for new entities
        before_entities = set(before.entities.keys())
        after_entities = set(after.entities.keys())
        new_entities = after_entities - before_entities
        if new_entities:
            side_effects.append(f"New entities: {', '.join(list(new_entities)[:5])}")

        # Check for unexpected residual changes
        for key in after.residuals:
            if key not in before.residuals:
                side_effects.append(f"New residual: {key}")

        return side_effects

    def _determine_pass(
        self,
        criteria_met: List[str],
        criteria_failed: List[str],
        residual_improvement: float,
        conflict: bool,
        hallucination: bool,
    ) -> bool:
        """Determine if verification passed."""
        if conflict or hallucination:
            return False
        if criteria_failed:
            return False
        if criteria_met:
            return True
        # No criteria defined — pass if no negative signals
        return not conflict and not hallucination

    def _compute_confidence(
        self,
        passed: bool,
        criteria_met: List[str],
        criteria_failed: List[str],
        residual_improvement: float,
        conflict: bool,
        hallucination: bool,
    ) -> float:
        """Compute confidence in verification result."""
        if conflict or hallucination:
            return 0.1

        base = 0.5
        if passed:
            base = 0.7
        if criteria_met:
            base += 0.1 * min(len(criteria_met), 3)
        if criteria_failed:
            base -= 0.15 * min(len(criteria_failed), 3)
        if residual_improvement > 0.5:
            base += 0.1

        return max(0.0, min(1.0, base))
