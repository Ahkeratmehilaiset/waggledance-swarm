#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Backwards-compatible per-file pytest duration capture and shard-artifact extractor (WP-2.1).

Operates on two inputs without altering test selection, outcomes, or parity checks:
1. Actual CI shard artifacts produced by ``.github/workflows/ci.yml`` and
   ``.github/workflows/tests.yml`` (``meta.json``, ``<scope>-collected.json``/``.txt``,
   and ``<scope>-reports.jsonl``). Works with both WP-2.1 duration-bearing reports
   and legacy reports that omit ``duration`` (recording explicit missing-duration
   provenance instead of silently substituting ``0.0``).
2. Optional standalone pytest plugin (``-p ci_shard_durations --wd-durations-out=...``)
   using only public pytest hooks and ``TestReport`` attributes.

Provenance invariants:
- Native pytest 9 ``SubtestReport`` entries (``subtest: true`` or ``SubtestReport``)
  are excluded from per-file duration sums because the enclosing parent
  ``TestReport(when="call")`` already includes subtest elapsed time.
- Measurements are strictly separated by Python ``major.minor`` version and are
  never pooled or averaged across Python versions.
- Missing or invalid phase durations remain explicit (``duration_status`` is
  ``"measured"``, ``"partial_missing_duration"``, ``"missing_duration"``, or
  ``"unexecuted"``; ``duration_s`` is ``None`` whenever any phase duration for
  that file is missing or invalid).
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Any, Mapping, Sequence

try:
    import pytest as _pytest
except ImportError:  # Allow stdlib-only `python -I -B` CLI execution.
    _pytest = None

SCHEMA_SHARD_DURATIONS = "wd.wp21-shard-file-durations.v1"
SCHEMA_MERGED_DURATIONS = "wd.wp21-file-durations-by-python.v1"
_PHASES = ("setup", "call", "teardown")
_PY_MINOR_RE = re.compile(r"^(\d+\.\d+)(?:\.\d+.*)?$")


def _now_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _norm_file_from_nodeid(nodeid: str) -> str:
    return nodeid.split("::", 1)[0].replace("\\", "/")


def _is_valid_nonneg_float(val: Any) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
        and float(val) >= 0.0
    )


