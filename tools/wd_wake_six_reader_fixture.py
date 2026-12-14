# SPDX-License-Identifier: BUSL-1.1
"""Offline six-reader acceptance fixture for PR #2236 (`wd_wake_offline_index`).

Measures offline indexed lookup cost and control/failure parity against the
canonical bridge log reader (`waggledance.core.bridge_log_reader` +
`tools.bridge_next_action`) using six independent reader processes released at
a common barrier.

Scope:
- Purely offline on caller-supplied or temporary fixture files.
- No runtime wiring, installation, fleet process startup, or production bridge
  reads/writes.
- Measures offline index construction, recovery, indexed lookup, and synthetic
  deterministic compute only. With concurrent append, log bytes are appended
  before release and publication runs alongside the readers. The full-read
  counts describe the fixture procedure. Real wake queue, coalescing, native adapter
  delivery, model turn startup, installed runtime control rechecks, and
  canonical durable reply publication are reported as explicit unknowns.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
from queue import Empty
import sys
import tempfile
from time import perf_counter_ns
from typing import Any, Callable, Iterable, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_wake_offline_index as offline_index
from tools.bridge_next_action import _open_requests_for_agent
from waggledance.core.bridge_log_reader import BridgeReadStatus, read_bridge_log

SCHEMA = "wd.wake-six-reader-fixture.v1"
WAKE_TO_WORK_BUDGET_MS = 10_000.0
REPLY_PUBLICATION_BUDGET_MS = 5_000.0
EXPECTED_LANE_COUNT = 6

DATABASE_START_MODES: tuple[str, ...] = (
    "closed_database_cold_start",
    "open_readonly_shm_connection",
    "open_uncommitted_writer_transaction",
)
DEFAULT_DATABASE_START_MODE = "closed_database_cold_start"

DEFAULT_LANES: tuple[str, ...] = (
    "codex-lead-1",
    "codex-tools-1",
    "fable-5",
    "claude-rco-1",
    "claude-rco-2",
    "gemini-build-1",
)

# Explicit unknowns for stages that an offline six-reader fixture cannot prove.
EXPLICIT_UNKNOWNS: tuple[dict[str, str], ...] = (
    {
        "stage": "queue",
        "budget_measure": "wake_to_work",
        "status": "unknown",
        "reason": "Offline fixture releases six local reader processes directly; real wake queue arrival, 3s coalescing, and per-lane in-flight gating are unmeasured.",
    },
    {
        "stage": "turn_start",
        "budget_measure": "wake_to_work",
        "status": "unknown",
        "reason": "Offline fixture does not wake native CLI/session adapters or start real model turns.",
    },
    {
        "stage": "installed_control_recheck",
        "budget_measure": "wake_to_work",
        "status": "unknown",
        "reason": "Installed PowerShell/Python next-action, reply-snapshot, and objection checks before live decisions are not executed in the offline fixture.",
    },
    {
        "stage": "real_model_work",
        "budget_measure": "wake_to_work",
        "status": "unknown",
        "reason": "Deterministic synthetic hash compute replaces real model reasoning and tool execution.",
    },
    {
        "stage": "durable_write",
        "budget_measure": "reply_publication",
        "status": "unknown",
        "reason": "Offline fixture does not invoke Write-BridgeTaskReply.ps1 or measure live canonical WAL append, lock contention, and durable commit.",
    },
    {
        "stage": "production_host_contention",
        "budget_measure": "production_parity",
        "status": "unknown",
        "reason": "Live six-lane host CPU/IO contention, active fleet windows, and real production events.jsonl growth are not exercised offline.",
    },
)


@dataclass(frozen=True)
class FixturePaths:
    index: Path
    log: Path
    generation: Path


def confirm_published_boundary(
    paths: FixturePaths, expected: offline_index.Boundary,
) -> offline_index.Boundary:
    """Observe the writer's exact commit from a separate read-only connection."""
    with offline_index._connect(paths.index, writer=False) as reader:
        reader.execute("BEGIN")
        offline_index._check_schema(reader)
        row = reader.execute(
            "SELECT * FROM boundaries WHERE snapshot_id=?", (expected.snapshot_id,),
        ).fetchone()
        if row is None or offline_index._log_boundary(row) != expected.log:
            raise offline_index.CoverageUnknown("publisher boundary is not visible to readers")
        offline_index._require_same_log(paths.log, paths.generation, expected.log)
    return expected


@dataclass(frozen=True)
class ExpectedLaneReference:
    lane: str
    request_id: str
    revision: int
    delivery_id: str
    request_event: Mapping[str, Any]
    controls: tuple[Mapping[str, Any], ...]
    reply_candidates: tuple[Mapping[str, Any], ...]
    closed: bool
    accepted_pending: tuple[str, ...] | None
    expected_answer: str


@dataclass(frozen=True)
class LaneObservation:
    lane: str
    pid: int
    request_id: str
    revision: int
    responder: str
    delivery_id: str
    cold_read_ms: float | None
    warm_read_ms: float | None
    first_task_op_ms: float | None
    release_to_cold_read_ms: float | None
    release_to_first_task_op_ms: float | None
    cold_read_utc: str | None
    warm_read_utc: str | None
    first_task_op_utc: str | None
    canonical_bytes_read: int
    peak_rss_bytes: int
    closed: bool | None
    controls_count: int
    reply_candidates_count: int
    accepted_pending: tuple[str, ...] | None
    computed_answer: str | None
    expected_answer: str
    answer_match: bool
    reference_match: bool
    reference_mismatches: tuple[str, ...]
    stage_timings_ms: Mapping[str, float | None]
    stage_status: Mapping[str, str]
    outcome_class: str
    error: str | None


@dataclass(frozen=True)
class ScenarioCheck:
    name: str
    passed: bool
    indexed_full_reads: int
    canonical_bytes_read: int
    indexed_bytes_read: int
    recovery_ms: float | None
    details: Mapping[str, Any]
    error: str | None = None


def classify_reader_error(error: str | None) -> str:
    """Deterministically classify a reader worker error string."""
    if error is None:
        return "ok"
    lowered = error.lower()
    if "database is locked" in lowered or "database table is locked" in lowered:
        return "sqlite_busy_locked"
    if (
        "timeouterror" in lowered
        or "timed out" in lowered
        or "barrier release not observed" in lowered
    ):
        return "barrier_timeout"
    if "coverageunknown" in lowered:
        return "coverage_unknown_other"
    return "unexpected_error"


