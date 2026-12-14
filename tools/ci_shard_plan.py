#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Deterministic offline WP-2.1 LPT CI shard planner.

Plans balanced pytest file shards for a single exact Python minor version from:
  1. The current enumerated list of test file paths (POSIX relative paths).
  2. A complete per-Python-minor weight input (either `wd.wp21-file-durations-by-python.v1`
     produced by `tools/ci_shard_durations.py extract-shards`, or a compact
     `wd.ci-shard-weights.v1` weight table) paired with explicit provenance.
  3. Separately measured Mind test duration kept fixed on shard 0.

Design guarantees (fail-closed):
  - Never silently falls back across Python minor versions; rejects missing,
    mismatched, or incomplete per-Python-minor weight data.
  - Requires explicit provenance (`measurement_scope`, `source_commit`, run IDs,
    and `checked_out_sha` for PR test-merge measurements) so PR-based validation
    and landed-main baselines are never conflated.
  - Preserves every file in `current_files` exactly once across `0..shard_count-1`
    and rejects duplicate, empty, absolute, or parent-traversing paths.
  - Handles repository churn deterministically:
      * Removed paths (present in weights, absent from `current_files`) are
        ignored for placement and explicitly reported in `churn.ignored_removed_paths`.
      * Explicit renames (`new_path -> old_path`) inherit the measured weight of
        `old_path`, validate non-overlap/non-reuse, and are reported in BOTH
        `churn.renamed_paths` and `estimated_weights`.
      * Added/unmeasured files (including unmapped renames) NEVER silently receive
        0.0; they receive a strictly positive deterministic fallback weight
        (`measured_median` or `measured_mean`, floored at `MIN_UNKNOWN_WEIGHT_S`)
        and every single estimated file is explicitly reported in `estimated_weights`.
        Callers may also select `unknown_policy="fail"` to forbid any unmeasured file.
  - Exact integer-microsecond LPT placement (`round(seconds * 1_000_000)`):
      * Shard 0 starts with `mind_fixed_load_us`.
      * Files sorted by `(-weight_us, file_path)` (heaviest first, path tie-break).
      * Shard chosen by `min(load_us, file_count, shard_index)`.
      * Files inside each shard emitted in canonical lexicographic order.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

PLAN_SCHEMA = "wd.ci-shard-plan.v1"
COMPARE_SCHEMA = "wd.ci-shard-plan-compare.v1"
DURATIONS_SCHEMA = "wd.wp21-file-durations-by-python.v1"
WEIGHTS_SCHEMA = "wd.ci-shard-weights.v1"

ALLOWED_MEASUREMENT_SCOPES = frozenset({"main_commit", "pr_test_merge"})
ALLOWED_UNKNOWN_POLICIES = frozenset({"measured_median", "measured_mean", "fail"})
DEFAULT_UNKNOWN_POLICY = "measured_median"
MIN_UNKNOWN_WEIGHT_S = 0.05
MIN_UNKNOWN_WEIGHT_US = 50_000

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
PY_MINOR_RE = re.compile(r"^[0-9]+\.[0-9]+$")


class ShardPlanError(ValueError):
    """Raised when planner inputs, provenance, or completeness invariants fail."""


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _to_us(seconds: Any, *, field: str, allow_zero: bool = True) -> int:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ShardPlanError(f"{field}: expected numeric seconds, got {seconds!r}")
    val = float(seconds)
    if not math.isfinite(val):
        raise ShardPlanError(f"{field}: duration must be finite, got {seconds!r}")
    if allow_zero:
        if val < 0.0:
            raise ShardPlanError(f"{field}: duration must be >= 0, got {seconds!r}")
    else:
        if val <= 0.0:
            raise ShardPlanError(f"{field}: duration must be > 0, got {seconds!r}")
    return int(round(val * 1_000_000))


def _us_to_s(us: int) -> float:
    return round(us / 1_000_000, 6)


def normalize_rel_path(path: Any, *, field: str = "file") -> str:
    """Validate and normalize a repository-relative POSIX path; reject unsafe/invalid paths."""
    if not isinstance(path, str):
        raise ShardPlanError(f"{field}: path must be a string, got {path!r}")
    raw = path.strip()
    if not raw:
        raise ShardPlanError(f"{field}: path must be non-empty")
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ShardPlanError(f"{field}: path contains control characters: {path!r}")
    if "\\" in raw:
        raise ShardPlanError(f"{field}: expected POSIX '/' relative path, got {path!r}")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ShardPlanError(f"{field}: absolute path rejected: {path!r}")
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ShardPlanError(f"{field}: non-canonical or parent-traversing path rejected: {path!r}")
    return raw


def _validate_python_minor(python_version: Any) -> str:
    if not isinstance(python_version, str) or not PY_MINOR_RE.match(python_version):
        raise ShardPlanError(
            f"python_version must be a '<major>.<minor>' string (e.g. '3.11'), got {python_version!r}"
        )
    return python_version


