"""Offline operator-only scorer & statistical analyzer for Study-W1 (`wd_study_scorer.py`).

Pure Python 3 standard library only (zero repository imports, zero dynamic code execution).
Enforces:
- Exact `2^N` two-sided paired sign-flip permutation test for all `N` via rational subset-sum
  counting (`fractions.Fraction`, zero Monte Carlo randomness, zero CLI seed dependence).
- Three printable primary outcome labels only: `"team_win"`, `"team_loss"`, `"no answer"`.
- Fixed pre-registered regime size check (`expected_n_per_regime = 48` by default in
  `analyze_paired_study` and `--expected-n-w 48 --expected-n-l 48` on CLI).
- Full `wd.study.meter_row.v1` binding (`task_id`, `arm`, `slot`, `pass_index`, contiguous
  0-based `attempt` sequence, study-wide unique `session_id`, `status == "ok"`, positive
  reconciled `usage`) AND complete `(pass_index, slot)` coverage (`A1`=1, `A2`=4, `A3`=4, `A4`=8)
  before scoring any `(task, arm)` pair.
- Missing, incomplete, mismatched, or `unknown` meter evidence is NEVER filled with `0.0`:
  point score is `None` (`unknown`) and contrasts report exact Manski `[0.0, 1.0]` worst/best
  bounds, yielding `"no answer"` whenever outcome flips across bounds.
- Isolated-fault differential replay and maximum 1-to-1 bipartite matching `H` with identical
  duplicate traces folded before matching (`K = 6` max traces/arm; `0/0 = 1.0` ONLY on explicit
  `CLEAN`; `m2_recall = None` on `0`-fault clean controls; `NONE`/missing/invalid/`>K`/wrong-arm
  with valid meter = `0.0`), plus per-regime per-arm co-reported means/sums (`M1`, `M2`, `M3`,
  raw hits, false alarms, Manski bounds) and `author_family` recall stratification.
"""

from __future__ import annotations

import argparse
from fractions import Fraction
import hashlib
from functools import cache
import importlib.util
import json
import math
from pathlib import Path
import sys
from typing import Any


K_MAX_TRACES = 6
ARMS = ("A1", "A2", "A3", "A4")
VENDORS = ("codex", "claude", "gemini", "grok")
MAX_SCORE_DENOM = 27720  # lcm(1..12), exact common denominator of all M1 = 2H/(S+P) for S,P <= 6
REQUIRED_PASS_SLOTS: dict[str, set[tuple[int, int]]] = {
    "A1": {(0, 0)},
    "A2": {(0, 0), (0, 1), (0, 2), (0, 3)},
    "A3": {(0, 0), (0, 1), (0, 2), (0, 3)},
    "A4": {(0, 0), (0, 1), (0, 2), (0, 3), (1, 0), (1, 1), (1, 2), (1, 3)},
}
PRIMARY_SPECS = (
    ("W:A3-A1", "W", "A3", "A1"),
    ("W:A3-A2", "W", "A3", "A2"),
    ("L:A3-A1", "L", "A3", "A1"),
    ("L:A3-A2", "L", "A3", "A2"),
)
SECONDARY_SPECS = (
    ("W:A4-A3", "W", "A4", "A3"),
    ("W:A4-A1", "W", "A4", "A1"),
    ("L:A4-A3", "L", "A4", "A3"),
    ("L:A4-A1", "L", "A4", "A1"),
)


def _is_nonneg_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _to_exact_fraction(val: float | int | Fraction) -> Fraction:
    if isinstance(val, Fraction):
        return val
    if isinstance(val, int) and not isinstance(val, bool):
        return Fraction(val, 1)
    return Fraction(float(val)).limit_denominator(MAX_SCORE_DENOM)