def _normalize_python_minor(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing or invalid python_version: {value!r}")
    match = _PY_MINOR_RE.match(value.strip())
    if not match:
        raise ValueError(f"python_version must start with major.minor, got {value!r}")
    return match.group(1)


def _is_subtest_report(report: Any) -> bool:
    """Detect native pytest 9 SubtestReport so subtest durations are never double-counted."""
    subtest_cls = getattr(_pytest, "SubtestReport", None)
    if subtest_cls is not None and isinstance(report, subtest_cls):
        return True
    return type(report).__name__ == "SubtestReport"


def _load_collected_files(folder: Path, scope: str) -> tuple[set[str], int]:
    json_path = folder / f"{scope}-collected.json"
    if json_path.is_file():
        data = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise ValueError(f"{json_path} must be a JSON list of nodeid strings")
        return {_norm_file_from_nodeid(nid) for nid in data if nid}, len(data)
    txt_path = folder / f"{scope}-collected.txt"
    if txt_path.is_file():
        lines = [line.strip() for line in txt_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return {_norm_file_from_nodeid(nid) for nid in lines}, len(lines)
    raise ValueError(f"missing {scope}-collected.json (or .txt) in {folder}")


def _finalize_file_records(
    *,
    collected_files: set[str],
    file_acc: Mapping[str, dict[str, Any]],
    nodeids_by_file: Mapping[str, set[str]],
    subtest_excluded_by_file: Mapping[str, int],
    subtest_outcomes_by_file: Mapping[str, dict[str, int]],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], float]:
    all_files = sorted(collected_files | set(file_acc))
    measured_files: list[str] = []
    partial_missing_files: list[str] = []
    missing_only_files: list[str] = []
    unexecuted_files: list[str] = []
    uncollected_measured = sorted(set(file_acc) - collected_files) if collected_files else []

    files_out: dict[str, dict[str, Any]] = {}
    total_measured_s = 0.0

    for fpath in all_files:
        rec = file_acc.get(fpath)
        if rec is None:
            unexecuted_files.append(fpath)
            files_out[fpath] = {
                "duration_status": "unexecuted",
                "duration_s": None,
                "setup_s": None,
                "call_s": None,
                "teardown_s": None,
                "valid_duration_rows": 0,
                "missing_duration_rows": 0,
                "invalid_duration_rows": 0,
                "phase_rows": 0,
                "distinct_nodeids": 0,
                "subtest_reports_excluded": subtest_excluded_by_file.get(fpath, 0),
                "subtest_outcomes": dict(sorted(subtest_outcomes_by_file.get(fpath, {}).items())),
                "outcomes": {},
            }
            continue

        valid_rows = rec["valid_duration_rows"]
        missing_rows = rec["missing_duration_rows"]
        invalid_rows = rec["invalid_duration_rows"]
        has_gaps = missing_rows > 0 or invalid_rows > 0

        if valid_rows > 0 and not has_gaps:
            status = "measured"
            duration_val: float | None = round(rec["duration_s"], 6)
            setup_val: float | None = round(rec["setup_s"], 6)
            call_val: float | None = round(rec["call_s"], 6)
            teardown_val: float | None = round(rec["teardown_s"], 6)
            measured_files.append(fpath)
            total_measured_s += rec["duration_s"]
        elif valid_rows > 0 and has_gaps:
            status = "partial_missing_duration"
            duration_val = None
            setup_val = None
            call_val = None
            teardown_val = None
            partial_missing_files.append(fpath)
        else:
            status = "missing_duration"
            duration_val = None
            setup_val = None
            call_val = None
            teardown_val = None
            missing_only_files.append(fpath)

        entry_out: dict[str, Any] = {
            "duration_status": status,
            "duration_s": duration_val,
            "setup_s": setup_val,
            "call_s": call_val,
            "teardown_s": teardown_val,
            "valid_duration_rows": valid_rows,
            "missing_duration_rows": missing_rows,
            "invalid_duration_rows": invalid_rows,
            "phase_rows": rec["phase_rows"],
            "distinct_nodeids": len(nodeids_by_file.get(fpath, ())),
            "subtest_reports_excluded": subtest_excluded_by_file.get(fpath, 0),
            "subtest_outcomes": dict(sorted(subtest_outcomes_by_file.get(fpath, {}).items())),
            "outcomes": dict(sorted(rec["outcomes"].items())),
        }
        if status == "partial_missing_duration":
            entry_out["partial_duration_s"] = round(rec["duration_s"], 6)
        files_out[fpath] = entry_out

    missing_duration_files = sorted(set(partial_missing_files) | set(missing_only_files) | set(unexecuted_files))
    collected_count = len(collected_files)
    executed_count = len(collected_files & set(file_acc)) if collected_count else len(file_acc)
    measured_count = (
        len(collected_files & set(measured_files)) if collected_count else len(measured_files)
    )
    coverage_ratio = round(measured_count / collected_count, 6) if collected_count else None

    coverage = {
        "collected_files_count": collected_count,
        "executed_files_count": executed_count,
        "measured_files_count": measured_count,
        "partial_missing_duration_files_count": len(partial_missing_files),
        "missing_duration_files_count": len(missing_duration_files),
        "unexecuted_files_count": len(unexecuted_files),
        "coverage_ratio": coverage_ratio,
        "missing_duration_files": missing_duration_files,
        "partial_missing_duration_files": sorted(partial_missing_files),
        "unexecuted_files": sorted(unexecuted_files),
        "uncollected_measured_files": uncollected_measured,
    }
    return files_out, coverage, total_measured_s


def extract_shard_file_durations(
    shard_dir: Path,
    *,
    scope: str = "tests",
    python_version_override: str | None = None,
    shard_label: str | None = None,
) -> dict[str, Any]:
    """Extract per-file durations and explicit missing-duration provenance from a CI shard directory."""
    if scope not in ("tests", "mind"):
        raise ValueError(f"unsupported scope {scope!r}; expected 'tests' or 'mind'")
    folder = Path(shard_dir)
    meta_file = folder / "meta.json"
    if not meta_file.is_file():
        raise ValueError(f"missing meta.json in {folder}")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError(f"meta.json in {folder} must be a JSON object")

    raw_py = python_version_override if python_version_override is not None else meta.get("python_version")
    py_minor = _normalize_python_minor(raw_py)

    report_file = folder / f"{scope}-reports.jsonl"
    if not report_file.is_file():
        raise ValueError(f"missing {report_file}")

    collected_files, collected_nodeids_count = _load_collected_files(folder, scope)

    file_acc: dict[str, dict[str, Any]] = {}
    nodeids_by_file: dict[str, set[str]] = {}
    subtest_excluded_by_file: dict[str, int] = {}
    subtest_outcomes_by_file: dict[str, dict[str, int]] = {}
    subtest_reports_excluded = 0
    valid_duration_reports = 0
    missing_duration_reports = 0
    missing_duration_absent_key_reports = 0
    missing_duration_null_reports = 0
    invalid_duration_reports = 0

    for line_no, raw_line in enumerate(report_file.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            entry = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{report_file}:{line_no}: invalid JSON: {exc}") from exc
        if not isinstance(entry, dict):
            raise ValueError(f"{report_file}:{line_no}: report line must be a JSON object")

        nodeid = entry.get("nodeid")
        when = entry.get("when")
        outcome = entry.get("outcome")
        if not (isinstance(nodeid, str) and nodeid and isinstance(when, str) and isinstance(outcome, str)):
            raise ValueError(f"{report_file}:{line_no}: malformed report entry (nodeid/when/outcome required)")
        if when not in _PHASES:
            continue

        fpath = _norm_file_from_nodeid(nodeid)
        if entry.get("subtest") is True:
            # Parent TestReport(when="call") already accounts for subtest elapsed time.
            subtest_reports_excluded += 1
            subtest_excluded_by_file[fpath] = subtest_excluded_by_file.get(fpath, 0) + 1
            oc_map = subtest_outcomes_by_file.setdefault(fpath, {})
            oc_map[outcome] = oc_map.get(outcome, 0) + 1
            continue

        rec = file_acc.setdefault(
            fpath,
            {
                "duration_s": 0.0,
                "setup_s": 0.0,
                "call_s": 0.0,
                "teardown_s": 0.0,
                "valid_duration_rows": 0,
                "missing_duration_rows": 0,
                "invalid_duration_rows": 0,
                "phase_rows": 0,
                "outcomes": {},
            },
        )
        rec["phase_rows"] += 1
        if when == "call" or outcome != "passed":
            rec["outcomes"][outcome] = rec["outcomes"].get(outcome, 0) + 1
        nodeids_by_file.setdefault(fpath, set()).add(nodeid)

        if "duration" not in entry:
            missing_duration_reports += 1
            missing_duration_absent_key_reports += 1
            rec["missing_duration_rows"] += 1
        elif entry["duration"] is None:
            missing_duration_reports += 1
            missing_duration_null_reports += 1
            rec["missing_duration_rows"] += 1
        elif _is_valid_nonneg_float(entry["duration"]):
            dur = float(entry["duration"])
            valid_duration_reports += 1
            rec["valid_duration_rows"] += 1
            rec["duration_s"] += dur
            rec[f"{when}_s"] += dur
        else:
            invalid_duration_reports += 1
            rec["invalid_duration_rows"] += 1

    files_out, coverage, total_measured_s = _finalize_file_records(
        collected_files=collected_files,
        file_acc=file_acc,
        nodeids_by_file=nodeids_by_file,
        subtest_excluded_by_file=subtest_excluded_by_file,
        subtest_outcomes_by_file=subtest_outcomes_by_file,
    )

    shard_idx = meta.get("shard_index")
    shard_cnt = meta.get("shard_count")
    wf = meta.get("workflow")
    computed_label = shard_label or (
        f"{wf or 'shard'}-py{py_minor}-{shard_idx}" if shard_idx is not None else folder.name
    )

    weights_complete = bool(
        coverage["collected_files_count"] > 0
        and coverage["measured_files_count"] == coverage["collected_files_count"]
        and missing_duration_reports == 0
        and invalid_duration_reports == 0
    )

    return {
        "schema": SCHEMA_SHARD_DURATIONS,
        "generated_at_utc": _now_utc(),
        "source_kind": "shard_artifact",
        "scope": scope,
        "workflow": wf,
        "python_minor": py_minor,
        "python_version": str(raw_py),
        "pytest_version": meta.get("pytest_version"),
        "report_duration_captured": meta.get("report_duration_captured"),
        "shard_label": computed_label,
        "shard_index": shard_idx,
        "shard_count": shard_cnt,
        "pytest_exit": meta.get(f"pytest_exit_{scope}"),
        "elapsed_seconds": meta.get(f"elapsed_seconds_{scope}"),
        "collected_nodeids_count": collected_nodeids_count,
        "sum_measured_duration_s": round(total_measured_s, 6),
        "valid_duration_reports": valid_duration_reports,
        "missing_duration_reports": missing_duration_reports,
        "missing_duration_provenance": {
            "absent_key_reports": missing_duration_absent_key_reports,
            "null_value_reports": missing_duration_null_reports,
            "invalid_value_reports": invalid_duration_reports,
        },
        "invalid_duration_reports": invalid_duration_reports,
        "subtest_reports_excluded": subtest_reports_excluded,
        "weights_complete": weights_complete,
        "coverage": coverage,
        "files": files_out,
    }


def merge_python_version_durations(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Merge per-shard duration records into strictly separate per-Python-version tables.

    Never pools or averages durations across Python versions. Preserves explicit
    missing-duration provenance and fails closed on duplicate files or malformed inputs.
    """
    if not records:
        raise ValueError("at least one shard duration record is required")

    by_py: dict[str, dict[str, Any]] = {}
    for idx, rec in enumerate(records):
        if rec.get("schema") != SCHEMA_SHARD_DURATIONS:
            raise ValueError(f"record[{idx}] has unsupported schema: {rec.get('schema')!r}")
        py_minor = _normalize_python_minor(rec.get("python_minor"))
        files = rec.get("files")
        if not isinstance(files, Mapping):
            raise ValueError(f"record[{idx}] missing files mapping")

        bucket = by_py.setdefault(
            py_minor,
            {
                "python_minor": py_minor,
                "pytest_versions": set(),
                "workflows": set(),
                "source_shards": [],
                "shard_counts": set(),
                "collected_files_count": 0,
                "executed_files_count": 0,
                "measured_files_count": 0,
                "partial_missing_duration_files": [],
                "missing_duration_files": [],
                "unexecuted_files": [],
                "valid_duration_reports": 0,
                "missing_duration_reports": 0,
                "invalid_duration_reports": 0,
                "absent_key_reports": 0,
                "null_value_reports": 0,
                "subtest_reports_excluded": 0,
                "files": {},
            },
        )

        pt_ver = rec.get("pytest_version")
        if isinstance(pt_ver, str) and pt_ver.strip():
            bucket["pytest_versions"].add(pt_ver.strip())
        wf = rec.get("workflow")
        if isinstance(wf, str) and wf.strip():
            bucket["workflows"].add(wf.strip())
        sc = rec.get("shard_count")
        if isinstance(sc, int) and not isinstance(sc, bool):
            bucket["shard_counts"].add(sc)
        bucket["source_shards"].append(str(rec.get("shard_label") or f"record-{idx}"))

        cov = rec.get("coverage") or {}
        if isinstance(cov.get("collected_files_count"), int):
            bucket["collected_files_count"] += cov["collected_files_count"]
        if isinstance(cov.get("executed_files_count"), int):
            bucket["executed_files_count"] += cov["executed_files_count"]
        if isinstance(cov.get("partial_missing_duration_files"), list):
            bucket["partial_missing_duration_files"].extend(str(x) for x in cov["partial_missing_duration_files"])
        if isinstance(cov.get("missing_duration_files"), list):
            bucket["missing_duration_files"].extend(str(x) for x in cov["missing_duration_files"])
        if isinstance(cov.get("unexecuted_files"), list):
            bucket["unexecuted_files"].extend(str(x) for x in cov["unexecuted_files"])

        bucket["valid_duration_reports"] += int(rec.get("valid_duration_reports") or 0)
        bucket["missing_duration_reports"] += int(rec.get("missing_duration_reports") or 0)
        bucket["invalid_duration_reports"] += int(rec.get("invalid_duration_reports") or 0)
        bucket["subtest_reports_excluded"] += int(rec.get("subtest_reports_excluded") or 0)
        prov = rec.get("missing_duration_provenance") or {}
        bucket["absent_key_reports"] += int(prov.get("absent_key_reports") or 0)
        bucket["null_value_reports"] += int(prov.get("null_value_reports") or 0)

        for raw_path, stats in files.items():
            fpath = str(raw_path).replace("\\", "/")
            if fpath in bucket["files"]:
                raise ValueError(f"duplicate file {fpath!r} in python {py_minor}")
            if not isinstance(stats, Mapping):
                raise ValueError(f"invalid stats mapping for {fpath!r} in python {py_minor}")
            status = stats.get("duration_status")
            dur = stats.get("duration_s")
            if status == "measured":
                if not _is_valid_nonneg_float(dur):
                    raise ValueError(f"invalid duration_s for measured file {fpath!r} in python {py_minor}: {dur!r}")
                bucket["measured_files_count"] += 1
            elif status in ("partial_missing_duration", "missing_duration", "unexecuted"):
                if dur is not None:
                    raise ValueError(
                        f"non-measured file {fpath!r} ({status}) must have duration_s=None, got {dur!r}"
                    )
                if fpath not in bucket["missing_duration_files"]:
                    bucket["missing_duration_files"].append(fpath)
            else:
                raise ValueError(f"unknown duration_status {status!r} for {fpath!r} in python {py_minor}")
            bucket["files"][fpath] = dict(stats)

    final_by_py: dict[str, Any] = {}
    for py_minor in sorted(by_py):
        b = by_py[py_minor]
        if len(b["shard_counts"]) > 1:
            raise ValueError(f"conflicting shard_count values for python {py_minor}: {sorted(b['shard_counts'])}")
        missing_sorted = sorted(set(b["missing_duration_files"]))
        partial_sorted = sorted(set(b["partial_missing_duration_files"]))
        unexec_sorted = sorted(set(b["unexecuted_files"]))
        denom = b["collected_files_count"]
        cov_ratio = round(b["measured_files_count"] / denom, 6) if denom else None
        total_measured_s = round(
            sum(float(v["duration_s"]) for v in b["files"].values() if v.get("duration_status") == "measured"),
            6,
        )
        weights_complete = bool(
            denom > 0
            and b["measured_files_count"] == denom
            and len(missing_sorted) == 0
            and b["missing_duration_reports"] == 0
            and b["invalid_duration_reports"] == 0
        )
        final_by_py[py_minor] = {
            "python_minor": py_minor,
            "pytest_versions": sorted(b["pytest_versions"]),
            "workflows": sorted(b["workflows"]),
            "source_shards": b["source_shards"],
            "collected_files_count": denom,
            "executed_files_count": b["executed_files_count"],
            "measured_files_count": b["measured_files_count"],
            "partial_missing_duration_files_count": len(partial_sorted),
            "missing_duration_files_count": len(missing_sorted),
            "unexecuted_files_count": len(unexec_sorted),
            "coverage_ratio": cov_ratio,
            "weights_complete": weights_complete,
            "missing_duration_files": missing_sorted,
            "partial_missing_duration_files": partial_sorted,
            "unexecuted_files": unexec_sorted,
            "valid_duration_reports": b["valid_duration_reports"],
            "missing_duration_reports": b["missing_duration_reports"],
            "missing_duration_provenance": {
                "absent_key_reports": b["absent_key_reports"],
                "null_value_reports": b["null_value_reports"],
                "invalid_value_reports": b["invalid_duration_reports"],
            },
            "invalid_duration_reports": b["invalid_duration_reports"],
            "subtest_reports_excluded": b["subtest_reports_excluded"],
            "total_measured_duration_s": total_measured_s,
            "files": dict(sorted(b["files"].items())),
        }

    return {
        "schema": SCHEMA_MERGED_DURATIONS,
        "generated_at_utc": _now_utc(),
        "python_versions": sorted(final_by_py),
        "by_python_version": final_by_py,
    }


class FileDurationCollector:
    """Optional standalone pytest plugin emitting the same schema via public TestReport hooks."""

    def __init__(self, out_path: Path, shard_label: str | None = None) -> None:
        self.out_path = out_path
        self.shard_label = shard_label
        self._start_monotonic = time.monotonic()
        self._collected_files: set[str] = set()
        self._collected_nodeids_count = 0
        self._file_acc: dict[str, dict[str, Any]] = {}
        self._nodeids_by_file: dict[str, set[str]] = {}
        self._subtest_excluded_by_file: dict[str, int] = {}
        self._subtest_outcomes_by_file: dict[str, dict[str, int]] = {}
        self._subtest_reports_excluded = 0
        self._valid_duration_reports = 0
        self._missing_duration_reports = 0
        self._missing_absent = 0
        self._missing_null = 0
        self._invalid_duration_reports = 0

    def pytest_collection_modifyitems(self, session: Any, config: Any, items: list[Any]) -> None:
        self._collected_nodeids_count = len(items)
        self._collected_files = {_norm_file_from_nodeid(str(item.nodeid)) for item in items}

    def pytest_runtest_logreport(self, report: Any) -> None:
        when = getattr(report, "when", None)
        if when not in _PHASES:
            return
        nodeid = str(getattr(report, "nodeid", "") or "")
        if not nodeid:
            return
        outcome = str(getattr(report, "outcome", "unknown") or "unknown")
        fpath = _norm_file_from_nodeid(nodeid)

        if _is_subtest_report(report):
            self._subtest_reports_excluded += 1
            self._subtest_excluded_by_file[fpath] = self._subtest_excluded_by_file.get(fpath, 0) + 1
            oc_map = self._subtest_outcomes_by_file.setdefault(fpath, {})
            oc_map[outcome] = oc_map.get(outcome, 0) + 1
            return

        rec = self._file_acc.setdefault(
            fpath,
            {
                "duration_s": 0.0,
                "setup_s": 0.0,
                "call_s": 0.0,
                "teardown_s": 0.0,
                "valid_duration_rows": 0,
                "missing_duration_rows": 0,
                "invalid_duration_rows": 0,
                "phase_rows": 0,
                "outcomes": {},
            },
        )
        rec["phase_rows"] += 1
        if when == "call" or outcome != "passed":
            rec["outcomes"][outcome] = rec["outcomes"].get(outcome, 0) + 1
        self._nodeids_by_file.setdefault(fpath, set()).add(nodeid)

        if not hasattr(report, "duration"):
            self._missing_duration_reports += 1
            self._missing_absent += 1
            rec["missing_duration_rows"] += 1
        else:
            raw_dur = getattr(report, "duration")
            if raw_dur is None:
                self._missing_duration_reports += 1
                self._missing_null += 1
                rec["missing_duration_rows"] += 1
            elif _is_valid_nonneg_float(raw_dur):
                dur = float(raw_dur)
                self._valid_duration_reports += 1
                rec["valid_duration_rows"] += 1
                rec["duration_s"] += dur
                rec[f"{when}_s"] += dur
            else:
                self._invalid_duration_reports += 1
                rec["invalid_duration_rows"] += 1

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        wall_s = max(0.0, time.monotonic() - self._start_monotonic)
        files_out, coverage, total_measured_s = _finalize_file_records(
            collected_files=self._collected_files,
            file_acc=self._file_acc,
            nodeids_by_file=self._nodeids_by_file,
            subtest_excluded_by_file=self._subtest_excluded_by_file,
            subtest_outcomes_by_file=self._subtest_outcomes_by_file,
        )
        py_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
        weights_complete = bool(
            coverage["collected_files_count"] > 0
            and coverage["measured_files_count"] == coverage["collected_files_count"]
            and self._missing_duration_reports == 0
            and self._invalid_duration_reports == 0
        )
        payload = {
            "schema": SCHEMA_SHARD_DURATIONS,
            "generated_at_utc": _now_utc(),
            "source_kind": "pytest_plugin",
            "scope": "tests",
            "workflow": None,
            "python_minor": py_minor,
            "python_version": ".".join(str(x) for x in sys.version_info[:3]),
            "pytest_version": getattr(_pytest, "__version__", None),
            "report_duration_captured": True,
            "shard_label": self.shard_label,
            "shard_index": None,
            "shard_count": None,
            "pytest_exit": int(exitstatus),
            "elapsed_seconds": round(wall_s, 6),
            "collected_nodeids_count": self._collected_nodeids_count,
            "sum_measured_duration_s": round(total_measured_s, 6),
            "valid_duration_reports": self._valid_duration_reports,
            "missing_duration_reports": self._missing_duration_reports,
            "missing_duration_provenance": {
                "absent_key_reports": self._missing_absent,
                "null_value_reports": self._missing_null,
                "invalid_value_reports": self._invalid_duration_reports,
            },
            "invalid_duration_reports": self._invalid_duration_reports,
            "subtest_reports_excluded": self._subtest_reports_excluded,
            "weights_complete": weights_complete,
            "coverage": coverage,
            "files": files_out,
        }
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        self.out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def pytest_addoption(parser: Any) -> None:
    group = parser.getgroup("wd-ci-shard-durations")
    group.addoption(
        "--wd-durations-out",
        action="store",
        default=None,
        help="Write per-file pytest TestReport.duration measurements to this JSON path.",
    )
    group.addoption(
        "--wd-durations-shard-label",
        action="store",
        default=None,
        help="Optional shard label recorded in the duration JSON output.",
    )


def pytest_configure(config: Any) -> None:
    out = config.getoption("--wd-durations-out", default=None)
    if out:
        label = config.getoption("--wd-durations-shard-label", default=None)
        config.pluginmanager.register(
            FileDurationCollector(Path(out), shard_label=label),
            name="wd_ci_shard_duration_collector",
        )


def _discover_shard_dirs(artifacts_root: Path, scope: str) -> list[Path]:
    found: list[Path] = []
    for meta_path in sorted(artifacts_root.rglob("meta.json")):
        folder = meta_path.parent
        if (folder / f"{scope}-reports.jsonl").is_file():
            found.append(folder)
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract and merge per-file CI shard durations (WP-2.1).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_extract = sub.add_parser("extract-shards", help="Extract and merge durations directly from shard directories.")
    p_extract.add_argument("--shard-dir", action="append", default=[], help="Explicit shard artifact directory.")
    p_extract.add_argument("--artifacts-root", default=None, help="Root directory containing shard artifact subdirectories.")
    p_extract.add_argument("--scope", choices=("tests", "mind"), default="tests")
    p_extract.add_argument("--json-out", default=None)

    p_merge = sub.add_parser("merge", help="Merge previously extracted shard duration JSON files.")
    p_merge.add_argument("--input", action="append", required=True)
    p_merge.add_argument("--json-out", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "extract-shards":
        dirs = [Path(d) for d in args.shard_dir]
        if args.artifacts_root:
            dirs.extend(_discover_shard_dirs(Path(args.artifacts_root), args.scope))
        unique_dirs = sorted({d.resolve() for d in dirs})
        if not unique_dirs:
            raise SystemExit("no shard artifact directories found")
        shard_records = [extract_shard_file_durations(d, scope=args.scope) for d in unique_dirs]
        result = merge_python_version_durations(shard_records)
    else:
        records = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.input]
        result = merge_python_version_durations(records)

    out_text = json.dumps(result, indent=2) + "\n"
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(out_text, encoding="utf-8")
    else:
        sys.stdout.write(out_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