_RUN_ID_KEY_ALIASES: dict[str, str] = {
    "ci_run_id": "ci",
    "tests_run_id": "tests",
}


def _normalize_run_id_key(key: Any, *, field: str) -> str:
    if not isinstance(key, str) or not key.strip():
        raise ShardPlanError(f"{field} key must be a non-empty string, got {key!r}")
    norm = key.strip()
    return _RUN_ID_KEY_ALIASES.get(norm, norm)


def validate_provenance(provenance: Any) -> dict[str, Any]:
    """Validate and normalize explicit measurement provenance; fail closed on missing/ambiguous origin."""
    if not isinstance(provenance, Mapping):
        raise ShardPlanError("provenance is required and must be a JSON object")

    scope = provenance.get("measurement_scope")
    if scope not in ALLOWED_MEASUREMENT_SCOPES:
        raise ShardPlanError(
            f"provenance.measurement_scope must be one of {sorted(ALLOWED_MEASUREMENT_SCOPES)}, got {scope!r}"
        )

    source_commit = provenance.get("source_commit")
    if not isinstance(source_commit, str) or not SHA40_RE.match(source_commit):
        raise ShardPlanError(
            f"provenance.source_commit must be a 40-char lowercase SHA, got {source_commit!r}"
        )

    checked_out_sha = provenance.get("checked_out_sha")
    if scope == "pr_test_merge":
        if not isinstance(checked_out_sha, str) or not SHA40_RE.match(checked_out_sha):
            raise ShardPlanError(
                f"provenance.checked_out_sha is required (40-char lowercase SHA) for pr_test_merge, got {checked_out_sha!r}"
            )
    elif checked_out_sha is not None:
        if not isinstance(checked_out_sha, str) or not SHA40_RE.match(checked_out_sha):
            raise ShardPlanError(
                f"provenance.checked_out_sha must be a 40-char lowercase SHA when provided, got {checked_out_sha!r}"
            )
        if checked_out_sha != source_commit:
            raise ShardPlanError(
                f"provenance main_commit requires checked_out_sha == source_commit ({checked_out_sha} != {source_commit})"
            )

    run_ids: dict[str, int] = {}
    raw_runs = provenance.get("run_ids")
    if raw_runs is not None:
        if not isinstance(raw_runs, Mapping):
            raise ShardPlanError("provenance.run_ids must be a JSON object when provided")
        for k, v in sorted(raw_runs.items()):
            norm_k = _normalize_run_id_key(k, field="provenance.run_ids")
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ShardPlanError(f"provenance.run_ids[{k!r}] must be a positive int, got {v!r}")
            if norm_k in run_ids and run_ids[norm_k] != v:
                raise ShardPlanError(
                    f"conflicting normalized provenance.run_ids[{norm_k!r}]: {run_ids[norm_k]} vs {v}"
                )
            run_ids[norm_k] = v

    for top_key, norm_k in sorted(_RUN_ID_KEY_ALIASES.items()):
        if top_key in provenance and provenance[top_key] is not None:
            v = provenance[top_key]
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ShardPlanError(f"provenance.{top_key} must be a positive int, got {v!r}")
            if norm_k in run_ids and run_ids[norm_k] != v:
                raise ShardPlanError(
                    f"conflicting provenance.{top_key}={v} vs provenance.run_ids[{norm_k!r}]={run_ids[norm_k]}"
                )
            run_ids[norm_k] = v

    if not run_ids:
        raise ShardPlanError("provenance must include at least one positive workflow run ID (run_ids or ci_run_id/tests_run_id)")

    out: dict[str, Any] = {
        "measurement_scope": scope,
        "is_pr_only_validation": (scope == "pr_test_merge"),
        "source_commit": source_commit,
        "checked_out_sha": checked_out_sha if checked_out_sha is not None else source_commit,
        "run_ids": dict(sorted(run_ids.items())),
    }
    for optional_str in ("repo", "label", "pr_head_sha", "base_sha", "source_artifact_sha256"):
        if optional_str in provenance and provenance[optional_str] is not None:
            val = provenance[optional_str]
            if not isinstance(val, str) or not val.strip():
                raise ShardPlanError(f"provenance.{optional_str} must be a non-empty string when provided")
            out[optional_str] = val.strip()
    if "pr_number" in provenance and provenance["pr_number"] is not None:
        prn = provenance["pr_number"]
        if isinstance(prn, bool) or not isinstance(prn, int) or prn < 1:
            raise ShardPlanError(f"provenance.pr_number must be a positive int, got {prn!r}")
        out["pr_number"] = prn
    return out