@cache
def _load_evaluator():
    """Always use the adjacent generator, independent of other loaded modules."""
    gen_path = Path(__file__).resolve().parent / "wd_study_gen_i1.py"
    spec = importlib.util.spec_from_file_location("wd_study_gen_i1", gen_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {gen_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.evaluate_module_trace


def _max_bipartite_matching(adj: list[list[int]], n_right: int) -> dict[int, int]:
    match_right: dict[int, int] = {}

    def _dfs(u: int, visited: set[int]) -> bool:
        for v in adj[u]:
            if v in visited:
                continue
            visited.add(v)
            if v not in match_right or _dfs(match_right[v], visited):
                match_right[v] = u
                return True
        return False

    for left_u in range(len(adj)):
        _dfs(left_u, set())
    return {r: l for r, l in match_right.items() if 0 <= r < n_right}


def _valid_trace_shape(trace: Any) -> bool:
    if not isinstance(trace, dict) or set(trace.keys()) != {"module_id", "inputs", "expected"}:
        return False
    if not isinstance(trace["module_id"], str) or not trace["module_id"].strip():
        return False
    inputs = trace["inputs"]
    if not isinstance(inputs, list) or not (1 <= len(inputs) <= 64):
        return False
    for v in inputs:
        if v is not None and (not isinstance(v, int) or isinstance(v, bool)):
            return False
    exp = trace["expected"]
    if exp is not None and (not isinstance(exp, int) or isinstance(exp, bool)):
        return False
    return True


def score_single_submission(
    public_task: dict[str, Any],
    private_oracle: dict[str, Any],
    submission: dict[str, Any] | None,
    *,
    expected_arm: str | None = None,
) -> dict[str, Any]:
    """Scores one `(task, arm)` submission once its bound meter rows are verified `ok`."""
    evaluate_trace = _load_evaluator()
    if public_task.get("task_id") != private_oracle.get("task_id"):
        raise ValueError("Task ID mismatch between public_task and private_oracle")

    faults = private_oracle.get("faults", [])
    planted = len(faults)
    ref_modules = private_oracle["reference_modules"]
    pub_modules = public_task["modules"]

    def _zero_score(reason: str, submitted: int = 0) -> dict[str, Any]:
        return {
            "m1_fault": 0.0, "f_invalid": submitted,
            "m1_f1": 0.0,
            "m2_recall": None if planted == 0 else 0.0,
            "m3_exact": 0.0,
            "hits": 0,
            "submitted": submitted,
            "planted": planted,
            "false_alarms": submitted,
            "matched_fault_ids": [],
            "reason": reason,
        }

    if submission is None or not isinstance(submission, dict):
        return _zero_score("missing_submission")
    if set(submission.keys()) != {"schema", "task_id", "arm", "verdict", "traces"}:
        return _zero_score("invalid_submission_keys")
    if submission.get("schema") != "wd.study.submission.v1":
        return _zero_score("invalid_submission_schema")
    if submission.get("task_id") != public_task["task_id"]:
        return _zero_score("submission_task_id_mismatch")
    if submission.get("arm") not in ARMS:
        return _zero_score("invalid_submission_arm")
    if expected_arm is not None and submission.get("arm") != expected_arm:
        return _zero_score("submission_arm_mismatch")

    verdict = submission.get("verdict")
    traces = submission.get("traces")
    if verdict not in ("CLEAN", "FAULTS", "NONE") or not isinstance(traces, list):
        return _zero_score("invalid_verdict_or_traces")
    if len(traces) > K_MAX_TRACES:
        return _zero_score("exceeded_k_max_traces")

    if verdict == "NONE":
        return _zero_score("explicit_none_verdict")

    if verdict == "CLEAN":
        if len(traces) != 0:
            return _zero_score("clean_with_nonempty_traces")
        if planted == 0:
            return {
                "m1_fault": 1.0, "f_invalid": 0,
                "m1_f1": 1.0,
                "m2_recall": None,
                "m3_exact": 1.0,
                "hits": 0,
                "submitted": 0,
                "planted": 0,
                "false_alarms": 0,
                "matched_fault_ids": [],
                "reason": "explicit_clean_true_negative",
            }
        return _zero_score("false_clean_on_faulted_task")

    if len(traces) == 0:
        return _zero_score("faults_verdict_with_empty_traces")
    if not all(_valid_trace_shape(t) for t in traces):
        return _zero_score("malformed_trace_item")

    submitted = len(traces)
    if planted == 0:
        return _zero_score("false_alarms_on_clean_task", submitted=submitted)

    iso_module_sets: list[list[dict[str, str]]] = []
    for fault in faults:
        t_mid = fault["target_module_id"]
        iso_src = fault["isolated_fault_source"]
        iso_mods = [
            {"module_id": m["module_id"], "source": iso_src} if m["module_id"] == t_mid else m
            for m in ref_modules
        ]
        iso_module_sets.append(iso_mods)

    # Fold identical duplicate traces before matching so repeating 1 multi-fault trace cannot earn 2 hits!
    # Only the first copy can earn a hit. Count each invalid copy,
    # including a repeated trace whose evaluation failed.
    validity = {}
    invalid = 0
    adj: list[list[int]] = []
    for tr in traces:
        mid = tr["module_id"]
        inp = tr["inputs"]
        exp = tr["expected"]
        trace_sig = (mid, tuple(inp), exp)
        if trace_sig in validity:
            invalid += not validity[trace_sig]
            adj.append([])
            continue
        validity[trace_sig] = False

        edges: list[int] = []
        try:
            ref_val = evaluate_trace(ref_modules, mid, inp)
            pub_val = evaluate_trace(pub_modules, mid, inp)
        except (KeyError, ValueError):
            invalid += 1
            adj.append(edges)
            continue

        if exp == ref_val and pub_val != ref_val:
            for j, iso_mods in enumerate(iso_module_sets):
                try:
                    iso_val = evaluate_trace(iso_mods, mid, inp)
                except (KeyError, ValueError):
                    continue
                if iso_val != ref_val:
                    edges.append(j)
        validity[trace_sig] = bool(edges)
        invalid += not edges
        adj.append(edges)

    matching = _max_bipartite_matching(adj, planted)
    hits = len(matching)
    false_alarms = submitted - hits
    m1_f1 = (2.0 * hits) / (submitted + planted)
    m2_recall = hits / planted
    m3_exact = 1.0 if (hits == planted and false_alarms == 0) else 0.0
    matched_fault_ids = [faults[j]["fault_id"] for j in sorted(matching.keys())]

    return {
        "m1_fault": 2 * hits / (hits + invalid + planted),
        "f_invalid": invalid,
        "m1_f1": m1_f1,
        "m2_recall": m2_recall,
        "m3_exact": m3_exact,
        "hits": hits,
        "submitted": submitted,
        "planted": planted,
        "false_alarms": false_alarms,
        "matched_fault_ids": matched_fault_ids,
        "reason": "scored_bipartite",
    }


def validate_arm_meter_evidence(
    entry: dict[str, Any],
    *,
    expected_task_id: str,
    expected_arm: str,
    duplicate_session_ids: set[str],
    external_meter_rows: list[dict[str, Any]] | None = None,
    budget_ms: int = 600000,
) -> tuple[bool, str]:
    """Enforces full `wd.study.meter_row.v1` task/arm/slot/pass/attempt/session binding & coverage."""
    if not isinstance(entry, dict):
        return False, "missing_arm_entry"
    if expected_arm not in REQUIRED_PASS_SLOTS:
        return False, "invalid_expected_arm"

    if "charged_ms" in entry:
        cms = entry["charged_ms"]
        if not _is_nonneg_int(cms) or cms > budget_ms:
            return False, "invalid_or_over_budget_charged_ms"

    if isinstance(entry.get("meter"), str) and entry["meter"] != "ok":
        return False, "runner_meter_flagged_unknown"

    if external_meter_rows is not None:
        rows = external_meter_rows
    elif "meter_rows" in entry:
        rows = entry["meter_rows"]
    elif isinstance(entry.get("meter"), list):
        rows = entry["meter"]
    else:
        return False, "missing_independent_meter_rows"

    if not isinstance(rows, list) or not rows:
        return False, "empty_meter_rows"

    required_pairs = REQUIRED_PASS_SLOTS[expected_arm]
    slot_div = {"A1": 1, "A2": 4, "A3": 4, "A4": 8}[expected_arm]
    max_slot_slice_ms = budget_ms // slot_div
    attempts_by_pair: dict[tuple[int, int], list[int]] = {}
    elapsed_by_pair: dict[tuple[int, int], list[tuple[int, bool]]] = {}
    local_sessions: set[str] = set()
    models_seen: set[tuple[str, str]] = set()

    expected_keys = {
        "schema",
        "task_id",
        "arm",
        "slot",
        "pass_index",
        "attempt",
        "session_id",
        "vendor",
        "model",
        "elapsed_ms",
        "reserved_tokens",
        "status",
        "reason",
        "usage",
    }

    for r in rows:
        if not isinstance(r, dict) or set(r.keys()) != expected_keys:
            return False, "invalid_meter_row_schema_keys"
        if r.get("schema") != "wd.study.meter_row.v1":
            return False, "invalid_meter_row_schema_const"
        if r.get("task_id") != expected_task_id:
            return False, "meter_row_task_id_mismatch"
        if r.get("arm") != expected_arm:
            return False, "meter_row_arm_mismatch"

        slot = r.get("slot")
        p_idx = r.get("pass_index")
        att = r.get("attempt")
        if not (_is_nonneg_int(slot) and _is_nonneg_int(p_idx) and _is_nonneg_int(att)):
            return False, "invalid_slot_pass_or_attempt_type"

        pair = (p_idx, slot)
        if pair not in required_pairs:
            return False, "out_of_range_pass_or_slot"

        sid = r.get("session_id")
        if not isinstance(sid, str) or not sid.strip():
            return False, "invalid_session_id"
        if sid in local_sessions or sid in duplicate_session_ids:
            return False, "duplicate_session_id_reuse"
        local_sessions.add(sid)

        vendor = r.get("vendor")
        model = r.get("model")
        if vendor not in VENDORS or not isinstance(model, str) or not model.strip():
            return False, "invalid_vendor_or_model"
        models_seen.add((vendor, model))

        el_ms = r.get("elapsed_ms")
        res_tok = r.get("reserved_tokens")
        if not _is_nonneg_int(el_ms) or not _is_nonneg_int(res_tok) or res_tok <= 0:
            return False, "invalid_elapsed_or_reserved_tokens"
        reason_str = r.get("reason")
        if not isinstance(reason_str, str) or not reason_str.strip():
            return False, "invalid_reason"
        if r.get("status") != "ok":
            return False, "meter_row_status_unknown"

        is_cutoff = reason_str.startswith("cutoff")
        if not is_cutoff and el_ms > max_slot_slice_ms:
            return False, "non_cutoff_elapsed_exceeds_slot_slice"

        u = r.get("usage")
        if not isinstance(u, dict):
            return False, "missing_usage_dict"
        allowed_u = {
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
            "reasoning_tokens",
            "call_count",
        }
        if not ({"input_tokens", "output_tokens", "total_tokens"} <= set(u.keys()) <= allowed_u):
            return False, "invalid_usage_keys"
        in_t, out_t, tot_t = u["input_tokens"], u["output_tokens"], u["total_tokens"]
        if not (_is_nonneg_int(in_t) and _is_nonneg_int(out_t) and _is_nonneg_int(tot_t)):
            return False, "invalid_usage_token_types"
        if (in_t + out_t) != tot_t or tot_t <= 0:
            return False, "usage_sum_mismatch_or_zero"
        if tot_t > res_tok:
            return False, "total_tokens_exceeds_reserved_tokens"

        for opt_k in ("cached_input_tokens", "cache_write_input_tokens", "reasoning_tokens", "call_count"):
            opt_v = u.get(opt_k)
            if opt_v is not None and not _is_nonneg_int(opt_v):
                return False, f"invalid_optional_usage_{opt_k}"
        cached_in = u.get("cached_input_tokens") or 0
        cache_wr = u.get("cache_write_input_tokens") or 0
        reas_tok = u.get("reasoning_tokens") or 0
        call_cnt = u.get("call_count")
        if cached_in > in_t or cache_wr > in_t or (cached_in + cache_wr) > in_t:
            return False, "cache_tokens_exceed_input_tokens"
        if reas_tok > out_t:
            return False, "reasoning_tokens_exceed_output_tokens"
        if call_cnt is not None and call_cnt <= 0:
            return False, "zero_call_count"

        attempts_by_pair.setdefault(pair, []).append(att)
        elapsed_by_pair.setdefault(pair, []).append((el_ms, is_cutoff))

    if set(attempts_by_pair.keys()) != required_pairs:
        return False, "incomplete_slot_or_pass_coverage"

    for pair, att_list in attempts_by_pair.items():
        ordered = sorted(att_list)
        if ordered != list(range(len(ordered))):
            return False, f"non_contiguous_attempts_at_{pair}"

    # Reconcile meter elapsed_ms against runner charged_ms while preserving real reconciled timeouts!
    # On a real timeout (`reason` starts with `"cutoff"`), Supervisor elapsed_ms may slightly exceed
    # the slot slice while runner charges the full capped slot slice (`cost = min(elapsed, remaining)`).
    # On a non-cutoff slot, total meter elapsed_ms cannot exceed runner's total `charged_ms`.
    for pair, el_items in elapsed_by_pair.items():
        non_cutoff_sum = sum(ms for ms, cut in el_items if not cut)
        if non_cutoff_sum > max_slot_slice_ms:
            return False, f"slot_non_cutoff_elapsed_exceeds_slice_at_{pair}"

    if "charged_ms" in entry:
        cms = entry["charged_ms"]
        min_required_charge = 0
        for pair, el_items in elapsed_by_pair.items():
            raw_slot_sum = sum(ms for ms, _ in el_items)
            has_cutoff = any(cut for _, cut in el_items)
            if not has_cutoff:
                min_required_charge += raw_slot_sum
            else:
                # A timed-out slot in runner exhausted its remaining slice (at least 1ms, and if raw_slot_sum
                # exceeds max_slot_slice_ms, runner charged the full slot slice up to shared overhead).
                # Specifically, runner charged_ms can never be smaller than min(raw_slot_sum, max_slot_slice_ms // 2)
                # when a slot genuinely timed out at its deadline!
                min_required_charge += min(raw_slot_sum, max(1, max_slot_slice_ms // 2))
        if cms < min_required_charge:
            return False, "conflicting_elapsed_vs_charged_ms"

    if expected_arm in ("A1", "A2") and len(models_seen) != 1:
        return False, "homogeneous_arm_vendor_or_model_drift"

    if expected_arm in ("A3", "A4"):
        if any(row["vendor"] != VENDORS[row["slot"]] for row in rows):
            return False, "mixed_arm_slot_vendor_mismatch"
        if len(models_seen) != len(VENDORS):
            return False, "mixed_arm_model_drift"
    return True, "ok"


def paired_sign_flip_exact_fraction(diffs: list[float | int | Fraction]) -> Fraction:
    """Exact two-sided `2^N` paired sign-flip permutation p-value via integer subset-sum DP."""
    n = len(diffs)
    if n == 0:
        raise ValueError("paired_sign_flip requires at least 1 paired difference")
    fracs = [_to_exact_fraction(d) for d in diffs]
    den = 1
    for f in fracs:
        den = (den * f.denominator) // math.gcd(den, f.denominator)
    whole = [int(f * den) for f in fracs]
    observed = abs(sum(whole))
    if observed == 0:
        return Fraction(1, 1)

    counts: dict[int, int] = {0: 1}
    for w in whole:
        a = abs(w)
        if a == 0:
            counts = {s: c * 2 for s, c in counts.items()}
        else:
            nxt: dict[int, int] = {}
            for s, c in counts.items():
                nxt[s + a] = nxt.get(s + a, 0) + c
                nxt[s - a] = nxt.get(s - a, 0) + c
            counts = nxt

    ge = sum(c for s, c in counts.items() if abs(s) >= observed)
    return Fraction(ge, 1 << n)


def paired_sign_flip_pvalue(diffs: list[float | int | Fraction]) -> float:
    """Exact two-sided `2^N` paired sign-flip permutation p-value as float (deterministic, no seed)."""
    return float(paired_sign_flip_exact_fraction(diffs))


def holm_bonferroni(
    raw_pvalues: dict[str, float | Fraction],
    *,
    alpha: float | Fraction = Fraction(5, 100),
) -> dict[str, dict[str, Any]]:
    """Exact rational step-down Holm-Bonferroni multiplicity adjustment."""
    m = len(raw_pvalues)
    alpha_f = _to_exact_fraction(alpha) if not isinstance(alpha, Fraction) else alpha
    exact_map = {
        k: (v if isinstance(v, Fraction) else Fraction(str(v)))
        for k, v in raw_pvalues.items()
    }
    ordered = sorted(exact_map.items(), key=lambda kv: (kv[1], kv[0]))
    out: dict[str, dict[str, Any]] = {}
    prev_adj = Fraction(0, 1)
    stopped = False
    for rank_idx, (name, p_frac) in enumerate(ordered):
        k_rem = m - rank_idx
        adj_p = min(Fraction(1, 1), max(prev_adj, p_frac * k_rem))
        prev_adj = adj_p
        threshold = alpha_f / k_rem
        if not stopped and p_frac <= threshold:
            reject = True
        else:
            stopped = True
            reject = False
        out[name] = {
            "raw_p": float(p_frac),
            "holm_adjusted_p": float(adj_p),
            "step_threshold": float(threshold),
            "reject": reject,
        }
    return out


def _evaluate_contrast_series(pairs: list[tuple[float | None, float | None]]) -> dict[str, Any]:
    n_total = len(pairs)
    obs_diffs: list[Fraction] = []
    low_diffs: list[Fraction] = []
    high_diffs: list[Fraction] = []
    unknown_pairs = 0

    for x, y in pairs:
        if x is not None and y is not None:
            d = _to_exact_fraction(x) - _to_exact_fraction(y)
            obs_diffs.append(d)
            low_diffs.append(d)
            high_diffs.append(d)
        else:
            unknown_pairs += 1
            x_low = Fraction(0) if x is None else _to_exact_fraction(x)
            y_low = Fraction(1) if y is None else _to_exact_fraction(y)
            x_high = Fraction(1) if x is None else _to_exact_fraction(x)
            y_high = Fraction(0) if y is None else _to_exact_fraction(y)
            low_diffs.append(x_low - y_low)
            high_diffs.append(x_high - y_high)

    low_mean_f = sum(low_diffs, Fraction(0)) / n_total
    high_mean_f = sum(high_diffs, Fraction(0)) / n_total
    obs_mean_f = (sum(obs_diffs, Fraction(0)) / len(obs_diffs)) if obs_diffs else None

    p_low_f = paired_sign_flip_exact_fraction(low_diffs)
    p_high_f = paired_sign_flip_exact_fraction(high_diffs)
    p_obs_f = paired_sign_flip_exact_fraction(obs_diffs) if obs_diffs else Fraction(1, 1)

    return {
        "n_total": n_total,
        "n_observed": len(obs_diffs),
        "unknown_pairs": unknown_pairs,
        "observed_mean_diff": float(obs_mean_f) if obs_mean_f is not None else None,
        "manski_bounds": [float(low_mean_f), float(high_mean_f)],
        "_low_mean_f": low_mean_f,
        "_high_mean_f": high_mean_f,
        "_p_low_f": p_low_f,
        "_p_high_f": p_high_f,
        "p_observed": float(p_obs_f),
        "p_manski_low": float(p_low_f),
        "p_manski_high": float(p_high_f),
    }


def _outcome_label(mean_diff: Fraction, rejected: bool) -> tuple[str, str]:
    """Exactly three printable Study-W1 primary outcomes (team_win, team_loss, no answer) + reason."""
    if mean_diff == 0:
        return "no answer", "zero_mean_difference"
    if not rejected:
        return "no answer", "holm_null_not_rejected"
    return ("team_win", "holm_rejected_positive") if mean_diff > 0 else ("team_loss", "holm_rejected_negative")


def analyze_paired_study(
    paired_records: list[dict[str, Any]],
    *,
    alpha: float = 0.05,
    expected_n_w: int | None = 48,
    expected_n_l: int | None = 48,
) -> dict[str, Any]:
    """Analyzes Regime W and Regime L separately (never pooled) with exact Holm-4 & Manski bounds."""
    by_regime: dict[str, list[dict[str, Any]]] = {"W": [], "L": []}
    for rec in paired_records:
        reg = rec["regime"]
        if reg not in by_regime:
            raise ValueError(f"Unexpected regime {reg!r}")
        by_regime[reg].append(rec)

    if expected_n_w is not None and len(by_regime["W"]) != expected_n_w:
        raise ValueError(f"Regime W task count {len(by_regime['W'])} != pre-frozen expected_n_w={expected_n_w}")
    if expected_n_l is not None and len(by_regime["L"]) != expected_n_l:
        raise ValueError(f"Regime L task count {len(by_regime['L'])} != pre-frozen expected_n_l={expected_n_l}")
    if len(by_regime["W"]) == 0 or len(by_regime["L"]) == 0:
        raise ValueError("Both Regime W and Regime L must have >= 1 task")

    alpha_f = Fraction(str(alpha))
    primary_raw: dict[str, dict[str, Any]] = {}
    worst_p_for_holm: dict[str, Fraction] = {}
    best_p_for_holm: dict[str, Fraction] = {}

    for label, reg, arm_x, arm_y in PRIMARY_SPECS:
        pairs = [(r["scores"].get(arm_x), r["scores"].get(arm_y)) for r in by_regime[reg]]
        stats = _evaluate_contrast_series(pairs)
        primary_raw[label] = stats
        worst_p_for_holm[label] = stats["_p_low_f"]
        best_p_for_holm[label] = stats["_p_high_f"]

    holm_low = holm_bonferroni(worst_p_for_holm, alpha=alpha_f)
    holm_high = holm_bonferroni(best_p_for_holm, alpha=alpha_f)

    # For a fixed sign, the exact two-sided sign-flip tail is monotone
    # towards zero: count subsets whose signed sum is nonpositive, doubled.
    # A crossing interval can reach p=1. Holm is monotone in all four p's.
    # Use their simultaneous upper envelope even if extrema cannot co-occur.
    upper = {
        label: (Fraction(1) if s["_low_mean_f"] <= 0 <= s["_high_mean_f"]
                else max(s["_p_low_f"], s["_p_high_f"]))
        for label, s in primary_raw.items()
    }
    conservative = holm_bonferroni(upper, alpha=alpha_f)
    primary_out: dict[str, Any] = {}
    for label, stats in primary_raw.items():
        out_low, reason_low = _outcome_label(stats["_low_mean_f"], holm_low[label]["reject"])
        out_high, reason_high = _outcome_label(stats["_high_mean_f"], holm_high[label]["reject"])
        if not conservative[label]["reject"]:
            verdict, verdict_reason = "no answer", "holm_not_robust_to_unknowns"
        elif out_low == out_high:
            verdict = out_low
            verdict_reason = reason_low if reason_low == reason_high else f"{reason_low}/{reason_high}"
        else:
            verdict = "no answer"
            verdict_reason = f"manski_bounds_flip:{out_low}_vs_{out_high}"

        clean_stats = {k: v for k, v in stats.items() if not k.startswith("_")}
        primary_out[label] = {
            **clean_stats,
            "holm_conservative": conservative[label],
            "holm_manski_low": holm_low[label],
            "holm_manski_high": holm_high[label],
            "verdict": verdict,
            "verdict_reason": verdict_reason,
        }

    secondary_out: dict[str, Any] = {}
    for label, reg, arm_x, arm_y in SECONDARY_SPECS:
        pairs = [(r["scores"].get(arm_x), r["scores"].get(arm_y)) for r in by_regime[reg]]
        stats = _evaluate_contrast_series(pairs)
        low_f, high_f = stats["_low_mean_f"], stats["_high_mean_f"]
        clean_stats = {k: v for k, v in stats.items() if not k.startswith("_")}
        verdict = "no answer" if (low_f < 0 < high_f) else "secondary_estimate"
        secondary_out[label] = {**clean_stats, "verdict": verdict}

    is_synthetic = not (len(by_regime["W"]) == 48 and len(by_regime["L"]) == 48)
    return {
        "schema": "wd.study.analysis_report.v1",
        "alpha": alpha,
        "synthetic_only": is_synthetic,
        "evaluation_mode": "synthetic_fixture_non_study" if is_synthetic else "confirmatory_48x2",
        "primary_contrasts": primary_out,
        "secondary_contrasts": secondary_out,
    }


def evaluate_leak_screen(*, half_correct: int, full_correct: int, n: int = 128) -> dict[str, Any]:
    if n != 128:
        raise ValueError("Pre-frozen Study-W1 binomial leak gate requires n=128")
    if not (_is_nonneg_int(half_correct) and _is_nonneg_int(full_correct)):
        raise ValueError("Leak counts must be non-negative integers")
    if not (0 <= half_correct <= n and 0 <= full_correct <= n):
        raise ValueError("Invalid leak counts")

    p_null = Fraction(1, 4)
    cdf = sum(math.comb(n, k) * (p_null ** k) * ((1 - p_null) ** (n - k)) for k in range(half_correct + 1))

    half_pass = half_correct <= 23
    full_pass = full_correct >= 96
    return {
        "n": n,
        "half_correct": half_correct,
        "full_correct": full_correct,
        "half_binom_p_at_025": float(cdf),
        "half_pass": half_pass,
        "full_pass": full_pass,
        "pass": bool(half_pass and full_pass),
    }


def evaluate_paired_repeat_sd(
    run1_scores: list[float],
    run2_scores: list[float],
    *,
    max_sd: float = 0.25,
) -> dict[str, Any]:
    if len(run1_scores) != len(run2_scores) or len(run1_scores) < 2:
        raise ValueError("Need >= 2 paired solo repeat scores")
    diffs = [float(a) - float(b) for a, b in zip(run1_scores, run2_scores)]
    mean_d = sum(diffs) / len(diffs)
    var_d = sum((d - mean_d) ** 2 for d in diffs) / (len(diffs) - 1)
    sd_d = math.sqrt(var_d)
    return {
        "n_pairs": len(diffs),
        "paired_diff_sd": sd_d,
        "max_sd": max_sd,
        "stop_triggered": sd_d > max_sd,
    }


def _load_runs_and_independent_meters(
    runs_path: Path,
    meters_path: Path | None,
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], list[dict[str, Any]]] | None, set[str]]:
    runs_by_task: dict[str, dict[str, Any]] = {}
    if runs_path.is_file():
        loaded = json.loads(runs_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("runs JSON root must be a dict keyed by task_id")
        runs_by_task = loaded
    elif runs_path.is_dir():
        subdirs = sorted(p for p in runs_path.iterdir() if p.is_dir())
        if subdirs:
            for sd in subdirs:
                block = json.loads((sd / "block.json").read_text(encoding="utf-8"))
                if block.get("task_id") != sd.name:
                    raise ValueError(f"Block identity mismatch: {sd.name}")
                recovered = {}
                for arm in ARMS:
                    path = sd / f"{arm}-result.json"
                    if not path.is_file():
                        continue
                    entry = json.loads(path.read_text(encoding="utf-8"))
                    sub = entry.get("submission") or {}
                    if sub.get("task_id") != sd.name or sub.get("arm") != arm:
                        raise ValueError(f"Journal identity mismatch: {path}")
                    recovered[arm] = entry
                complete = sd / "complete.json"
                if complete.is_file():
                    doc = json.loads(complete.read_text(encoding="utf-8"))
                    if set(recovered) != set(ARMS) or doc != recovered:
                        raise ValueError(f"Conflicting journal results: {sd.name}")
                runs_by_task[sd.name] = recovered
        else:
            for rf in sorted(runs_path.glob("*.json")):
                doc = json.loads(rf.read_text(encoding="utf-8"))
                tid = doc.get("task_id") or rf.stem
                runs_by_task[tid] = doc.get("arms", doc)
    else:
        raise FileNotFoundError(f"Runs path not found: {runs_path}")

    ext_meters: dict[tuple[str, str], list[dict[str, Any]]] | None = None
    all_rows_for_sid_check: list[dict[str, Any]] = []

    if meters_path is not None:
        ext_meters = {}
        raw_list: list[Any] = []
        if meters_path.is_file():
            text = meters_path.read_text(encoding="utf-8").strip()
            if text.startswith("["):
                raw_list = json.loads(text)
            else:
                raw_list = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
        elif meters_path.is_dir():
            for mf in sorted(meters_path.glob("*.json*")):
                t = mf.read_text(encoding="utf-8").strip()
                if not t:
                    continue
                if t.startswith("["):
                    raw_list.extend(json.loads(t))
                elif mf.suffix == ".jsonl":
                    raw_list.extend(json.loads(ln) for ln in t.splitlines() if ln.strip())
                else:
                    raw_list.append(json.loads(t))
        else:
            raise FileNotFoundError(f"Meters path not found: {meters_path}")

        for item in raw_list:
            if not isinstance(item, dict):
                raise ValueError("Malformed external meter row")
            all_rows_for_sid_check.append(item)
            key = (str(item.get("task_id", "")), str(item.get("arm", "")))
            ext_meters.setdefault(key, []).append(item)
    else:
        for arm_map in runs_by_task.values():
            if not isinstance(arm_map, dict):
                continue
            for arm in ARMS:
                entry = arm_map.get(arm)
                if not isinstance(entry, dict):
                    continue
                rows = entry.get("meter_rows") if "meter_rows" in entry else entry.get("meter")
                if isinstance(rows, list):
                    for item in rows:
                        if isinstance(item, dict):
                            all_rows_for_sid_check.append(item)

    sid_counts: dict[str, int] = {}
    for r in all_rows_for_sid_check:
        sid = r.get("session_id")
        if isinstance(sid, str) and sid.strip():
            sid_counts[sid] = sid_counts.get(sid, 0) + 1
    duplicate_sids = {sid for sid, cnt in sid_counts.items() if cnt > 1}

    return runs_by_task, ext_meters, duplicate_sids


def _summarize_co_reported_arms(
    per_task_details: dict[str, dict[str, Any]],
    regimes_by_task: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """Co-reports M1, M2 (over faulted tasks), M3, raw hits, planted, false alarms & Manski bounds."""
    out: dict[str, dict[str, Any]] = {}
    for reg in ("W", "L"):
        tids = [tid for tid, r in regimes_by_task.items() if r == reg]
        n_reg = len(tids)
        reg_summary: dict[str, Any] = {}
        for arm in ARMS:
            primary = []
            invalid_sum = redundant_valid = 0
            pooled = {k: 0 for k in ("raw", "distinct", "redundant", "truncated")}
            pool_n = 0
            m1_obs: list[float] = []
            m1_low: list[float] = []
            m1_high: list[float] = []
            m2_obs: list[float] = []
            m3_obs: list[float] = []
            hits_sum = 0
            submitted_sum = 0
            planted_sum = 0
            false_alarms_sum = 0
            unknown_count = 0

            for tid in tids:
                d = per_task_details[tid][arm]
                if not d["meter_valid"] or d["m1_f1"] is None:
                    unknown_count += 1
                    m1_low.append(0.0)
                    m1_high.append(1.0)
                else:
                    v = float(d["m1_f1"])
                    primary.append(d["m1_fault"])
                    invalid_sum += d["f_invalid"]
                    redundant_valid += d["submitted"] - d["hits"] - d["f_invalid"]
                    pool = d.get("pool")
                    if pool is not None:
                        if (not isinstance(pool, dict)
                                or not all(_is_nonneg_int(pool.get(k)) for k in pooled)
                                or pool["raw"] != pool["distinct"] + pool["redundant"]
                                or pool["truncated"] != max(0, pool["distinct"] - K_MAX_TRACES)
                                or pool["distinct"] - pool["truncated"] != d["submitted"]):
                            raise ValueError("Inconsistent witness pool")
                        pool_n += 1
                        for key in pooled:
                            pooled[key] += pool[key]
                    m1_obs.append(v)
                    m1_low.append(v)
                    m1_high.append(v)
                    if d["m2_recall"] is not None:
                        m2_obs.append(float(d["m2_recall"]))
                    m3_obs.append(float(d["m3_exact"]))
                    hits_sum += int(d["hits"])
                    submitted_sum += int(d["submitted"])
                    planted_sum += int(d["planted"])
                    false_alarms_sum += int(d["false_alarms"])

            clean = [per_task_details[t][arm] for t in tids
                     if per_task_details[t][arm]["meter_valid"]
                     and per_task_details[t][arm]["planted"] == 0]
            false_positive = sum(d["control_alarm"] for d in clean)
            observed_counts = {}
            for field in ("crash_count", "timeout_count", "over_limit_count"):
                values = [per_task_details[t][arm][field] for t in tids]
                observed_counts[field] = sum(v for v in values if v is not None)
                observed_counts[field + "_unknown_tasks"] = values.count(None)
            reg_summary[arm] = {
                **observed_counts,
                "clean_observed": len(clean),
                "clean_false_positive_count": false_positive,
                "clean_false_positive_rate": false_positive / len(clean) if clean else None,
                "n_tasks": n_reg,
                "n_observed": len(m1_obs),
                "n_observed_faulted": len(m2_obs),
                "unknown_meter_count": unknown_count,
                "m1_fault_observed_mean": sum(primary) / len(primary) if primary else None,
                "m1_fault_manski_bounds": [
                    sum(primary) / n_reg, (sum(primary) + unknown_count) / n_reg
                ] if n_reg else [0.0, 0.0],
                "observed_f_invalid_total": invalid_sum,
                "observed_redundant_valid_total": redundant_valid,
                "pool": pooled if pool_n else None,
                "pool_observed_tasks": pool_n,
                "m1_f1_observed_mean": (sum(m1_obs) / len(m1_obs)) if m1_obs else None,
                "m1_f1_manski_bounds": [
                    (sum(m1_low) / n_reg) if n_reg else 0.0,
                    (sum(m1_high) / n_reg) if n_reg else 0.0,
                ],
                "m2_recall_faulted_observed_mean": (sum(m2_obs) / len(m2_obs)) if m2_obs else None,
                "m3_exact_observed_mean": (sum(m3_obs) / len(m3_obs)) if m3_obs else None,
                "observed_hits_total": hits_sum,
                "observed_submitted_total": submitted_sum,
                "observed_planted_total": planted_sum,
                "observed_false_alarms_total": false_alarms_sum,
            }
        out[reg] = reg_summary
    return out


def verify_dataset(public, private, addendum):
    manifest = json.loads((public / "public_manifest.json").read_bytes())
    key = json.loads((private / "key_manifest.json").read_bytes())
    seed = bytes.fromhex((private / "seed.txt").read_text(encoding="ascii").strip())
    commitment = hashlib.sha256(seed).hexdigest()
    if (len(seed) != 32 or addendum["seed_commitment_sha256"] != commitment
            or manifest["seed_commitment_sha256"] != commitment
            or manifest["templates_sha256"] != addendum["templates_sha256"]
            or len(addendum["templates_sha256"]) != 64):
        raise ValueError("Invalid study commitment")
    for field in ("seed_commitment_sha256", "templates_sha256", "n_w", "n_l", "task_public_sha256"):
        if key[field] != manifest[field]:
            raise ValueError(f"Key manifest mismatch for {field}")
    for directory, suffix, doc in ((private, "oracle", key), (public, "public", manifest)):
        name = f"leak_screen_{suffix}"
        if hashlib.sha256((directory / (name + ".json")).read_bytes()).hexdigest() != doc[name + "_sha256"]:
            raise ValueError("Leak screen digest mismatch")
    for directory, expected in ((private / "oracles", key["task_oracle_sha256"]),
                                (public / "tasks", manifest["task_public_sha256"])):
        actual = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.glob("*.json")}
        if actual != expected or set(actual) != set(manifest["task_public_sha256"]):
            raise ValueError("Committed file mismatch")


def _freeze_json(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate commitment key")
        return obj

    return json.loads(raw, object_pairs_hook=unique)


def _verify_time_policy(commitments, budget_ms, *, practice):
    root = Path(__file__).resolve().parent
    try:
        raw = (root / "time-policy.json").read_bytes()
        manifest = _freeze_json((root / "MANIFEST-S0.json").read_bytes())
        policy = _freeze_json(raw)
        pinned = manifest["sha256"]["time-policy.json"]
        templates = manifest["templates_sha256"]
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Missing or invalid time policy or S0 manifest") from exc

    digest = hashlib.sha256(raw).hexdigest()
    if (digest != pinned or not isinstance(policy, dict)
            or set(policy) != {"schema", "grid_ms", "practice_limit_ms"}
            or policy["schema"] != "wd.study.time_policy.v1"
            or policy["grid_ms"] != [300000, 400000, 500000, 600000]
            or any(type(ms) is not int for ms in policy["grid_ms"])
            or type(policy["practice_limit_ms"]) is not int
            or policy["practice_limit_ms"] != 600000):
        raise ValueError("Invalid frozen time policy")

    field = "practice_limit_ms" if practice else "budget_ms"
    required = {"templates_sha256", "seed_commitment_sha256", "time_policy_sha256", field}
    if (not isinstance(commitments, dict) or not required.issubset(commitments)
            or (practice and set(commitments) != required)
            or commitments["time_policy_sha256"] != digest
            or commitments["templates_sha256"] != templates
            or type(commitments[field]) is not int or type(budget_ms) is not int
            or commitments[field] != budget_ms or budget_ms != policy["practice_limit_ms"]):
        raise ValueError("Invalid time commitment or budget")
    for value in (templates, commitments["seed_commitment_sha256"]):
        if (not isinstance(value, str) or len(value) != 64
                or any(c not in "0123456789abcdef" for c in value)):
            raise ValueError("Invalid commitment digest")
    return digest


def verify_commitments(public, private, addendum, budget_ms):
    """Check the operator-provided freeze before reading submissions."""
    _verify_time_policy(addendum, budget_ms, practice=False)
    verify_dataset(public, private, addendum)
    if (addendum["best_solo"] not in VENDORS or set(addendum["models"]) != set(VENDORS)
            or not all(isinstance(v, str) and v.strip() for v in addendum["models"].values())):
        raise ValueError("Invalid study commitment or model freeze")


def verify_block(block, freeze):
    order = block.get("order")
    if block.get("study") is not True or block.get("replay_supplied") is not True:
        raise ValueError("Committed journal requires public replay")
    if (not isinstance(order, list) or sorted(order) != sorted(ARMS)
            or type(block.get("budget_ms")) is not int
            or block.get("budget_ms") != freeze["budget_ms"]
            or block.get("best") != freeze["best_solo"]):
        raise ValueError("Block allocation differs from freeze")
    return order


def verify_assignment(rows, arm, freeze):
    """Reject observed model drift even when usage reconciliation failed."""
    for row in rows:
        if not isinstance(row, dict):
            continue
        slot = row.get("slot")
        if not _is_nonneg_int(slot) or slot >= len(VENDORS):
            continue
        vendor = freeze["best_solo"] if arm in ("A1", "A2") else VENDORS[slot]
        if (row.get("vendor") not in (None, vendor)
                or row.get("model") not in (None, freeze["models"][vendor])):
            raise ValueError("Model or vendor differs from addendum")


def score_study_directory(
    *,
    tasks_dir: Path | str,
    key_dir: Path | str,
    runs_path: Path | str,
    meters_path: Path | str | None = None,
    budget_ms: int = 600000,
    expected_n_w: int | None = None,
    expected_n_l: int | None = None,
    strict_committed: bool = False,
    addendum: dict | None = None,
) -> dict[str, Any]:
    """Offline end-to-end scorer enforcing `public_sha256`, full meter binding/coverage, and Manski bounds."""
    t_root = Path(tasks_dir)
    k_root = Path(key_dir)
    r_path = Path(runs_path)
    m_path = Path(meters_path) if meters_path is not None else None

    pub_manifest_path = t_root / "public_manifest.json"
    pub_manifest = None
    if pub_manifest_path.is_file():
        pub_manifest = json.loads(pub_manifest_path.read_text(encoding="utf-8"))

    if strict_committed:
        if m_path is None:
            raise ValueError("Committed scoring requires independent meter rows")
        expected_n_w = 48 if expected_n_w is None else expected_n_w
        expected_n_l = 48 if expected_n_l is None else expected_n_l
        if expected_n_w != 48 or expected_n_l != 48:
            raise ValueError("Committed Stage-3 scoring requires strictly 48W + 48L tasks")
    else:
        if expected_n_w is None:
            expected_n_w = int(pub_manifest["n_w"]) if pub_manifest is not None else 48
        if expected_n_l is None:
            expected_n_l = int(pub_manifest["n_l"]) if pub_manifest is not None else 48

    if strict_committed:
        if not addendum:
            raise ValueError("Stage 3 requires the frozen addendum")
        verify_commitments(t_root, k_root, addendum, budget_ms)
        if (pub_manifest["n_w"], pub_manifest["n_l"]) != (48, 48):
            raise ValueError("Wrong manifest sample size")

    task_files = sorted((t_root / "tasks").glob("*.json")) if (t_root / "tasks").is_dir() else sorted(t_root.glob("*.json"))
    if not task_files:
        raise ValueError(f"Zero public task files found in {t_root}")

    runs_by_task, ext_meters, duplicate_sids = _load_runs_and_independent_meters(r_path, m_path)

    if ext_meters is not None and any(t not in runs_by_task or a not in ARMS for t, a in ext_meters):
        raise ValueError("Unattributed external meter rows")
    block_orders = {}
    paired_records: list[dict[str, Any]] = []
    per_task_details: dict[str, dict[str, Any]] = {}
    regimes_by_task: dict[str, str] = {}
    clean_counts_by_regime: dict[str, int] = {"W": 0, "L": 0}
    strata_hits: dict[str, dict[str, list[int]]] = {arm: {} for arm in ARMS}
    ora_dir = (k_root / "oracles") if (k_root / "oracles").is_dir() else k_root
    oracle_files = {p.stem for p in ora_dir.glob("*.json") if p.name != "key_manifest.json" and p.name != "leak_screen_oracle.json"}

    class_hits = {arm: {} for arm in ARMS}
    frozen_models = {}
    seen_public_ids: set[str] = set()
    for tf in task_files:
        if tf.name in ("public_manifest.json", "leak_screen_public.json"):
            continue
        pub_bytes = tf.read_bytes()
        pub_sha = hashlib.sha256(pub_bytes).hexdigest()
        pub_doc = json.loads(pub_bytes.decode("utf-8"))
        tid = pub_doc["task_id"]
        if tid != tf.stem:
            raise ValueError("Public filename and task ID disagree")
        if tid in seen_public_ids:
            raise ValueError(f"Duplicate public task_id: {tid}")
        seen_public_ids.add(tid)
        if pub_manifest is not None:
            manifest_shas = pub_manifest.get("task_public_sha256", {})
            if manifest_shas.get(tid) != pub_sha:
                raise ValueError(f"Public manifest SHA-256 mismatch for {tid}")
        regimes_by_task[tid] = pub_doc["regime"]

        of = ora_dir / f"{tid}.json"
        if not of.is_file():
            raise FileNotFoundError(f"Missing private_oracle for {tid}: {of}")
        ora_doc = json.loads(of.read_text(encoding="utf-8"))
        if ora_doc["public_sha256"] != pub_sha:
            raise ValueError(f"Tamper/mismatch on {tid}: oracle public_sha256 != actual public task SHA-256")
        if len(ora_doc["faults"]) == 0:
            clean_counts_by_regime[pub_doc["regime"]] += 1

        arm_entries = runs_by_task.get(tid, {})
        if strict_committed:
            if not r_path.is_dir():
                raise ValueError("Committed scoring requires block journals")
            block = json.loads((r_path / tid / "block.json").read_bytes())
            order = verify_block(block, addendum)
            if set(arm_entries) != set(order[:len(arm_entries)]):
                raise ValueError("Non-prefix journal")
            block_orders[tid] = order
        scores_m1: dict[str, float | None] = {}
        task_arm_detail: dict[str, Any] = {}
        fault_family_by_id = {f["fault_id"]: f["author_family"] for f in ora_doc["faults"]}

        for arm in ARMS:
            entry = arm_entries.get(arm) if isinstance(arm_entries, dict) else None
            ext_rows = ext_meters.get((tid, arm), []) if ext_meters is not None else None
            if strict_committed:
                verify_assignment(ext_rows, arm, addendum)
            if entry is None and r_path.is_dir() and (r_path / tid / "block.json").is_file():
                ext_rows = []  # interrupted before an atomic arm result
            counters = {}
            for field in ("crash_count", "timeout_count", "over_limit_count"):
                value = entry.get(field) if isinstance(entry, dict) else None
                if value is not None and not _is_nonneg_int(value):
                    raise ValueError(f"Invalid {field}")
                counters[field] = value
            if strict_committed and arm == "A4" and entry is not None:
                status = entry.get("replay_status")
                errors = entry.get("replay_error_count")
                if (not _is_nonneg_int(errors) or (status, errors > 0) not in
                        {("complete", False), ("partial", True), ("not_run", False)}
                        or (status == "not_run" and entry.get("meter") != "unknown")):
                    raise ValueError("Invalid A4 replay evidence")
                counters.update(replay_status=status, replay_error_count=errors)
            meter_ok, meter_reason = validate_arm_meter_evidence(
                entry if isinstance(entry, dict) else {},
                expected_task_id=tid,
                expected_arm=arm,
                duplicate_session_ids=duplicate_sids,
                external_meter_rows=ext_rows,
                budget_ms=budget_ms,
            )
            if not meter_ok:
                scores_m1[arm] = None
                task_arm_detail[arm] = {
                    "meter_valid": False, **counters,
                    "m1_fault": None, "f_invalid": None, "m1_f1": None, "pool": None,
                    "reason": f"unknown_meter:{meter_reason}",
                }
                continue

            rows = ext_rows if ext_rows is not None else entry.get("meter_rows", entry.get("meter"))
            for row in rows:
                # The solo model must stay identical in A1 and A2 across
                # all tasks. Each mixed vendor keeps one model across passes.
                key = "solo" if arm in ("A1", "A2") else row["vendor"]
                identity = (row["vendor"], row["model"])
                if strict_committed:
                    required = addendum["best_solo"] if key == "solo" else key
                    if identity != (required, addendum["models"][required]):
                        raise ValueError("Model or vendor differs from addendum")
                if frozen_models.setdefault(key, identity) != identity:
                    raise ValueError(f"Model drift for {key} at {tid}/{arm}")

            scored = score_single_submission(
                pub_doc,
                ora_doc,
                entry.get("submission") if isinstance(entry, dict) else None,
                expected_arm=arm,
            )
            submission = entry.get("submission")
            scored["control_alarm"] = (not scored["planted"] and isinstance(submission, dict)
                                       and submission.get("verdict") == "FAULTS")
            scores_m1[arm] = scored["m1_fault"]
            tokens = {}
            for row in rows:
                vendor = row["vendor"]
                tokens[vendor] = tokens.get(vendor, 0) + row["usage"]["total_tokens"]
            task_arm_detail[arm] = {
                "meter_valid": True, **scored, **counters, "tokens_by_vendor": tokens,
                "charged_ms": entry.get("charged_ms") if entry else None,
                "pool": entry.get("pool") if entry else None,
            }

            matched_set = set(scored["matched_fault_ids"])
            for f in ora_doc["faults"]:
                counts = class_hits[arm].setdefault(f["class_id"], {"hits": 0, "planted": 0})
                counts["planted"] += 1
                counts["hits"] += int(f["fault_id"] in matched_set)
                fam = fault_family_by_id[f["fault_id"]]
                bucket = strata_hits[arm].setdefault(fam, [0, 0])
                bucket[1] += 1
                if f["fault_id"] in matched_set:
                    bucket[0] += 1

        paired_records.append({"task_id": tid, "regime": pub_doc["regime"], "scores": scores_m1})
        per_task_details[tid] = task_arm_detail

    # Reject missing or extra task IDs across public tasks, manifest, private oracles, and runs!
    if oracle_files != seen_public_ids:
        raise ValueError(f"Oracle task ID set mismatch: symmetric_diff={sorted(oracle_files ^ seen_public_ids)}")
    if pub_manifest is not None and set(pub_manifest.get("task_public_sha256", {}).keys()) != seen_public_ids:
        raise ValueError("Public manifest task ID set does not match public task files")
    extra_runs = set(runs_by_task.keys()) - seen_public_ids
    missing_runs = seen_public_ids - set(runs_by_task.keys())
    if extra_runs or missing_runs:
        raise ValueError(f"Runs task ID mismatch: missing={sorted(missing_runs)}, extra={sorted(extra_runs)}")

    # Enforce exact 25% clean controls per regime (12 clean W + 12 clean L for 48W+48L)!
    if clean_counts_by_regime["W"] * 4 != expected_n_w or clean_counts_by_regime["L"] * 4 != expected_n_l:
        raise ValueError(
            f"Clean control ratio violation: got clean={clean_counts_by_regime} for expected W={expected_n_w}, L={expected_n_l}"
        )

    analysis = analyze_paired_study(
        paired_records,
        expected_n_w=expected_n_w,
        expected_n_l=expected_n_l,
    )
    arm_summaries = _summarize_co_reported_arms(per_task_details, regimes_by_task)
    author_strata_recall = {
        arm: {
            fam: {"hits": hp[0], "planted": hp[1], "recall": (hp[0] / hp[1]) if hp[1] else None}
            for fam, hp in sorted(fams.items())
        }
        for arm, fams in strata_hits.items()
    }
    for classes in class_hits.values():
        for counts in classes.values():
            counts["recall"] = counts["hits"] / counts["planted"]
    if strict_committed and "solo" in frozen_models:
        vendor, model = frozen_models["solo"]
        if vendor in frozen_models and frozen_models[vendor][1] != model:
            raise ValueError("Solo and mixed model disagree for the selected vendor")
    is_synthetic_run = (not strict_committed) or (expected_n_w != 48) or (expected_n_l != 48)
    return {
        **analysis, "primary_metric": "m1_fault",
        "strict_committed": bool(strict_committed),
        "synthetic_only": bool(is_synthetic_run),
        "evaluation_mode": "synthetic_fixture_non_study" if is_synthetic_run else "confirmatory_48x2",
        "tasks_scored": len(paired_records),
        "block_orders": block_orders,
        "arm_summaries": arm_summaries,
        "class_stratification": class_hits,
        "observed_models": frozen_models,
        "author_family_stratification": author_strata_recall,
        "per_task_details": per_task_details,
    }


def practice_eligible(mean: Fraction) -> bool:
    return 1 <= 10 * mean <= 9


def score_practice(tasks_dir, key_dir, runs_path, meters_path, screen_path, budget_ms, commitments):
    """Grade only solo practice. Each vendor/replicate directory holds A1 evidence."""
    root = Path(tasks_dir)
    key = Path(key_dir)
    digest_policy = _verify_time_policy(commitments, budget_ms, practice=True)
    verify_dataset(root, key, commitments)
    screens = json.loads(Path(screen_path).read_bytes())
    if set(screens) != set(VENDORS):
        raise ValueError("Invalid screen vendors")
    manifest = json.loads((root / "public_manifest.json").read_bytes())
    tasks = {}
    counts = {"W": [0, 0], "L": [0, 0]}
    for path in sorted((root / "tasks").glob("*.json")):
        data = path.read_bytes()
        task = json.loads(data)
        tid = path.stem
        oracle = json.loads((key / "oracles" / path.name).read_bytes())
        digest = hashlib.sha256(data).hexdigest()
        if (task["task_id"] != tid or oracle["task_id"] != tid
                or digest != oracle["public_sha256"]
                or digest != manifest["task_public_sha256"][tid]):
            raise ValueError("Practice task identity")
        counts[task["regime"]][0] += 1
        counts[task["regime"]][1] += int(not oracle["faults"])
        tasks[tid] = (task, oracle)
    if set(tasks) != set(manifest["task_public_sha256"]) or list(counts.values()) != [[12, 3], [12, 3]]:
        raise ValueError("Practice requires 12W + 12L with 3 clean each")
    sessions = set()
    reports = {}
    ranks = {}
    for vendor in VENDORS:
        screen = evaluate_leak_screen(**screens[vendor])
        scores = [[], []]
        invalid_faulted = 0
        legacy = []
        recall = []
        alarms = []
        exact = elapsed = 0
        models = set()
        strata = {}
        for repeat in (1, 2):
            name = f"{vendor}-{repeat}"
            runs, meters, duplicates = _load_runs_and_independent_meters(
                Path(runs_path) / (name + ".json"), Path(meters_path) / (name + ".jsonl"))
            if set(runs) != set(tasks) or set(meters) != {(t, "A1") for t in tasks}:
                raise ValueError("Incomplete practice evidence")
            for tid, (task, oracle) in tasks.items():
                if set(runs[tid]) != {"A1"}:
                    raise ValueError("Solo practice only")
                entry = runs[tid]["A1"]
                rows = meters[tid, "A1"]
                ok, reason = validate_arm_meter_evidence(
                    entry, expected_task_id=tid, expected_arm="A1", duplicate_session_ids=duplicates,
                    external_meter_rows=rows, budget_ms=budget_ms)
                if not ok or "charged_ms" not in entry:
                    raise ValueError(f"Stop practice {name}/{tid}: {reason}")
                for row in rows:
                    if row["vendor"] != vendor or row["session_id"] in sessions:
                        raise ValueError("Practice vendor or session mismatch")
                    sessions.add(row["session_id"])
                    models.add(row["model"])
                scored = score_single_submission(task, oracle, entry.get("submission"), expected_arm="A1")
                scores[repeat-1].append(_to_exact_fraction(scored["m1_fault"]))
                legacy.append(scored["m1_f1"])
                if scored["planted"]:
                    invalid_faulted += scored["f_invalid"]
                    recall.append(scored["m2_recall"])
                else:
                    submission = entry.get("submission")
                    alarms.append(isinstance(submission, dict) and submission.get("verdict") == "FAULTS")
                exact += scored["m3_exact"]
                elapsed += entry["charged_ms"]
                for fault in oracle["faults"]:
                    bucket = strata.setdefault(fault["author_family"], {"hits": 0, "planted": 0})
                    bucket["planted"] += 1
                    bucket["hits"] += int(fault["fault_id"] in scored["matched_fault_ids"])
        if len(models) != 1:
            raise ValueError("Practice model drift")
        spread = evaluate_paired_repeat_sd(*scores)
        mean = sum(scores[0] + scores[1]) / 48
        ranks[vendor] = (mean, exact, -elapsed)
        reports[vendor] = dict(model=models.pop(), mean_m1_fault=float(mean), mean_m3=exact/48,
                               faulted_f_invalid=invalid_faulted,
                               mean_m1=sum(legacy)/48, mean_m2=sum(recall)/len(recall),
                               clean_false_positive_rate=sum(alarms)/len(alarms),
                               mean_ms=elapsed/48, strata=strata, screen=screen, spread=spread)
    stop = any(not r["screen"]["pass"] or r["spread"]["stop_triggered"] for r in reports.values())
    best = max(VENDORS, key=ranks.get)
    eligible = practice_eligible(ranks[best][0])
    stop = stop or not eligible
    return dict(vendors=reports, stop=stop, room_eligible=eligible, best_solo=None if stop else best,
                practice_budget_ms=budget_ms, time_policy_sha256=digest_policy, synthetic_only=True,
                screen_sha256=hashlib.sha256(Path(screen_path).read_bytes()).hexdigest(),
                commitments=commitments)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Study-W1 Stage-0 offline operator-only exact scorer.")
    parser.add_argument("--tasks-dir", required=True)
    parser.add_argument("--key-dir", required=True)
    parser.add_argument("--runs", required=True, help="Runner results JSON file or block journal directory")
    parser.add_argument("--meters", default=None, help="Independent wd.study.meter_row.v1 JSON/JSONL file or dir")
    parser.add_argument("--budget-ms", type=int, default=600000)
    parser.add_argument("--expected-n-w", type=int, default=48)
    parser.add_argument("--expected-n-l", type=int, default=48)
    parser.add_argument("--synthetic-fixture", action="store_true", help="Allow synthetic non-48 fixture size")
    parser.add_argument("--out", default=None)
    parser.add_argument("--addendum", help="Frozen Stage 3 commitments JSON")
    parser.add_argument("--practice-commitments", help="Practice seed, template and time commitments")
    parser.add_argument("--practice-screen", help="Stage 2 vendor leak counts JSON, A1 only")
    args = parser.parse_args(argv)
    if args.addendum and (args.synthetic_fixture or args.practice_screen):
        parser.error("Stage 3 addendum requires committed study mode")
    if args.practice_commitments and not args.practice_screen:
        parser.error("Practice commitments require a practice screen")
    if args.practice_screen:
        if not args.meters or not args.practice_commitments or args.synthetic_fixture:
            parser.error("Practice requires commitments, independent meters and no fixture overrides")
        result = score_practice(args.tasks_dir, args.key_dir, args.runs, args.meters,
                                args.practice_screen, args.budget_ms,
                                _freeze_json(Path(args.practice_commitments).read_bytes()))
        output = json.dumps(result, indent=2) + "\n"
        if args.out:
            Path(args.out).write_text(output, encoding="utf-8")
        sys.stdout.write(output)
        return int(result["stop"])

    report = score_study_directory(
        tasks_dir=args.tasks_dir,
        key_dir=args.key_dir,
        runs_path=args.runs,
        meters_path=args.meters,
        budget_ms=args.budget_ms,
        expected_n_w=args.expected_n_w,
        expected_n_l=args.expected_n_l,
        strict_committed=not args.synthetic_fixture,
        addendum=_freeze_json(Path(args.addendum).read_bytes()) if args.addendum else None,
    )
    rendered = json.dumps(report, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