def classify_lane_outcome(
    *,
    error: str | None,
    reference_match: bool,
    release_to_first_task_op_ms: float | None,
    budget_ms: float = WAKE_TO_WORK_BUDGET_MS,
) -> str:
    """Classify one lane's outcome into a single deterministic category."""
    if error is not None:
        return classify_reader_error(error)
    if not reference_match:
        return "reference_mismatch"
    if (
        release_to_first_task_op_ms is not None
        and release_to_first_task_op_ms > budget_ms
    ):
        return "budget_exceeded"
    return "ok"


def summarize_reader_outcomes(
    observations: Sequence[LaneObservation],
    *,
    expected_lanes: Sequence[str],
) -> dict[str, Any]:
    """Count all reader outcomes across the expected roster, including errors and missing rows."""
    obs_by_lane = {obs.lane: obs for obs in observations}
    counts: dict[str, int] = {}
    failed_lanes: list[str] = []
    succeeded = 0
    for lane in expected_lanes:
        obs = obs_by_lane.get(lane)
        outcome = "missing_observation" if obs is None else obs.outcome_class
        counts[outcome] = counts.get(outcome, 0) + 1
        if outcome == "ok":
            succeeded += 1
        else:
            failed_lanes.append(lane)
    total = len(expected_lanes)
    return {
        "total_readers": total,
        "observed_readers": len(observations),
        "succeeded": succeeded,
        "failed": total - succeeded,
        "by_outcome_class": dict(sorted(counts.items())),
        "failed_lanes": failed_lanes,
        "all_six_accounted_for": (
            total == EXPECTED_LANE_COUNT and sum(counts.values()) == EXPECTED_LANE_COUNT
        ),
    }


def compute_deterministic_answer(
    *,
    request_id: str,
    revision: int | str | bool | None,
    responder: str,
    challenge: str,
) -> str:
    """Deterministic, immediately computable answer for acceptance checks."""
    material = json.dumps(
        {
            "challenge": challenge,
            "request_id": request_id,
            "responder": responder,
            "revision": revision,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:16]


def peak_rss_bytes() -> int:
    """Return peak resident set size of the current process in bytes."""
    if sys.platform != "win32":
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(rss if sys.platform == "darwin" else rss * 1024)

    import ctypes
    from ctypes import wintypes

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    get_current_process = ctypes.WinDLL("kernel32").GetCurrentProcess
    get_current_process.restype = wintypes.HANDLE
    get_memory_info = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    get_memory_info.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_ProcessMemoryCounters),
        wintypes.DWORD,
    )
    counters = _ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    if not get_memory_info(get_current_process(), ctypes.byref(counters), counters.cb):
        raise OSError("GetProcessMemoryInfo failed")
    return int(counters.PeakWorkingSetSize)


def encode_jsonl_rows(rows: Iterable[Mapping[str, Any]]) -> bytes:
    """Encode bridge event dictionaries as canonical UTF-8 JSONL bytes."""
    return b"".join(
        json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n"
        for row in rows
    )


def make_fixture_paths(base_dir: Path, generation_id: str = "fixture-six-reader-g1") -> FixturePaths:
    """Reserve new fixture files and refuse any existing fixture path."""
    base_dir.mkdir(parents=True, exist_ok=True)
    paths = FixturePaths(
        index=base_dir / "index.sqlite",
        log=base_dir / "events.jsonl",
        generation=base_dir / "generation.json",
    )
    owned_paths = (
        paths.generation, paths.log, paths.index,
        *(base_dir / f"{paths.index.name}{suffix}" for suffix in offline_index.SQLITE_SIDECAR_SUFFIXES),
    )
    for path in owned_paths:
        if os.path.lexists(path):
            raise FileExistsError(f"fixture path already exists: {path}")

    # The generation file arbitrates concurrent fixture setup. Reserve the
    # index exclusively before SQLite opens it. Callers create the log with xb.
    with ExitStack() as cleanup:
        with paths.generation.open("x", encoding="utf-8") as stream:
            cleanup.callback(paths.generation.unlink, missing_ok=True)
            paths.index.touch(exist_ok=False)
            cleanup.callback(paths.index.unlink, missing_ok=True)
            json.dump({"generation": generation_id}, stream, ensure_ascii=False)
        cleanup.pop_all()
    return paths


def _lane_identity(lane: str) -> dict[str, str]:
    return {
        "agent_uuid": f"{lane}-uuid",
        "session_id": f"{lane}-session",
        "run_id": f"{lane}-run",
    }