def reconcile_provenances(
    sources: Sequence[tuple[str, Mapping[str, Any] | None]],
) -> dict[str, Any]:
    """Validate and reconcile all provided provenance sources; fail closed on any overlap conflict."""
    validated: list[tuple[str, dict[str, Any]]] = []
    for label, raw in sources:
        if raw is None:
            continue
        try:
            validated.append((label, validate_provenance(raw)))
        except ShardPlanError as exc:
            raise ShardPlanError(f"{label} provenance invalid: {exc}") from exc

    if not validated:
        raise ShardPlanError(
            "explicit provenance is required (pass provenance or embed provenance in weights input)"
        )

    merged_label, merged = validated[0][0], dict(validated[0][1])
    merged["run_ids"] = dict(merged["run_ids"])
    field_origins: dict[str, str] = {k: merged_label for k in merged.keys() if k != "run_ids"}
    run_id_origins: dict[str, str] = {k: merged_label for k in merged["run_ids"].keys()}

    conflicts: list[str] = []
    for label, other in validated[1:]:
        for key, other_val in sorted(other.items()):
            if key == "run_ids":
                for rk, rv in sorted(other_val.items()):
                    if rk in merged["run_ids"]:
                        if merged["run_ids"][rk] != rv:
                            conflicts.append(
                                f"run_ids.{rk}: {run_id_origins[rk]}={merged['run_ids'][rk]!r} vs {label}={rv!r}"
                            )
                    else:
                        merged["run_ids"][rk] = rv
                        run_id_origins[rk] = label
            else:
                if key in merged:
                    if merged[key] != other_val:
                        conflicts.append(
                            f"{key}: {field_origins[key]}={merged[key]!r} vs {label}={other_val!r}"
                        )
                else:
                    merged[key] = other_val
                    field_origins[key] = label

    if conflicts:
        raise ShardPlanError(
            "conflicting provenance fields across inputs: " + "; ".join(conflicts)
        )

    merged["run_ids"] = dict(sorted(merged["run_ids"].items()))
    return validate_provenance(merged)


def _extract_minor_tests_weights(
    weights_data: Mapping[str, Any],
    *,
    python_version: str,
) -> tuple[dict[str, int], dict[str, Any] | None, int | None]:
    """Extract and strictly validate per-Python-minor file weights in integer microseconds.

    Returns:
      (file_weights_us, embedded_provenance_or_None, embedded_mind_fixed_us_or_None)
    """
    if not isinstance(weights_data, Mapping):
        raise ShardPlanError("weights input must be a JSON object")

    schema = weights_data.get("schema")
    if schema not in (DURATIONS_SCHEMA, WEIGHTS_SCHEMA):
        raise ShardPlanError(
            f"unsupported weights schema {schema!r}; expected {DURATIONS_SCHEMA!r} or {WEIGHTS_SCHEMA!r}"
        )

    by_py = weights_data.get("by_python_version")
    if not isinstance(by_py, Mapping) or not by_py:
        raise ShardPlanError("weights input missing non-empty 'by_python_version' object")

    if python_version not in by_py:
        available = sorted(str(k) for k in by_py.keys())
        raise ShardPlanError(
            f"requested python_version {python_version!r} not present in weights input (available: {available})"
        )

    block = by_py[python_version]
    if not isinstance(block, Mapping):
        raise ShardPlanError(f"weights by_python_version[{python_version!r}] must be an object")

    declared_minor = block.get("python_minor")
    if declared_minor is not None and declared_minor != python_version:
        raise ShardPlanError(
            f"python_minor mismatch inside weights block: key={python_version!r} vs python_minor={declared_minor!r}"
        )

    scope = block.get("scope")
    if scope is not None and scope != "tests":
        raise ShardPlanError(f"weights block scope must be 'tests', got {scope!r}")

    if block.get("weights_complete") is not True:
        raise ShardPlanError(
            f"weights for Python {python_version} are incomplete "
            f"(weights_complete={block.get('weights_complete')!r}, "
            f"coverage_status={block.get('coverage_status')!r}, "
            f"incomplete_reasons={block.get('incomplete_reasons')!r})"
        )
    if block.get("coverage_status") != "usable_weights":
        raise ShardPlanError(
            f"weights for Python {python_version} have coverage_status={block.get('coverage_status')!r} != 'usable_weights'"
        )
    reasons = block.get("incomplete_reasons")
    if reasons is not None and (not isinstance(reasons, list) or len(reasons) > 0):
        raise ShardPlanError(
            f"weights for Python {python_version} carry non-empty incomplete_reasons: {reasons!r}"
        )

    for zero_count_field in (
        "incomplete_execution_files_count",
        "partial_missing_duration_files_count",
        "missing_duration_files_count",
        "unexecuted_files_count",
        "missing_duration_reports",
        "invalid_duration_reports",
        "truncated_or_malformed_report_lines",
    ):
        val = block.get(zero_count_field)
        if val is not None and (isinstance(val, bool) or val != 0):
            raise ShardPlanError(
                f"weights for Python {python_version} have non-zero {zero_count_field}={val!r}"
            )

    raw_files = block.get("files")
    if not isinstance(raw_files, Mapping) or not raw_files:
        raise ShardPlanError(f"weights for Python {python_version} missing non-empty 'files' map")

    file_weights_us: dict[str, int] = {}
    for raw_path, entry in raw_files.items():
        norm_path = normalize_rel_path(raw_path, field=f"weights[{python_version}].files")
        if norm_path in file_weights_us:
            raise ShardPlanError(f"duplicate normalized path in weights input: {norm_path!r}")
        if isinstance(entry, Mapping):
            status = entry.get("duration_status")
            if status is not None and status != "measured":
                raise ShardPlanError(
                    f"weights[{python_version}].files[{norm_path!r}] has duration_status={status!r} != 'measured'"
                )
            for zf in ("missing_duration_rows", "invalid_duration_rows", "incomplete_phase_executions", "missing_executions"):
                zv = entry.get(zf)
                if zv is not None and (isinstance(zv, bool) or zv != 0):
                    raise ShardPlanError(
                        f"weights[{python_version}].files[{norm_path!r}] has non-zero {zf}={zv!r}"
                    )
            w_us = _to_us(entry.get("duration_s"), field=f"weights[{python_version}].files[{norm_path!r}].duration_s")
        else:
            w_us = _to_us(entry, field=f"weights[{python_version}].files[{norm_path!r}]")
        file_weights_us[norm_path] = w_us

    embedded_prov = weights_data.get("provenance")
    if embedded_prov is not None and not isinstance(embedded_prov, Mapping):
        raise ShardPlanError("weights_data.provenance must be an object when present")

    embedded_mind_us: int | None = None
    if "mind_fixed_load_s" in block and block["mind_fixed_load_s"] is not None:
        embedded_mind_us = _to_us(
            block["mind_fixed_load_s"],
            field=f"weights[{python_version}].mind_fixed_load_s",
        )

    return file_weights_us, (dict(embedded_prov) if embedded_prov is not None else None), embedded_mind_us


def _extract_mind_fixed_load_us(
    mind_weights_data: Mapping[str, Any],
    *,
    python_version: str,
) -> tuple[int, dict[str, Any] | None]:
    if not isinstance(mind_weights_data, Mapping):
        raise ShardPlanError("mind_weights_data must be a JSON object")
    schema = mind_weights_data.get("schema")
    if schema not in (DURATIONS_SCHEMA, WEIGHTS_SCHEMA):
        raise ShardPlanError(f"unsupported mind weights schema {schema!r}")
    by_py = mind_weights_data.get("by_python_version")
    if not isinstance(by_py, Mapping) or python_version not in by_py:
        raise ShardPlanError(f"mind weights missing Python version {python_version!r}")
    block = by_py[python_version]
    if not isinstance(block, Mapping):
        raise ShardPlanError(f"mind weights by_python_version[{python_version!r}] must be an object")
    if block.get("scope") is not None and block.get("scope") != "mind":
        raise ShardPlanError(f"mind weights block scope must be 'mind', got {block.get('scope')!r}")
    if block.get("weights_complete") is not True or block.get("coverage_status") != "usable_weights":
        raise ShardPlanError(
            f"mind weights for Python {python_version} are incomplete "
            f"(weights_complete={block.get('weights_complete')!r}, coverage_status={block.get('coverage_status')!r})"
        )
    embedded_mind_prov = mind_weights_data.get("provenance")
    if embedded_mind_prov is not None and not isinstance(embedded_mind_prov, Mapping):
        raise ShardPlanError("mind_weights_data.provenance must be an object when present")
    prov_out = dict(embedded_mind_prov) if embedded_mind_prov is not None else None
    if "total_measured_duration_s" in block:
        return _to_us(block["total_measured_duration_s"], field=f"mind[{python_version}].total_measured_duration_s"), prov_out
    if "mind_fixed_load_s" in block:
        return _to_us(block["mind_fixed_load_s"], field=f"mind[{python_version}].mind_fixed_load_s"), prov_out
    raise ShardPlanError(f"mind weights for Python {python_version} missing total_measured_duration_s")