def make_bound_request(
    lane: str,
    *,
    suffix: str = "r1",
    revision: int = 1,
    delivery_id: str | None = None,
    ts_utc: str = "2026-12-03T12:00:00Z",
    task_id: str | None = None,
    replaces: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic bound request matching the bridge request contract."""
    request_id = f"six-reader-{lane}-{suffix}"
    challenge = f"challenge-{request_id}-rev-{revision}"
    resolved_delivery = delivery_id or f"deliv-{request_id}"
    payload: dict[str, Any] = {
        "task_revision": revision,
        "nonce": f"nonce-{request_id}",
        "delivery_id": resolved_delivery,
        "challenge": challenge,
    }
    if replaces is not None:
        payload["replaces"] = replaces
    return {
        "agent": "codex-lead-1",
        **_lane_identity("codex-lead-1"),
        "to": lane,
        "type": "message",
        "status": "requested",
        "task_id": task_id or f"fixture/six-reader/{lane}",
        "ts_utc": ts_utc,
        "request_id": request_id,
        "request_digest": hashlib.sha256(
            f"digest|{request_id}|{revision}|{lane}".encode("utf-8")
        ).hexdigest(),
        "expected_responders": {lane: _lane_identity(lane)},
        "payload": payload,
    }


def make_bound_reply(
    request: Mapping[str, Any],
    *,
    nonce: str | None = None,
    ts_utc: str = "2026-12-03T12:01:00Z",
    status: str = "answered",
    answer: str | None = None,
) -> dict[str, Any]:
    """Build a bound reply for a request."""
    lane = str(request["to"])
    req_payload = request["payload"]
    expected = compute_deterministic_answer(
        request_id=str(request["request_id"]),
        revision=req_payload["task_revision"],
        responder=lane,
        challenge=str(req_payload["challenge"]),
    )
    return {
        "agent": lane,
        **_lane_identity(lane),
        "to": str(request["agent"]),
        "type": "message",
        "status": status,
        "task_id": str(request["task_id"]),
        "ts_utc": ts_utc,
        "in_reply_to_request_id": str(request["request_id"]),
        "in_reply_to_request_digest": str(request["request_digest"]),
        "in_reply_to_requester": {
            "agent": str(request["agent"]),
            **_lane_identity(str(request["agent"])),
        },
        "payload": {
            "task_revision": req_payload["task_revision"],
            "nonce": req_payload["nonce"] if nonce is None else nonce,
            "delivery_id": req_payload["delivery_id"],
            "result": {"answer": expected if answer is None else answer},
        },
    }


def read_canonical_reference(
    log: Path,
    generation: Path,
    *,
    max_bytes: int = 64 * 1024**2,
    max_rows: int = 100_000,
) -> tuple[list[dict[str, Any]], int, float]:
    """Read the canonical fixture log and return (rows, bytes_read, elapsed_ms)."""
    start_ns = perf_counter_ns()
    result = read_bridge_log(
        log,
        generation_path=generation,
        max_bytes=max_bytes,
        max_rows=max_rows,
    )
    elapsed_ms = (perf_counter_ns() - start_ns) / 1e6
    if result.status != BridgeReadStatus.OK:
        raise RuntimeError(f"canonical reference read failed: {result.status}/{result.reason}")
    return result.rows, int(result.bytes_read), elapsed_ms


def canonical_is_closed(rows: Sequence[Mapping[str, Any]], request: Mapping[str, Any]) -> bool:
    """Return True when the canonical next-action view treats the request as closed."""
    open_rows = _open_requests_for_agent(agent=str(request["to"]), events=list(rows))
    return not any(row.get("request_id") == request["request_id"] for row in open_rows)


def _reader_process_entry(
    index_path_str: str,
    log_path_str: str,
    generation_path_str: str,
    boundary: offline_index.Boundary,
    request_spec: Mapping[str, Any],
    release_ns_box: Any,
    ready_queue: Any,
    release_event: Any,
    output_queue: Any,
    barrier_timeout_s: float,
) -> None:
    """Spawned worker process: waits on common barrier, runs cold + warm lookup."""
    lane = str(request_spec["lane"])
    request_id = str(request_spec["request_id"])
    revision = request_spec["revision"]
    delivery_id = str(request_spec["delivery_id"])
    ready_queue.put(lane)
    if not release_event.wait(barrier_timeout_s):
        output_queue.put(
            {
                "lane": lane,
                "pid": os.getpid(),
                "request_id": request_id,
                "revision": revision,
                "delivery_id": delivery_id,
                "error": "TimeoutError('common barrier release not observed')",
            }
        )
        return

    index_path = Path(index_path_str)
    log_path = Path(log_path_str)
    generation_path = Path(generation_path_str)
    try:
        cold_start_ns = perf_counter_ns()
        cold = offline_index.lookup(
            index_path,
            log_path,
            generation_path,
            boundary,
            request_id=request_id,
            revision=revision,
            responder=lane,
        )
        cold_end_ns = perf_counter_ns()
        cold_utc = datetime.now(timezone.utc).isoformat()

        op_start_ns = perf_counter_ns()
        req_event = cold.request.event
        challenge = str(req_event.get("payload", {}).get("challenge", ""))
        computed = compute_deterministic_answer(
            request_id=str(req_event["request_id"]),
            revision=req_event["payload"]["task_revision"],
            responder=lane,
            challenge=challenge,
        )
        op_end_ns = perf_counter_ns()
        op_utc = datetime.now(timezone.utc).isoformat()

        warm_start_ns = perf_counter_ns()
        warm = offline_index.lookup(
            index_path,
            log_path,
            generation_path,
            boundary,
            request_id=request_id,
            revision=revision,
            responder=lane,
        )
        warm_end_ns = perf_counter_ns()
        warm_utc = datetime.now(timezone.utc).isoformat()

        warm_matches_cold = cold == warm
        output_queue.put(
            {
                "lane": lane,
                "pid": os.getpid(),
                "request_id": str(req_event["request_id"]),
                "revision": req_event["payload"]["task_revision"],
                "delivery_id": str(req_event["payload"].get("delivery_id", delivery_id)),
                "cold_read_ms": (cold_end_ns - cold_start_ns) / 1e6,
                "warm_read_ms": (warm_end_ns - warm_start_ns) / 1e6,
                "first_task_op_ms": (op_end_ns - op_start_ns) / 1e6,
                "cold_end_ns": cold_end_ns,
                "op_end_ns": op_end_ns,
                "cold_read_utc": cold_utc,
                "warm_read_utc": warm_utc,
                "first_task_op_utc": op_utc,
                "canonical_bytes_read": int(cold.canonical_bytes_read),
                "peak_rss_bytes": peak_rss_bytes(),
                "request_event": dict(req_event),
                "controls": [dict(row.event) for row in cold.controls],
                "reply_candidates": [dict(row.event) for row in cold.reply_candidates],
                "closed": bool(cold.closed),
                "accepted_pending": None
                if cold.accepted_pending is None
                else list(cold.accepted_pending),
                "computed_answer": computed,
                "warm_matches_cold": warm_matches_cold,
                "error": None if warm_matches_cold else "warm lookup differed from cold lookup",
            }
        )
    except Exception as exc:  # pragma: no cover - verified via dedicated failure tests
        output_queue.put(
            {
                "lane": lane,
                "pid": os.getpid(),
                "request_id": request_id,
                "revision": revision,
                "delivery_id": delivery_id,
                "peak_rss_bytes": peak_rss_bytes(),
                "error": repr(exc),
            }
        )


def _compare_observation_against_reference(
    raw: Mapping[str, Any],
    reference: ExpectedLaneReference,
    release_ns: int,
) -> LaneObservation:
    """Validate one worker's output against canonical reference expectations."""
    mismatches: list[str] = []
    error = raw.get("error")
    if error:
        mismatches.append(f"worker_error:{error}")
        return LaneObservation(
            lane=reference.lane,
            pid=int(raw.get("pid", 0)),
            request_id=reference.request_id,
            revision=reference.revision,
            responder=reference.lane,
            delivery_id=reference.delivery_id,
            cold_read_ms=None,
            warm_read_ms=None,
            first_task_op_ms=None,
            release_to_cold_read_ms=None,
            release_to_first_task_op_ms=None,
            cold_read_utc=None,
            warm_read_utc=None,
            first_task_op_utc=None,
            canonical_bytes_read=0,
            peak_rss_bytes=int(raw.get("peak_rss_bytes", 0)),
            closed=None,
            controls_count=0,
            reply_candidates_count=0,
            accepted_pending=None,
            computed_answer=None,
            expected_answer=reference.expected_answer,
            answer_match=False,
            reference_match=False,
            reference_mismatches=tuple(mismatches),
            stage_timings_ms={
                "queue": None,
                "turn_start": None,
                "verified_read": None,
                "first_task_operation": None,
                "result_ready": None,
                "durable_write": None,
            },
            stage_status={
                "queue": "unknown_offline_fixture",
                "turn_start": "unknown_offline_fixture",
                "verified_read": "failed",
                "first_task_operation": "failed",
                "result_ready": "failed",
                "durable_write": "unknown_offline_fixture",
            },
            outcome_class=classify_lane_outcome(
                error=str(error),
                reference_match=False,
                release_to_first_task_op_ms=None,
            ),
            error=str(error),
        )

    if raw.get("request_id") != reference.request_id:
        mismatches.append(
            f"request_id:{raw.get('request_id')}!={reference.request_id}"
        )
    if raw.get("revision") != reference.revision:
        mismatches.append(f"revision:{raw.get('revision')}!={reference.revision}")
    if raw.get("delivery_id") != reference.delivery_id:
        mismatches.append(
            f"delivery_id:{raw.get('delivery_id')}!={reference.delivery_id}"
        )
    if raw.get("request_event") != dict(reference.request_event):
        mismatches.append("request_event_mismatch")
    if raw.get("controls") != [dict(row) for row in reference.controls]:
        mismatches.append("controls_mismatch")
    if raw.get("reply_candidates") != [dict(row) for row in reference.reply_candidates]:
        mismatches.append("reply_candidates_mismatch")
    if bool(raw.get("closed")) != reference.closed:
        mismatches.append(f"closed:{raw.get('closed')}!={reference.closed}")
    actual_pending = (
        None if raw.get("accepted_pending") is None else tuple(raw["accepted_pending"])
    )
    if actual_pending != reference.accepted_pending:
        mismatches.append(f"accepted_pending:{actual_pending}!={reference.accepted_pending}")
    computed_answer = str(raw.get("computed_answer", ""))
    answer_match = computed_answer == reference.expected_answer
    if not answer_match:
        mismatches.append(
            f"answer:{computed_answer}!={reference.expected_answer}"
        )

    cold_read_ms = float(raw["cold_read_ms"])
    warm_read_ms = float(raw["warm_read_ms"])
    first_task_op_ms = float(raw["first_task_op_ms"])
    release_to_cold_read_ms = (int(raw["cold_end_ns"]) - release_ns) / 1e6
    release_to_first_task_op_ms = (int(raw["op_end_ns"]) - release_ns) / 1e6

    return LaneObservation(
        lane=reference.lane,
        pid=int(raw["pid"]),
        request_id=reference.request_id,
        revision=reference.revision,
        responder=reference.lane,
        delivery_id=reference.delivery_id,
        cold_read_ms=round(cold_read_ms, 3),
        warm_read_ms=round(warm_read_ms, 3),
        first_task_op_ms=round(first_task_op_ms, 3),
        release_to_cold_read_ms=round(release_to_cold_read_ms, 3),
        release_to_first_task_op_ms=round(release_to_first_task_op_ms, 3),
        cold_read_utc=str(raw["cold_read_utc"]),
        warm_read_utc=str(raw["warm_read_utc"]),
        first_task_op_utc=str(raw["first_task_op_utc"]),
        canonical_bytes_read=int(raw["canonical_bytes_read"]),
        peak_rss_bytes=int(raw["peak_rss_bytes"]),
        closed=bool(raw["closed"]),
        controls_count=len(raw["controls"]),
        reply_candidates_count=len(raw["reply_candidates"]),
        accepted_pending=actual_pending,
        computed_answer=computed_answer,
        expected_answer=reference.expected_answer,
        answer_match=answer_match,
        reference_match=len(mismatches) == 0,
        reference_mismatches=tuple(mismatches),
        stage_timings_ms={
            "queue": None,
            "turn_start": None,
            "verified_read": round(cold_read_ms, 3),
            "first_task_operation": round(first_task_op_ms, 3),
            "result_ready": round(release_to_first_task_op_ms, 3),
            "durable_write": None,
        },
        stage_status={
            "queue": "unknown_offline_fixture",
            "turn_start": "unknown_offline_fixture",
            "verified_read": "measured_offline_index_only",
            "first_task_operation": "measured_offline_synthetic_compute",
            "result_ready": "measured_offline_synthetic_only",
            "durable_write": "unknown_offline_fixture",
        },
        outcome_class=classify_lane_outcome(
            error=None,
            reference_match=len(mismatches) == 0,
            release_to_first_task_op_ms=round(release_to_first_task_op_ms, 3),
        ),
        error=None,
    )


def run_six_reader_benchmark(
    work_dir: Path,
    *,
    lanes: Sequence[str] = DEFAULT_LANES,
    unavailable_lanes: Sequence[str] = (),
    filler_rows: int = 2_000,
    concurrent_append: bool = True,
    barrier_timeout_s: float = 30.0,
    database_start_mode: str = DEFAULT_DATABASE_START_MODE,
    on_before_release: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Run the offline six-reader barrier benchmark on an isolated fixture."""
    if len(set(lanes)) != len(lanes):
        raise ValueError("lanes must be distinct")
    if filler_rows < 0:
        raise ValueError("filler_rows must be non-negative")
    if database_start_mode not in DATABASE_START_MODES:
        raise ValueError(
            f"unsupported database_start_mode {database_start_mode!r}; expected one of {DATABASE_START_MODES}"
        )
    declared_unavailable = tuple(dict.fromkeys(unavailable_lanes))
    eligible_lanes = tuple(lane for lane in lanes if lane not in declared_unavailable)
    partial_roster = (
        len(eligible_lanes) < EXPECTED_LANE_COUNT or len(declared_unavailable) > 0
    )

    paths = make_fixture_paths(work_dir)
    requests = [make_bound_request(lane, suffix="r1", revision=1) for lane in eligible_lanes]
    filler = [
        {
            "type": "liveness",
            "task_id": "fixture/filler",
            "message": "x" * 256,
            "seq": seq,
        }
        for seq in range(filler_rows)
    ]
    with paths.log.open("xb") as stream:
        stream.write(encode_jsonl_rows(requests))
        if filler:
            stream.write(encode_jsonl_rows(filler))

    # 1) Measure initial index construction separately.
    build_start_ns = perf_counter_ns()
    initial_pub = offline_index.publish(paths.index, paths.log, paths.generation)
    initial_build_ms = (perf_counter_ns() - build_start_ns) / 1e6
    initial_boundary = confirm_published_boundary(paths, initial_pub.boundary)
    initial_read_ready_ms = (perf_counter_ns() - build_start_ns) / 1e6

    # 2) Publish caller-verified accepted queue capture at the same log boundary.
    expected_queue: dict[str, tuple[str, ...]] = {
        req["to"]: (f"{idx + 1:064x}",) if idx % 2 == 0 else ()
        for idx, req in enumerate(requests)
    }
    accepted_capture = offline_index.AcceptedCapture(
        initial_boundary.log,
        tuple(
            offline_index.AcceptedEntry(
                req["request_id"],
                req["payload"]["task_revision"],
                req["to"],
                digest,
            )
            for req in requests
            for digest in expected_queue[req["to"]]
        ),
    )
    queue_start_ns = perf_counter_ns()
    published = offline_index.publish(
        paths.index,
        paths.log,
        paths.generation,
        accepted=accepted_capture,
    )
    queue_publish_ms = (perf_counter_ns() - queue_start_ns) / 1e6
    reader_boundary = confirm_published_boundary(paths, published.boundary)

    # 3) Read identical fixture bytes via canonical reader for reference parity.
    canonical_rows, canonical_bytes_read, canonical_read_ms = read_canonical_reference(
        paths.log, paths.generation
    )
    references: dict[str, ExpectedLaneReference] = {}
    for req in requests:
        lane = str(req["to"])
        references[lane] = ExpectedLaneReference(
            lane=lane,
            request_id=str(req["request_id"]),
            revision=int(req["payload"]["task_revision"]),
            delivery_id=str(req["payload"]["delivery_id"]),
            request_event=req,
            controls=(),
            reply_candidates=(),
            closed=canonical_is_closed(canonical_rows, req),
            accepted_pending=expected_queue[lane],
            expected_answer=compute_deterministic_answer(
                request_id=str(req["request_id"]),
                revision=int(req["payload"]["task_revision"]),
                responder=lane,
                challenge=str(req["payload"]["challenge"]),
            ),
        )

    # 4) Spawn independent reader processes behind a common barrier.
    ctx = multiprocessing.get_context("spawn")
    ready_queue = ctx.Queue()
    output_queue = ctx.Queue()
    release_event = ctx.Event()
    readers = [
        ctx.Process(
            target=_reader_process_entry,
            args=(
                str(paths.index),
                str(paths.log),
                str(paths.generation),
                reader_boundary,
                {
                    "lane": req["to"],
                    "request_id": req["request_id"],
                    "revision": req["payload"]["task_revision"],
                    "delivery_id": req["payload"]["delivery_id"],
                },
                None,
                ready_queue,
                release_event,
                output_queue,
                barrier_timeout_s,
            ),
        )
        for req in requests
    ]

    append_info: dict[str, Any] = {
        "enabled": concurrent_append,
        "indexed_rows": 0,
        "canonical_bytes_read": 0,
        "publish_ms": None,
        "post_append_all_closed": None,
        "error": None,
    }
    raw_outputs: list[dict[str, Any]] = []
    release_utc = ""
    release_ns = 0

    def collect_outputs() -> None:
        nonlocal release_utc, release_ns
        release_utc = datetime.now(timezone.utc).isoformat()
        release_ns = perf_counter_ns()
        release_event.set()
        for _ in readers:
            try:
                raw_outputs.append(output_queue.get(timeout=barrier_timeout_s))
            except Empty:
                break

    failures: list[str] = []
    try:
        for reader in readers:
            reader.start()

        ready_lanes: set[str] = set()
        for _ in readers:
            try:
                ready_lanes.add(str(ready_queue.get(timeout=barrier_timeout_s)))
            except Empty:
                break
        if ready_lanes != set(eligible_lanes):
            failures.append(
                f"barrier_readiness_mismatch: ready={sorted(ready_lanes)} expected={sorted(eligible_lanes)}"
            )

        if on_before_release is not None:
            on_before_release()

        if concurrent_append and requests:
            replies = [make_bound_reply(req) for req in requests]

            def publish_append() -> tuple[offline_index.Publication, float]:
                start_ns = perf_counter_ns()
                publication = offline_index.publish(paths.index, paths.log, paths.generation)
                return publication, (perf_counter_ns() - start_ns) / 1e6

            try:
                with paths.log.open("ab") as stream:
                    stream.write(encode_jsonl_rows(replies))
            except OSError as exc:
                append_info["error"] = f"append_write_failed:{exc!r}"
                collect_outputs()
            else:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending_append = pool.submit(publish_append)
                    collect_outputs()
                    try:
                        appended_pub, append_ms = pending_append.result(timeout=barrier_timeout_s)
                    except Exception as exc:
                        append_info["error"] = f"append_publish_failed:{exc!r}"
                    else:
                        append_info.update(
                            indexed_rows=appended_pub.indexed_rows,
                            canonical_bytes_read=appended_pub.canonical_bytes_read,
                            publish_ms=round(append_ms, 3),
                        )
                        try:
                            append_info["post_append_all_closed"] = all(
                                offline_index.lookup(
                                    paths.index,
                                    paths.log,
                                    paths.generation,
                                    appended_pub.boundary,
                                    request_id=req["request_id"],
                                    revision=req["payload"]["task_revision"],
                                    responder=req["to"],
                                ).closed
                                for req in requests
                            )
                        except offline_index.CoverageUnknown as exc:
                            append_info["error"] = f"post_append_lookup_failed:{exc!r}"
        else:
            collect_outputs()
    finally:
        release_event.set()
        for reader in readers:
            if reader.pid is not None:
                reader.join(timeout=5.0)
                if reader.is_alive():
                    reader.terminate()
                    reader.join(timeout=5.0)

    exit_codes = {
        lane: reader.exitcode for lane, reader in zip(eligible_lanes, readers)
    }
    raw_by_lane = {str(item["lane"]): item for item in raw_outputs}
    observations: list[LaneObservation] = []
    if append_info["error"] is not None:
        failures.append(append_info["error"])

    for lane in eligible_lanes:
        ref = references[lane]
        if lane not in raw_by_lane:
            failures.append(f"missing_observation:{lane}")
            continue
        obs = _compare_observation_against_reference(raw_by_lane[lane], ref, release_ns)
        observations.append(obs)
        if obs.error:
            failures.append(f"lane_error:{lane}:{obs.error}")
        if not obs.reference_match:
            failures.append(
                f"reference_mismatch:{lane}:{','.join(obs.reference_mismatches)}"
            )
        if obs.release_to_first_task_op_ms is not None and (
            obs.release_to_first_task_op_ms > WAKE_TO_WORK_BUDGET_MS
        ):
            failures.append(
                f"offline_budget_exceeded:{lane}:{obs.release_to_first_task_op_ms}ms"
            )
        if exit_codes.get(lane) != 0:
            failures.append(f"nonzero_exit:{lane}:{exit_codes.get(lane)}")

    distinct_pids = len({obs.pid for obs in observations if obs.pid > 0})
    if eligible_lanes and distinct_pids != len(eligible_lanes):
        failures.append(
            f"distinct_pid_count:{distinct_pids}!={len(eligible_lanes)}"
        )
    if append_info["enabled"] and append_info["post_append_all_closed"] is False:
        failures.append("post_append_closure_incomplete")

    valid_cold = [obs for obs in observations if obs.cold_read_ms is not None]
    valid_warm = [obs for obs in observations if obs.warm_read_ms is not None]
    valid_rel = [obs for obs in observations if obs.release_to_first_task_op_ms is not None]

    slowest_cold = max(valid_cold, key=lambda o: o.cold_read_ms, default=None)
    slowest_warm = max(valid_warm, key=lambda o: o.warm_read_ms, default=None)
    slowest_rel = max(
        valid_rel, key=lambda o: o.release_to_first_task_op_ms, default=None
    )

    roster_status = (
        "unmeasured_partial_roster" if partial_roster else "complete_six_lanes_offline_only"
    )
    reader_outcome_summary = summarize_reader_outcomes(
        observations, expected_lanes=eligible_lanes
    )
    fixture_lookup_passed = (not partial_roster) and len(failures) == 0

    return {
        "schema": SCHEMA,
        "measurement_scope": "offline_fixture_lookup_only",
        "database_start_mode": database_start_mode,
        "ordinary_closed_start": database_start_mode == DEFAULT_DATABASE_START_MODE,
        "live_six_lane_acceptance": "unknown_offline_fixture_only",
        "six_lane_acceptance_status": roster_status,
        "fixture_lookup_passed": fixture_lookup_passed,
        "reader_outcome_summary": reader_outcome_summary,
        "budgets_ms": {
            "wake_to_work_max_ms": WAKE_TO_WORK_BUDGET_MS,
            "reply_publication_max_ms": REPLY_PUBLICATION_BUDGET_MS,
        },
        "roster": {
            "requested_lanes": list(lanes),
            "unavailable_lanes": list(declared_unavailable),
            "eligible_lanes": list(eligible_lanes),
            "eligible_count": len(eligible_lanes),
            "distinct_reader_pids": distinct_pids,
        },
        "barrier": {
            "common_release_utc": release_utc,
            "clock_source": "time.perf_counter_ns",
            "filler_rows": filler_rows,
        },
        "index_construction": {
            "initial_build_ms": round(initial_build_ms, 3),
            "initial_read_ready_ms": round(initial_read_ready_ms, 3),
            "initial_indexed_rows": initial_pub.indexed_rows,
            "initial_canonical_bytes_read": initial_pub.canonical_bytes_read,
            "queue_publish_ms": round(queue_publish_ms, 3),
            "concurrent_append": append_info,
        },
        "canonical_reference": {
            "canonical_full_reads": 1,
            "indexed_full_reads": 0,
            "canonical_read_ms": round(canonical_read_ms, 3),
            "canonical_bytes_read": canonical_bytes_read,
            "canonical_row_count": len(canonical_rows),
        },
        "slowest_lane": {
            "cold_read": None
            if slowest_cold is None
            else {"lane": slowest_cold.lane, "ms": slowest_cold.cold_read_ms},
            "warm_read": None
            if slowest_warm is None
            else {"lane": slowest_warm.lane, "ms": slowest_warm.warm_read_ms},
            "release_to_first_task_op": None
            if slowest_rel is None
            else {
                "lane": slowest_rel.lane,
                "ms": slowest_rel.release_to_first_task_op_ms,
            },
        },
        "per_lane": [asdict(obs) for obs in observations],
        "failures": failures,
        "explicit_unknowns": list(EXPLICIT_UNKNOWNS),
    }


def run_control_and_failure_suite(work_dir: Path) -> dict[str, Any]:
    """Exercise control and failure parity in fresh scenario directories."""
    checks: list[ScenarioCheck] = []
    s1_dir = work_dir / "controls_and_queue"
    s2_dir = work_dir / "partial_last_row"
    s3_dir = work_dir / "replaced_log"

    # Reserve every scenario before publishing any fixture data.
    with ExitStack() as cleanup:
        for directory in (s1_dir, s2_dir, s3_dir):
            try:
                directory.mkdir(parents=True)
            except FileExistsError as exc:
                raise FileExistsError(f"fixture path already exists: {directory}") from exc
            cleanup.callback(directory.rmdir)
        cleanup.pop_all()

    # Scenario 1: repeated delivery, wrong nonce, replaced request, prior HOLD,
    # later cancellation, and accepted queue entry on identical fixture bytes.
    paths = make_fixture_paths(s1_dir)
    lane = DEFAULT_LANES[1]
    req = make_bound_request(lane, suffix="ctrl-r1", revision=1, ts_utc="2026-12-03T12:00:00Z")
    task = str(req["task_id"])
    prior_hold = {
        "agent": "operator",
        "type": "decision",
        "status": "hold",
        "task_id": task,
        "ts_utc": "2026-12-03T11:59:50Z",
    }
    repeated_delivery = dict(req, ts_utc="2026-12-03T12:00:05Z")
    reminder_delivery = dict(req, ts_utc="2026-12-03T12:15:00Z")
    replacement = make_bound_request(
        lane,
        suffix="ctrl-r2",
        revision=2,
        ts_utc="2026-12-03T12:15:30Z",
        task_id="fixture/six-reader/replacement",
        replaces=str(req["request_id"]),
    )
    later_cancel = {
        "agent": "operator",
        "type": "decision",
        "status": "cancelled",
        "task_id": task,
        "in_reply_to_request_id": req["request_id"],
        "ts_utc": "2026-12-03T12:16:00Z",
    }
    wrong_nonce_reply = make_bound_reply(
        req,
        nonce="wrong-nonce-value",
        ts_utc="2026-12-03T12:16:30Z",
    )
    with paths.log.open("xb") as stream:
        stream.write(
            encode_jsonl_rows(
                (
                    prior_hold,
                    req,
                    repeated_delivery,
                    reminder_delivery,
                    replacement,
                    later_cancel,
                    wrong_nonce_reply,
                )
            )
        )
    base_pub = offline_index.publish(paths.index, paths.log, paths.generation)
    accepted_digest = "b" * 64
    queue_cap = offline_index.AcceptedCapture(
        base_pub.boundary.log,
        (
            offline_index.AcceptedEntry(
                req["request_id"], 1, lane, accepted_digest
            ),
        ),
    )
    queue_pub = offline_index.publish(
        paths.index, paths.log, paths.generation, accepted=queue_cap
    )
    canonical_rows, canonical_bytes, _ = read_canonical_reference(
        paths.log, paths.generation
    )
    indexed_req = offline_index.lookup(
        paths.index,
        paths.log,
        paths.generation,
        queue_pub.boundary,
        request_id=req["request_id"],
        revision=1,
        responder=lane,
    )
    indexed_rep = offline_index.lookup(
        paths.index,
        paths.log,
        paths.generation,
        queue_pub.boundary,
        request_id=replacement["request_id"],
        revision=2,
        responder=lane,
    )
    control_events = [row.event for row in indexed_req.controls]
    reply_events = [row.event for row in indexed_req.reply_candidates]
    canonical_closed_req = canonical_is_closed(canonical_rows, req)
    canonical_closed_rep = canonical_is_closed(canonical_rows, replacement)

    scenario_map = [
        (
            "repeated_delivery",
            indexed_req.request.event == req and indexed_req.closed == canonical_closed_req is False,
            {
                "canonical_closed": canonical_closed_req,
                "indexed_closed": indexed_req.closed,
                "delivery_rows_in_log": 3,
            },
        ),
        (
            "wrong_nonce",
            wrong_nonce_reply in reply_events and indexed_req.closed == canonical_closed_req is False,
            {
                "wrong_nonce_visible": wrong_nonce_reply in reply_events,
                "closed_matches_canonical": indexed_req.closed == canonical_closed_req,
            },
        ),
        (
            "replaced_request",
            replacement in control_events
            and indexed_rep.request.event == replacement
            and indexed_rep.closed == canonical_closed_rep is False,
            {
                "replacement_in_controls": replacement in control_events,
                "replacement_lookup_matches": indexed_rep.request.event == replacement,
            },
        ),
        (
            "prior_hold",
            prior_hold in control_events and control_events[0] == prior_hold,
            {"prior_hold_first_control": control_events[0] == prior_hold if control_events else False},
        ),
        (
            "later_cancellation",
            later_cancel in control_events and later_cancel in reply_events,
            {
                "cancel_in_controls": later_cancel in control_events,
                "cancel_in_reply_candidates": later_cancel in reply_events,
            },
        ),
        (
            "accepted_queue_entry",
            indexed_req.accepted_pending == (accepted_digest,)
            and indexed_rep.accepted_pending == (),
            {
                "request_pending": list(indexed_req.accepted_pending or ()),
                "replacement_pending": list(indexed_rep.accepted_pending or ()),
            },
        ),
    ]
    for name, ok, details in scenario_map:
        checks.append(
            ScenarioCheck(
                name=name,
                passed=bool(ok),
                indexed_full_reads=0,
                canonical_bytes_read=canonical_bytes,
                indexed_bytes_read=indexed_req.canonical_bytes_read,
                recovery_ms=None,
                details=details,
            )
        )

    # Scenario 2: partial last row -> publish fails closed, pinned boundary stays readable.
    p2 = make_fixture_paths(s2_dir)
    req2 = make_bound_request(DEFAULT_LANES[0], suffix="partial-r1", revision=1)
    with p2.log.open("xb") as stream:
        stream.write(encode_jsonl_rows((req2,)))
    pub2 = offline_index.publish(p2.index, p2.log, p2.generation)
    with p2.log.open("ab") as stream:
        stream.write(b'{"truncated": true')
    partial_rejected = False
    try:
        offline_index.publish(p2.index, p2.log, p2.generation)
    except offline_index.CoverageUnknown:
        partial_rejected = True
    prior_boundary_readable = (
        offline_index.lookup(
            p2.index,
            p2.log,
            p2.generation,
            pub2.boundary,
            request_id=req2["request_id"],
            revision=1,
            responder=req2["to"],
        ).request.event
        == req2
    )
    checks.append(
        ScenarioCheck(
            name="partial_last_row",
            passed=partial_rejected and prior_boundary_readable,
            indexed_full_reads=0,
            canonical_bytes_read=p2.log.stat().st_size,
            indexed_bytes_read=len(encode_jsonl_rows((req2,))),
            recovery_ms=None,
            details={
                "publish_failed_closed": partial_rejected,
                "prior_pinned_boundary_readable": prior_boundary_readable,
            },
        )
    )

    # Scenario 3: replaced log -> fails closed on old index, separate recovery timing on fresh index.
    p3 = make_fixture_paths(s3_dir)
    req3 = make_bound_request(DEFAULT_LANES[2], suffix="replace-r1", revision=1)
    with p3.log.open("xb") as stream:
        stream.write(encode_jsonl_rows((req3,)))
    pub3 = offline_index.publish(p3.index, p3.log, p3.generation)
    swapped = s3_dir / "swapped.jsonl"
    with swapped.open("xb") as stream:
        stream.write(p3.log.read_bytes())
    os.replace(swapped, p3.log)
    publish_rejected = False
    lookup_rejected = False
    try:
        offline_index.publish(p3.index, p3.log, p3.generation)
    except offline_index.CoverageUnknown:
        publish_rejected = True
    try:
        offline_index.lookup(
            p3.index,
            p3.log,
            p3.generation,
            pub3.boundary,
            request_id=req3["request_id"],
            revision=1,
            responder=req3["to"],
        )
    except offline_index.CoverageUnknown:
        lookup_rejected = True

    recovery_index = s3_dir / "index_recovered.sqlite"
    rec_start_ns = perf_counter_ns()
    rec_pub = offline_index.publish(recovery_index, p3.log, p3.generation)
    rec_lookup = offline_index.lookup(
        recovery_index,
        p3.log,
        p3.generation,
        rec_pub.boundary,
        request_id=req3["request_id"],
        revision=1,
        responder=req3["to"],
    )
    recovery_ms = (perf_counter_ns() - rec_start_ns) / 1e6
    checks.append(
        ScenarioCheck(
            name="replaced_log",
            passed=publish_rejected and lookup_rejected and rec_lookup.request.event == req3,
            indexed_full_reads=0,
            canonical_bytes_read=p3.log.stat().st_size,
            indexed_bytes_read=rec_lookup.canonical_bytes_read,
            recovery_ms=round(recovery_ms, 3),
            details={
                "old_index_publish_failed_closed": publish_rejected,
                "old_index_lookup_failed_closed": lookup_rejected,
                "fresh_index_recovered": rec_lookup.request.event == req3,
            },
        )
    )

    return {
        "all_passed": all(check.passed for check in checks),
        "scenario_count": len(checks),
        "scenarios": [asdict(check) for check in checks],
    }


def run_closed_start_series(
    work_dir: Path,
    *,
    trials: int = 5,
    lanes: Sequence[str] = DEFAULT_LANES,
    unavailable_lanes: Sequence[str] = (),
    filler_rows: int = 2_000,
    concurrent_append: bool = False,
    barrier_timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Run N ordinary closed-database cold-start barrier trials and aggregate all reader outcomes."""
    if trials < 1:
        raise ValueError("trials must be >= 1")
    per_trial: list[dict[str, Any]] = []
    agg_counts: dict[str, int] = {}
    trials_passed = 0
    total_attempts = 0
    total_succeeded = 0

    for idx in range(trials):
        trial_report = run_six_reader_benchmark(
            work_dir / f"closed_trial_{idx}",
            lanes=lanes,
            unavailable_lanes=unavailable_lanes,
            filler_rows=filler_rows,
            concurrent_append=concurrent_append,
            barrier_timeout_s=barrier_timeout_s,
            database_start_mode=DEFAULT_DATABASE_START_MODE,
        )
        summary = trial_report["reader_outcome_summary"]
        passed = bool(trial_report["fixture_lookup_passed"])
        if passed:
            trials_passed += 1
        total_attempts += int(summary["total_readers"])
        total_succeeded += int(summary["succeeded"])
        for cls, count in summary["by_outcome_class"].items():
            agg_counts[cls] = agg_counts.get(cls, 0) + int(count)
        per_trial.append(
            {
                "trial_index": idx,
                "passed": passed,
                "reader_outcome_summary": summary,
                "slowest_lane": trial_report["slowest_lane"],
                "failures": trial_report["failures"],
            }
        )

    return {
        "schema": SCHEMA,
        "measurement_scope": "offline_fixture_lookup_only",
        "database_start_mode": DEFAULT_DATABASE_START_MODE,
        "ordinary_closed_start": True,
        "live_six_lane_acceptance": "unknown_offline_fixture_only",
        "filler_rows": filler_rows,
        "concurrent_append": concurrent_append,
        "trials_run": trials,
        "trials_passed": trials_passed,
        "trials_failed": trials - trials_passed,
        "all_trials_passed": trials_passed == trials,
        "total_reader_attempts": total_attempts,
        "total_reader_succeeded": total_succeeded,
        "total_reader_failed": total_attempts - total_succeeded,
        "by_outcome_class": dict(sorted(agg_counts.items())),
        "per_trial": per_trial,
        "explicit_unknowns": list(EXPLICIT_UNKNOWNS),
    }


def run_acceptance_fixture(
    work_dir: Path | None = None,
    *,
    lanes: Sequence[str] = DEFAULT_LANES,
    unavailable_lanes: Sequence[str] = (),
    filler_rows: int = 2_000,
    concurrent_append: bool = True,
    include_controls: bool = True,
    barrier_timeout_s: float = 30.0,
    database_start_mode: str = DEFAULT_DATABASE_START_MODE,
) -> dict[str, Any]:
    """Run the full offline six-reader benchmark and optional control suite."""
    if work_dir is not None:
        return _run_in_dir(
            work_dir,
            lanes=lanes,
            unavailable_lanes=unavailable_lanes,
            filler_rows=filler_rows,
            concurrent_append=concurrent_append,
            include_controls=include_controls,
            barrier_timeout_s=barrier_timeout_s,
            database_start_mode=database_start_mode,
        )
    with tempfile.TemporaryDirectory(prefix="wd_wake_six_reader_") as tmp:
        return _run_in_dir(
            Path(tmp),
            lanes=lanes,
            unavailable_lanes=unavailable_lanes,
            filler_rows=filler_rows,
            concurrent_append=concurrent_append,
            include_controls=include_controls,
            barrier_timeout_s=barrier_timeout_s,
            database_start_mode=database_start_mode,
        )


def _run_in_dir(
    root: Path,
    *,
    lanes: Sequence[str],
    unavailable_lanes: Sequence[str],
    filler_rows: int,
    concurrent_append: bool,
    include_controls: bool,
    barrier_timeout_s: float,
    database_start_mode: str,
) -> dict[str, Any]:
    report = run_six_reader_benchmark(
        root / "six_reader",
        lanes=lanes,
        unavailable_lanes=unavailable_lanes,
        filler_rows=filler_rows,
        concurrent_append=concurrent_append,
        barrier_timeout_s=barrier_timeout_s,
        database_start_mode=database_start_mode,
    )
    if include_controls:
        controls = run_control_and_failure_suite(root / "controls")
        report["control_and_failure_suite"] = controls
        if not controls["all_passed"]:
            report["fixture_lookup_passed"] = False
            report["failures"] = list(report["failures"]) + [
                f"control_scenario_failed:{item['name']}"
                for item in controls["scenarios"]
                if not item["passed"]
            ]
    return report


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline six-reader acceptance fixture for PR #2236."
    )
    parser.add_argument(
        "--filler-rows",
        type=int,
        default=2_000,
        help="Number of non-matching liveness rows in the synthetic log (default: 2000).",
    )
    parser.add_argument(
        "--closed-start-trials",
        type=int,
        default=None,
        help="Run N ordinary closed-database cold-start barrier trials and aggregate all reader outcomes.",
    )
    parser.add_argument(
        "--no-concurrent-append",
        action="store_true",
        help="Skip concurrent append during the six-reader barrier release.",
    )
    parser.add_argument(
        "--skip-controls",
        action="store_true",
        help="Skip the control and failure parity suite.",
    )
    parser.add_argument(
        "--unavailable-lane",
        action="append",
        default=[],
        help="Declare an unavailable lane before the run (repeatable).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Path to write the JSON report. Replaces an existing file at this path.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.closed_start_trials is not None:
        with tempfile.TemporaryDirectory(prefix="wd_wake_six_reader_series_") as tmp:
            root = Path(tmp)
            report = run_closed_start_series(
                root / "series",
                trials=args.closed_start_trials,
                unavailable_lanes=args.unavailable_lane,
                filler_rows=args.filler_rows,
                concurrent_append=not args.no_concurrent_append,
            )
            ok = bool(report["all_trials_passed"])
            if not args.skip_controls:
                controls = run_control_and_failure_suite(root / "controls")
                report["control_and_failure_suite"] = controls
                ok = ok and bool(controls["all_passed"])
    else:
        report = run_acceptance_fixture(
            filler_rows=args.filler_rows,
            concurrent_append=not args.no_concurrent_append,
            include_controls=not args.skip_controls,
            unavailable_lanes=args.unavailable_lane,
        )
        ok = bool(report["fixture_lookup_passed"])
    encoded = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