def _compute_unknown_fallback_us(
    measured_weights_us: Mapping[str, int],
    *,
    policy: str,
) -> tuple[int, str]:
    """Compute a deterministic strictly positive (> 0) fallback weight in microseconds."""
    if policy not in ALLOWED_UNKNOWN_POLICIES:
        raise ShardPlanError(f"unknown_policy must be one of {sorted(ALLOWED_UNKNOWN_POLICIES)}, got {policy!r}")
    if policy == "fail":
        return 0, "fail"

    positive = sorted(w for w in measured_weights_us.values() if w > 0)
    if not positive:
        # Never silently fall back to 0.0 even on degenerate all-zero synthetic fixtures.
        return MIN_UNKNOWN_WEIGHT_US, f"{policy}_positive_floor"

    if policy == "measured_median":
        n = len(positive)
        if n % 2 == 1:
            med = positive[n // 2]
        else:
            # Exact integer round-half-to-even over microsecond pair
            med = (positive[n // 2 - 1] + positive[n // 2]) // 2
        chosen = max(med, MIN_UNKNOWN_WEIGHT_US)
        basis = "measured_median_positive_floor" if chosen > med else "measured_median"
        return chosen, basis

    if policy == "measured_mean":
        mean_us = int(round(sum(positive) / len(positive)))
        chosen = max(mean_us, MIN_UNKNOWN_WEIGHT_US)
        basis = "measured_mean_positive_floor" if chosen > mean_us else "measured_mean"
        return chosen, basis

    raise AssertionError(f"unhandled policy {policy!r}")


def validate_shard_assignment(
    *,
    current_files: Sequence[str],
    shards: Sequence[Sequence[str]],
    shard_count: int,
) -> tuple[bool, list[str]]:
    """Fail-closed invariant check: every current file appears exactly once, zero missing/extra/dups."""
    problems: list[str] = []
    if len(shards) != shard_count:
        problems.append(f"expected {shard_count} shards, got {len(shards)}")

    expected_set = set(current_files)
    if len(expected_set) != len(current_files):
        problems.append(f"current_files contains {len(current_files) - len(expected_set)} duplicate(s)")

    seen_shards: dict[str, list[int]] = {}
    within_dups: list[dict[str, Any]] = []
    for sidx, sfiles in enumerate(shards):
        local: set[str] = set()
        for f in sfiles:
            if f in local:
                within_dups.append({"shard": sidx, "file": f})
            local.add(f)
            seen_shards.setdefault(f, []).append(sidx)

    cross_dups = {f: idxs for f, idxs in seen_shards.items() if len(idxs) > 1}
    assigned_set = set(seen_shards.keys())
    missing = sorted(expected_set - assigned_set)
    extra = sorted(assigned_set - expected_set)

    if within_dups:
        problems.append(f"within_shard_duplicates ({len(within_dups)}): {within_dups[:5]}")
    if cross_dups:
        sample = [{"file": f, "shards": idxs} for f, idxs in sorted(cross_dups.items())[:5]]
        problems.append(f"duplicate_files_across_shards ({len(cross_dups)}): {sample}")
    if missing:
        problems.append(f"missing_files ({len(missing)}): {missing[:5]}")
    if extra:
        problems.append(f"extra_unexpected_files ({len(extra)}): {extra[:5]}")

    return (not problems), problems


def plan_shards(
    *,
    current_files: Sequence[str],
    weights_data: Mapping[str, Any],
    python_version: str,
    shard_count: int = 4,
    mind_weights_data: Mapping[str, Any] | None = None,
    mind_fixed_load_s: float | None = None,
    provenance: Mapping[str, Any] | None = None,
    rename_map: Mapping[str, str] | None = None,
    unknown_policy: str = DEFAULT_UNKNOWN_POLICY,
) -> dict[str, Any]:
    """Build a deterministic LPT shard plan for `current_files` on `python_version`."""
    py = _validate_python_minor(python_version)
    if isinstance(shard_count, bool) or not isinstance(shard_count, int) or shard_count < 1:
        raise ShardPlanError(f"shard_count must be an integer >= 1, got {shard_count!r}")
    if unknown_policy not in ALLOWED_UNKNOWN_POLICIES:
        raise ShardPlanError(
            f"unknown_policy must be one of {sorted(ALLOWED_UNKNOWN_POLICIES)}, got {unknown_policy!r}"
        )

    # 1. Validate and deduplicate-check current_files (fail closed on any duplicate or invalid path)
    if not isinstance(current_files, Sequence) or isinstance(current_files, (str, bytes)):
        raise ShardPlanError("current_files must be a non-empty sequence of relative file paths")
    if len(current_files) == 0:
        raise ShardPlanError("current_files must be non-empty")

    norm_current: list[str] = []
    seen_current: set[str] = set()
    dup_current: list[str] = []
    for idx, raw_p in enumerate(current_files):
        p = normalize_rel_path(raw_p, field=f"current_files[{idx}]")
        if p in seen_current:
            dup_current.append(p)
        else:
            seen_current.add(p)
            norm_current.append(p)
    if dup_current:
        raise ShardPlanError(f"duplicate paths in current_files ({len(dup_current)}): {sorted(set(dup_current))[:5]}")
    norm_current.sort()

    # 2. Extract and strictly validate per-Python-minor weights + Mind fixed load + reconciled provenance
    measured_us, embedded_prov, embedded_mind_us = _extract_minor_tests_weights(
        weights_data,
        python_version=py,
    )

    mind_sources = sum(x is not None for x in (mind_weights_data, mind_fixed_load_s))
    if mind_sources > 1:
        raise ShardPlanError("specify at most one of mind_weights_data or mind_fixed_load_s")
    embedded_mind_prov: dict[str, Any] | None = None
    if mind_weights_data is not None:
        mind_fixed_us, embedded_mind_prov = _extract_mind_fixed_load_us(mind_weights_data, python_version=py)
        mind_source = "mind_weights_json"
    elif mind_fixed_load_s is not None:
        mind_fixed_us = _to_us(mind_fixed_load_s, field="mind_fixed_load_s")
        mind_source = "explicit_mind_fixed_load_s"
    elif embedded_mind_us is not None:
        mind_fixed_us = embedded_mind_us
        mind_source = "embedded_weights_mind_fixed_load_s"
    else:
        raise ShardPlanError(
            f"Mind fixed load on shard 0 is required for Python {py} "
            "(supply mind_weights_data, mind_fixed_load_s, or embedded mind_fixed_load_s)"
        )

    validated_prov = reconcile_provenances(
        [
            ("weights_embedded", embedded_prov),
            ("mind_embedded", embedded_mind_prov),
            ("external", provenance),
        ]
    )

    # 3. Validate explicit rename_map (new_path -> old_path) if supplied
    norm_renames: dict[str, str] = {}
    if rename_map is not None:
        if not isinstance(rename_map, Mapping):
            raise ShardPlanError("rename_map must be a mapping of {new_path: old_path}")
        used_old_paths: set[str] = set()
        for raw_new, raw_old in sorted(rename_map.items()):
            new_p = normalize_rel_path(raw_new, field="rename_map.new_path")
            old_p = normalize_rel_path(raw_old, field="rename_map.old_path")
            if new_p == old_p:
                raise ShardPlanError(f"rename_map entry maps path to itself: {new_p!r}")
            if new_p not in seen_current:
                raise ShardPlanError(f"rename_map target new_path {new_p!r} is not in current_files")
            if new_p in measured_us:
                raise ShardPlanError(
                    f"rename_map target new_path {new_p!r} already has a direct measured weight"
                )
            if old_p not in measured_us:
                raise ShardPlanError(
                    f"rename_map source old_path {old_p!r} is not present in measured weights for Python {py}"
                )
            if old_p in seen_current:
                raise ShardPlanError(
                    f"rename_map source old_path {old_p!r} still exists in current_files (not a rename)"
                )
            if old_p in used_old_paths:
                raise ShardPlanError(f"rename_map maps multiple targets to the same old_path {old_p!r}")
            used_old_paths.add(old_p)
            norm_renames[new_p] = old_p

    # 4. Classify churn and resolve exact integer-microsecond weight for every current file
    fallback_us, fallback_basis = _compute_unknown_fallback_us(measured_us, policy=unknown_policy)
    if unknown_policy != "fail" and fallback_us <= 0:
        raise ShardPlanError("internal invariant violation: fallback weight must be strictly positive")

    resolved_weights_us: dict[str, int] = {}
    estimated_weights: list[dict[str, Any]] = []
    added_paths: list[str] = []
    renamed_records: list[dict[str, Any]] = []
    direct_measured_count = 0

    for f in norm_current:
        if f in measured_us:
            resolved_weights_us[f] = measured_us[f]
            direct_measured_count += 1
        elif f in norm_renames:
            old_p = norm_renames[f]
            inherited_us = measured_us[old_p]
            resolved_weights_us[f] = inherited_us
            rec = {
                "file": f,
                "estimated_weight_s": _us_to_s(inherited_us),
                "estimation_basis": "renamed_from_measured",
                "renamed_from": old_p,
            }
            estimated_weights.append(rec)
            renamed_records.append(
                {
                    "old_path": old_p,
                    "new_path": f,
                    "inherited_weight_s": _us_to_s(inherited_us),
                }
            )
        else:
            if unknown_policy == "fail":
                raise ShardPlanError(
                    f"unmeasured added/unknown file rejected under unknown_policy='fail': {f!r}"
                )
            resolved_weights_us[f] = fallback_us
            added_paths.append(f)
            estimated_weights.append(
                {
                    "file": f,
                    "estimated_weight_s": _us_to_s(fallback_us),
                    "estimation_basis": fallback_basis,
                }
            )

    renamed_old_set = set(norm_renames.values())
    ignored_removed_paths = sorted(
        p for p in measured_us.keys() if p not in seen_current and p not in renamed_old_set
    )
    ignored_removed_duration_us = sum(measured_us[p] for p in ignored_removed_paths)

    # 5. Deterministic LPT placement (Mind fixed on shard 0)
    loads_us = [0] * shard_count
    loads_us[0] = mind_fixed_us

    ordered_items = sorted(
        ((resolved_weights_us[f], f) for f in norm_current),
        key=lambda pair: (-pair[0], pair[1]),
    )
    shards: list[list[str]] = [[] for _ in range(shard_count)]
    for w_us, f in ordered_items:
        best_idx = min(range(shard_count), key=lambda i: (loads_us[i], len(shards[i]), i))
        shards[best_idx].append(f)
        loads_us[best_idx] += w_us

    shards = [sorted(s) for s in shards]

    ok, problems = validate_shard_assignment(
        current_files=norm_current,
        shards=shards,
        shard_count=shard_count,
    )
    if not ok:
        raise ShardPlanError(f"post-placement completeness invariant failed: {problems}")

    # 6. Build structured plan report
    shard_summaries: list[dict[str, Any]] = []
    shard_totals_us: list[int] = []
    for sidx, sfiles in enumerate(shards):
        tests_us = sum(resolved_weights_us[f] for f in sfiles)
        fixed_us = mind_fixed_us if sidx == 0 else 0
        total_us = tests_us + fixed_us
        shard_totals_us.append(total_us)
        shard_summaries.append(
            {
                "shard_index": sidx,
                "file_count": len(sfiles),
                "tests_work_s": _us_to_s(tests_us),
                "mind_fixed_load_s": _us_to_s(fixed_us),
                "total_work_s": _us_to_s(total_us),
                "files": sfiles,
            }
        )

    total_all_us = sum(shard_totals_us)
    ideal_mean_s = round((total_all_us / shard_count) / 1_000_000, 6)
    max_us = max(shard_totals_us)
    min_us = min(shard_totals_us)

    return {
        "schema": PLAN_SCHEMA,
        "generated_at_utc": _utc_now(),
        "python_version": py,
        "shard_count": shard_count,
        "provenance": validated_prov,
        "algorithm": {
            "name": "deterministic_lpt_with_fixed_shard0_mind_load",
            "precision": "exact_integer_microseconds",
            "file_sort_key": "(-weight_us, file_path_asc)",
            "shard_tie_breaker": "min(load_us, file_count, shard_index)",
            "in_shard_order": "file_path_asc",
            "unknown_policy": unknown_policy,
            "unknown_fallback_weight_s": _us_to_s(fallback_us) if unknown_policy != "fail" else None,
            "unknown_fallback_basis": fallback_basis,
            "mind_fixed_load_shard0_s": _us_to_s(mind_fixed_us),
            "mind_fixed_load_source": mind_source,
        },
        "summary": {
            "current_files_count": len(norm_current),
            "direct_measured_files_count": direct_measured_count,
            "estimated_files_count": len(estimated_weights),
            "renamed_files_count": len(renamed_records),
            "added_unknown_files_count": len(added_paths),
            "ignored_removed_files_count": len(ignored_removed_paths),
            "ignored_removed_duration_s": _us_to_s(ignored_removed_duration_us),
            "total_work_all_shards_s": _us_to_s(total_all_us),
            "ideal_balanced_mean_s": ideal_mean_s,
            "max_shard_work_s": _us_to_s(max_us),
            "max_shard_index": shard_totals_us.index(max_us),
            "min_shard_work_s": _us_to_s(min_us),
            "min_shard_index": shard_totals_us.index(min_us),
            "imbalance_spread_s": _us_to_s(max_us - min_us),
            "imbalance_ratio_vs_ideal": round(_us_to_s(max_us) / ideal_mean_s, 6) if ideal_mean_s > 0 else 1.0,
            "assignment_sha256": _canonical_sha256(shards),
        },
        "churn": {
            "added_unknown_paths": added_paths,
            "renamed_paths": renamed_records,
            "ignored_removed_paths": ignored_removed_paths,
        },
        "estimated_weights": estimated_weights,
        "shards": shard_summaries,
    }


def compare_with_modulo(
    *,
    plan: Mapping[str, Any],
    weights_data: Mapping[str, Any],
    mind_weights_data: Mapping[str, Any] | None = None,
    mind_fixed_load_s: float | None = None,
    rename_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate the exact sorted modulo-N baseline on the same resolved weights as `plan`."""
    py = _validate_python_minor(plan.get("python_version"))
    shard_count = int(plan["shard_count"])
    all_files = sorted(f for s in plan["shards"] for f in s["files"])

    # Rebuild exact resolved weights using the same planner logic so comparison is apples-to-apples
    measured_us, _, embedded_mind_us = _extract_minor_tests_weights(weights_data, python_version=py)
    if mind_weights_data is not None:
        mind_fixed_us, _ = _extract_mind_fixed_load_us(mind_weights_data, python_version=py)
    elif mind_fixed_load_s is not None:
        mind_fixed_us = _to_us(mind_fixed_load_s, field="mind_fixed_load_s")
    elif embedded_mind_us is not None:
        mind_fixed_us = embedded_mind_us
    else:
        mind_fixed_us = _to_us(plan["algorithm"]["mind_fixed_load_shard0_s"], field="mind_fixed_load_shard0_s")

    est_map = {
        rec["file"]: _to_us(rec["estimated_weight_s"], field=f"estimated_weights[{rec['file']}]")
        for rec in (plan.get("estimated_weights") or [])
    }
    resolved_us: dict[str, int] = {}
    for f in all_files:
        if f in measured_us:
            resolved_us[f] = measured_us[f]
        elif f in est_map:
            resolved_us[f] = est_map[f]
        elif rename_map and f in rename_map and rename_map[f] in measured_us:
            resolved_us[f] = measured_us[rename_map[f]]
        else:
            raise ShardPlanError(f"cannot resolve weight for {f!r} during baseline comparison")

    mod_shards = [
        [f for idx, f in enumerate(all_files) if idx % shard_count == sidx]
        for sidx in range(shard_count)
    ]
    mod_totals_us: list[int] = []
    mod_summaries: list[dict[str, Any]] = []
    for sidx, sfiles in enumerate(mod_shards):
        tests_us = sum(resolved_us[f] for f in sfiles)
        fixed_us = mind_fixed_us if sidx == 0 else 0
        total_us = tests_us + fixed_us
        mod_totals_us.append(total_us)
        mod_summaries.append(
            {
                "shard_index": sidx,
                "file_count": len(sfiles),
                "tests_work_s": _us_to_s(tests_us),
                "mind_fixed_load_s": _us_to_s(fixed_us),
                "total_work_s": _us_to_s(total_us),
            }
        )

    mod_max_s = _us_to_s(max(mod_totals_us))
    mod_min_s = _us_to_s(min(mod_totals_us))
    lpt_max_s = float(plan["summary"]["max_shard_work_s"])
    reduction_s = round(mod_max_s - lpt_max_s, 6)
    reduction_pct = round((reduction_s / mod_max_s) * 100.0, 2) if mod_max_s > 0 else 0.0

    return {
        "schema": COMPARE_SCHEMA,
        "python_version": py,
        "shard_count": shard_count,
        "provenance": plan["provenance"],
        "modulo_baseline": {
            "assignment_sha256": _canonical_sha256(mod_shards),
            "max_shard_work_s": mod_max_s,
            "min_shard_work_s": mod_min_s,
            "imbalance_spread_s": round(mod_max_s - mod_min_s, 6),
            "shards": mod_summaries,
        },
        "lpt_candidate": {
            "assignment_sha256": plan["summary"]["assignment_sha256"],
            "max_shard_work_s": lpt_max_s,
            "min_shard_work_s": float(plan["summary"]["min_shard_work_s"]),
            "imbalance_spread_s": float(plan["summary"]["imbalance_spread_s"]),
        },
        "delta": {
            "max_shard_work_reduction_s": reduction_s,
            "max_shard_work_reduction_pct": reduction_pct,
        },
    }


def _load_json(path: str | Path) -> Any:
    p = Path(path)
    if not p.is_file():
        raise ShardPlanError(f"file not found: {p}")
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ShardPlanError(f"invalid JSON in {p}: {exc}") from exc


def _load_files_list(path: str | Path) -> list[str]:
    raw = _load_json(path)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("files"), list):
        return raw["files"]
    raise ShardPlanError(f"--files-json {path} must be a JSON array of paths or an object with a 'files' list")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic offline WP-2.1 LPT CI shard planner.")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name, help_text in (
        ("plan", "Generate a deterministic LPT shard plan for one Python minor version."),
        ("compare", "Generate a plan and compare it against sorted modulo-N on the same weights."),
    ):
        p = sub.add_parser(cmd_name, help=help_text)
        p.add_argument("--python-version", required=True, help="Exact Python minor version (e.g. 3.11, 3.12, 3.13).")
        p.add_argument("--shard-count", type=int, default=4, help="Number of shards (default: 4).")
        p.add_argument("--files-json", required=True, help="JSON list of current relative test file paths.")
        p.add_argument("--weights-json", required=True, help="Complete per-Python-minor weights JSON.")
        p.add_argument("--mind-weights-json", default=None, help="Optional separate Mind durations JSON.")
        p.add_argument("--mind-fixed-load-s", type=float, default=None, help="Optional explicit Mind fixed load (s) on shard 0.")
        p.add_argument("--provenance-json", default=None, help="Optional external provenance JSON object.")
        p.add_argument("--renames-json", default=None, help="Optional JSON mapping of {new_path: old_path}.")
        p.add_argument(
            "--unknown-policy",
            default=DEFAULT_UNKNOWN_POLICY,
            choices=sorted(ALLOWED_UNKNOWN_POLICIES),
            help="Deterministic fallback weight policy for added/unmeasured files (never 0.0).",
        )
        p.add_argument("--json-out", default=None, help="Optional output file path for JSON result.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        current_files = _load_files_list(args.files_json)
        weights_data = _load_json(args.weights_json)
        mind_data = _load_json(args.mind_weights_json) if args.mind_weights_json else None
        prov_data = _load_json(args.provenance_json) if args.provenance_json else None
        renames_data = _load_json(args.renames_json) if args.renames_json else None

        plan = plan_shards(
            current_files=current_files,
            weights_data=weights_data,
            python_version=args.python_version,
            shard_count=args.shard_count,
            mind_weights_data=mind_data,
            mind_fixed_load_s=args.mind_fixed_load_s,
            provenance=prov_data,
            rename_map=renames_data,
            unknown_policy=args.unknown_policy,
        )
        output: Any = plan
        if args.command == "compare":
            output = {
                "plan": plan,
                "comparison": compare_with_modulo(
                    plan=plan,
                    weights_data=weights_data,
                    mind_weights_data=mind_data,
                    mind_fixed_load_s=args.mind_fixed_load_s,
                    rename_map=renames_data,
                ),
            }
    except ShardPlanError as exc:
        sys.stderr.write(f"ci_shard_plan error: {exc}\n")
        return 2

    text = json.dumps(output, indent=2) + "\n"
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
