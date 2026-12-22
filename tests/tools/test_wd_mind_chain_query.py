# SPDX-License-Identifier: BUSL-1.1
"""Synthetic verification of Mind projected queries and startup binding on rolling segment chains."""
from __future__ import annotations

import copy
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools import bridge_chain_source as chain_source  # noqa: E402
from tools import bridge_segment_chain as segment_chain  # noqa: E402
from tools import wd_mind_content_query_readonly as reader  # noqa: E402
from waggledance.core import bridge_log_reader as bridge  # noqa: E402

LANES = ("codex-lead-1", "codex-tools-1", "fable-5", "claude-rco-1", "claude-rco-2")
BUILD_LANES = LANES[:3]
ROSTER = {
    lane: f"00000000-0000-4000-8000-{idx:012d}"
    for idx, lane in enumerate(LANES, 1)
}
AVAILABLE = "2026-01-01T00:05:00.000000Z"
QUERY_TIME = "2026-01-01T00:10:00Z"
SEMANTIC_DIM = 384


def _raw(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _serialized(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, indent=1, allow_nan=False).encode("utf-8")


def _file_id(path: Path) -> str:
    with bridge._open_log(path) as stream:
        return bridge._file_identity(stream)


def _apply_checkout_crlf_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow running against a Windows autocrlf=true checkout after verifying pure CRLF parity."""
    req_pins = {}
    for rel, expected in reader._REQUIRED_CODE.items():
        data = (ROOT / rel).read_bytes()
        digest = _sha(data)
        norm = _sha(data.replace(b"\r\n", b"\n"))
        assert digest == expected or norm == expected, rel
        req_pins[rel] = digest
    monkeypatch.setattr(reader, "_REQUIRED_CODE", req_pins)

    hist_raw = (ROOT / reader._HISTORY_CODE).read_bytes()
    assert (
        _sha(hist_raw) == reader._HISTORY_SHA256
        or _sha(hist_raw.replace(b"\r\n", b"\n")) == reader._HISTORY_SHA256
    )
    monkeypatch.setattr(reader, "_HISTORY_SHA256", _sha(hist_raw))

    chain_pins = {}
    for rel, expected in reader._CHAIN_PINS.items():
        data = (ROOT / rel).read_bytes()
        digest = _sha(data)
        norm = _sha(data.replace(b"\r\n", b"\n"))
        assert digest == expected or norm == expected, rel
        chain_pins[rel] = digest
    monkeypatch.setattr(reader, "_CHAIN_PINS", chain_pins)


def _event(
    seq: int,
    message: str,
    *,
    ts_utc: str,
    task_id: str,
    event_type: str = "message",
    agent: str = "codex-lead-1",
) -> dict:
    return {
        "agent": agent,
        "agent_uuid": ROSTER[agent],
        "type": event_type,
        "status": "in_progress" if event_type == "message" else "done",
        "task_id": task_id,
        "ts_utc": ts_utc,
        "to": "codex-tools-1",
        "message": message,
        "seq": seq,
    }


def _build_all_tasks_inputs(
    source_path: Path,
    cursor: bridge.BridgeCursor,
    prefix_sha256: str,
) -> dict:
    scope_bytes = _raw({"schema": "wd.mind-task-scope.v1", "mode": "all_tasks"})
    nonreview_bytes = _raw(
        {"schema": "wd.q4-non-review-policy.v2", "task_scope": "all_tasks"}
    )
    roster_bytes = _raw(
        {
            "schema": "wd.q4-roster-snapshot.v1",
            "lanes": [
                {"agent": lane, "agent_uuid": ROSTER[lane]}
                for lane in sorted(LANES)
                if lane != "codex-tools-1"
            ],
            "tools_supervisor": {
                "agent": "codex-tools-1",
                "agent_uuid": ROSTER["codex-tools-1"],
            },
        }
    )
    message_policy_bytes = _raw(
        {
            "schema": "wd.mind-content-policy.v3",
            "lanes": list(BUILD_LANES),
            "types": ["message", "done"],
            "task_scope": "all_tasks",
            "removed_source_refs": [],
            "max_message_chars": 4096,
            "max_chunk_chars": 300,
        }
    )
    id_policy_bytes = _raw(
        {"schema": "wd.mind-identifier-policy.v2", "identifiers": []}
    )
    id_key = b"synthetic-only-hmac-key-0123456789abcdef"
    id_tag = hmac.new(id_key, id_policy_bytes, hashlib.sha256).hexdigest()

    decision = dict(
        reader.module_sha256s(),
        schema="wd.mind-content-route-decision.v3",
        decision="enable_content_route",
        projection_schema="wd.mind-content-memory-projection.v3",
        scope="wd.mind-all-task-projected-events.v1",
        nonreview_policy_sha256=_sha(nonreview_bytes),
        roster_sha256=_sha(roster_bytes),
        message_policy_sha256=_sha(message_policy_bytes),
        doc_policy_sha256=None,
        source_prefix={
            "sha256": prefix_sha256,
            "offset": cursor.offset,
            "generation": cursor.generation,
        },
        message_projection_schema="wd.bridge-mind-content-projection.v3",
        review_signal_excluded=False,
        approved_tasks_sha256=_sha(scope_bytes),
        identifier_policy_hmac=id_tag,
    )
    decision_bytes = _raw(decision)
    return {
        "enabled": True,
        "messages": {
            "source_path": str(source_path),
            "generation_path": str(source_path.with_name("events.generation.json")),
            "end_cursor": cursor,
            "policy_bytes": message_policy_bytes,
            "policy_sha256": _sha(message_policy_bytes),
        },
        "documents": None,
        "decision_bytes": decision_bytes,
        "decision_sha256": _sha(decision_bytes),
        "policy_bytes": nonreview_bytes,
        "policy_sha256": _sha(nonreview_bytes),
        "roster_bytes": roster_bytes,
        "roster_sha256": _sha(roster_bytes),
        "approved_tasks_bytes": scope_bytes,
        "approved_tasks_sha256": _sha(scope_bytes),
        "identifier_policy_binding": (id_policy_bytes, id_key, id_tag),
    }


class _ObservedStream(io.BytesIO):
    def __init__(self, raw: bytes) -> None:
        super().__init__(raw)
        self.reads = 0

    def read(self, size: int = -1) -> bytes:
        self.reads += 1
        return super().read(size)


class _SyntheticEncoder:
    def __init__(self, identity: dict) -> None:
        self.identity = copy.deepcopy(identity)
        self.calls: list[str] = []

    def query(self, text: str) -> tuple[float, ...]:
        self.calls.append("query: " + text[:2000])
        return (1.0,) + (0.0,) * (SEMANTIC_DIM - 1)


class _SyntheticFlatIP:
    metric_type = 0

    def __init__(self, vectors: list[tuple[float, ...]]) -> None:
        self.d = SEMANTIC_DIM
        self.ntotal = len(vectors)
        self._vectors = tuple(tuple(row) for row in vectors)

    def reconstruct_n(self, start: int, count: int) -> tuple[tuple[float, ...], ...]:
        return self._vectors[start : start + count]


class _SyntheticIndexProvider:
    def __init__(self, identity: dict, indices: dict[bytes, list[tuple[float, ...]]]) -> None:
        self.identity = copy.deepcopy(identity)
        self.indices = indices

    def load(self, index_bytes: bytes) -> _SyntheticFlatIP:
        assert index_bytes in self.indices
        return _SyntheticFlatIP(self.indices[index_bytes])


def _semantic_cell(
    records: list[dict],
    cell_id: str,
    index_bytes: bytes,
    vectors: list[tuple[float, ...]],
    encoder_identity: dict,
    projection_sha256: str,
    cutoff_utc: str,
) -> tuple[dict, dict]:
    scope = "wd.mind-all-task-projected-events.v1"
    projection_schema = "wd.mind-content-memory-projection.v3"
    ids, texts, provenance = [], [], []
    for record in records:
        for view in ("w", "d"):
            doc_id = record["record_id"] + "#" + view
            ids.append(doc_id)
            texts.append(reader.decode_text(record["stored_text"]))
            provenance.append(
                {
                    "record_id": doc_id,
                    "kind": "event",
                    "time_utc": record["time_utc"],
                    "cell_id": cell_id,
                    "provenance": dict(
                        record["provenance"],
                        record=record["record_id"],
                        view=view,
                        ref_kind="sha256_of_projected_metadata",
                        canonical_event=False,
                    ),
                }
            )
    vec_bytes = b"".join(
        struct.pack("<" + "f" * SEMANTIC_DIM, *row) for row in vectors
    )
    pairs = b"".join(
        doc_id.encode() + b"\0" + struct.pack("<" + "f" * SEMANTIC_DIM, *row)
        for doc_id, row in zip(ids, vectors)
    )
    artifacts = {
        "index": index_bytes,
        "vectors": vec_bytes,
        "meta": _raw(
            {
                "dim": SEMANTIC_DIM,
                "doc_ids": ids,
                "texts": texts,
                "metadata": [{} for _ in ids],
            }
        ),
        "provenance": b"".join(_raw(row) + b"\n" for row in provenance),
    }
    content = {
        "cell_id": cell_id,
        "count": len(ids),
        "dim": SEMANTIC_DIM,
        "cutoff_utc": cutoff_utc,
        "encoder": encoder_identity,
        "projection_sha256": projection_sha256,
        "projection_schema": projection_schema,
        "files": {name: _sha(raw) for name, raw in artifacts.items()},
        "ids_sha256": _sha("\n".join(ids).encode()),
        "pairs_sha256": _sha(pairs),
    }
    artifacts["receipt"] = _raw(
        {
            "schema": "wd.bridge-mind-hex-cell.v1",
            "authority": "none",
            "scope": scope,
            "content": content,
            "content_sha256": _sha(_raw(content)),
        }
    )
    pointer = {"generation": 1, "seq": 1, "receipt_sha256": _sha(artifacts["receipt"])}
    log = dict(pointer, schema="wd.bridge-mind-hex-cell-log.v1", prev_line_sha256="0" * 64)
    return {"pointer": _raw(pointer), "log": _raw(log) + b"\n", "artifacts": artifacts}, pointer


def _attach_semantic_query_inputs(
    snapshot: dict, projection: dict, query_text: str, *, target_text: str | None = None
) -> dict:
    scope = "wd.mind-all-task-projected-events.v1"
    projection_schema = "wd.mind-content-memory-projection.v3"
    identity = {
        "model": "intfloat/multilingual-e5-small",
        "revision": "synthetic-revision-v1",
        "weights_sha256": _sha(b"synthetic-weights-no-real-model"),
    }
    encoder_binding = {
        "schema": "wd.mind-readonly-encoder-binding.v1",
        "encoder": identity,
        "code_sha256": _sha(b"synthetic-encoder-code"),
        "query_policy": {
            "prefix": "query: ",
            "truncate_chars": 2000,
            "normalize": True,
            "dtype": "float32",
            "dim": SEMANTIC_DIM,
        },
    }
    index_binding = {
        "schema": "wd.mind-readonly-index-binding.v1",
        "index_type": "IndexFlatIP",
        "metric_type": 0,
        "code_sha256": _sha(b"synthetic-index-reader-code"),
    }
    cells, pointers, indices = {}, {}, {}
    records_all = projection["messages"]["records"]
    cutoff_utc = max(r["available_utc"] for r in records_all)
    for cell_id, subset in (
        ("general", [r for r in records_all if r["meta"]["type"] == "message"]),
        ("system", [r for r in records_all if r["meta"]["type"] == "done"]),
    ):
        if not subset:
            continue
        vectors = []
        for rec in subset:
            head = (
                (1.0, 0.0)
                if (target_text is None or rec["stored_text"] == target_text)
                else (0.0, 1.0)
            )
            vec = head + (0.0,) * (SEMANTIC_DIM - 2)
            vectors.extend((vec, vec))
        idx_bytes = b"synthetic-faiss-flat-ip:" + cell_id.encode()
        indices[idx_bytes] = vectors
        cells[cell_id], pointers[cell_id] = _semantic_cell(
            subset,
            cell_id,
            idx_bytes,
            vectors,
            identity,
            snapshot["projection_sha256"],
            cutoff_utc,
        )
        pointers[cell_id]["count"] = len(vectors)

    mem_manifest = {
        "schema": "wd.bridge-mind-hex-memory-step2.v1",
        "authority": "none",
        "scope": scope,
        "dim": SEMANTIC_DIM,
        "encoder": identity,
        "projection_schema": projection_schema,
        "cutoff_utc": cutoff_utc,
        "projection_sha256": snapshot["projection_sha256"],
        "cells": pointers,
        "records": len(records_all),
        "views": ["w", "d"],
        "independent_views": False,
    }
    mem_bytes = _raw(mem_manifest)
    descriptor = {
        "schema": "wd.bridge-mind-q4-memory-descriptor.v3",
        "scope": scope,
        "memory_sha256": _sha(mem_bytes),
        "dim": SEMANTIC_DIM,
        "encoder": identity,
    }
    return dict(
        snapshot,
        descriptor_bytes=_raw(descriptor),
        descriptor_sha256=_sha(_raw(descriptor)),
        memory_bytes=mem_bytes,
        memory_sha256=_sha(mem_bytes),
        cell_snapshots=cells,
        encoder_sha256=_sha(_raw(identity)),
        runtime_revision=identity["revision"],
        encoder_provider=_SyntheticEncoder(encoder_binding),
        encoder_binding_bytes=_raw(encoder_binding),
        encoder_binding_sha256=_sha(_raw(encoder_binding)),
        index_provider=_SyntheticIndexProvider(index_binding, indices),
        index_binding_bytes=_raw(index_binding),
        index_binding_sha256=_sha(_raw(index_binding)),
        stream=_ObservedStream(_raw({"situation": query_text, "time": QUERY_TIME})),
    )


def _setup_two_segments_plus_active(root: Path) -> tuple[Path, dict, bytes, bytes, bytes]:
    """Create 2 sealed segments + active events.jsonl (plus uncommitted post-cursor append)."""
    rows_seg0 = [
        _event(
            1,
            "segment zero bridge semantic projection review",
            ts_utc="2026-01-01T00:01:10.000000Z",
            task_id="task-alpha",
            event_type="message",
        ),
        _event(
            2,
            "segment zero queue lease settlement complete",
            ts_utc="2026-01-01T00:01:20.000000Z",
            task_id="task-alpha",
            event_type="done",
            agent="fable-5",
        ),
    ]
    # Segment 1 includes an out-of-order replayed timestamp older than segment 0!
    rows_seg1 = [
        _event(
            3,
            "replayed spool bridge semantic projection diagnostic",
            ts_utc="2026-01-01T00:00:05.000000Z",
            task_id="task-beta",
            event_type="message",
            agent="codex-tools-1",
        ),
        _event(
            4,
            "segment one capacity observer budget verified",
            ts_utc="2026-01-01T00:02:00.000000Z",
            task_id="task-beta",
            event_type="done",
        ),
    ]
    rows_active = [
        _event(
            5,
            "active tail bridge semantic projection ready",
            ts_utc="2026-01-01T00:03:00.000000Z",
            task_id="task-gamma",
            event_type="message",
            agent="fable-5",
        ),
        # Sensitive row must still be screened out cleanly on the chain path.
        _event(
            6,
            "contact fixture@example.invalid must be dropped",
            ts_utc="2026-01-01T00:03:10.000000Z",
            task_id="task-gamma",
            event_type="message",
        ),
    ]
    extra_after_cursor = (
        _raw(
            _event(
                7,
                "post cursor append after snapshot freeze",
                ts_utc="2026-01-01T00:04:00.000000Z",
                task_id="task-delta",
            )
        )
        + b"\n"
    )

    seg0 = b"".join(_raw(r) + b"\n" for r in rows_seg0)
    seg1 = b"".join(_raw(r) + b"\n" for r in rows_seg1)
    act_prefix = b"".join(_raw(r) + b"\n" for r in rows_active)

    shared = root / "shared"
    archive = shared / "archive"
    archive.mkdir(parents=True)
    (archive / f"{_sha(seg0)}.jsonl").write_bytes(seg0)
    (archive / f"{_sha(seg1)}.jsonl").write_bytes(seg1)
    manifest = segment_chain.build_manifest([seg0, seg1])
    (shared / "events.chain.json").write_bytes(segment_chain.dump_manifest(manifest))

    active_path = shared / "events.jsonl"
    active_path.write_bytes(act_prefix + extra_after_cursor)
    return active_path, manifest, seg0, seg1, act_prefix


def test_chain_pins_match_lf_bytes_and_stay_optional_for_legacy_and_generationless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert set(reader._CHAIN_PINS) == {
        "tools/bridge_segment_chain.py",
        "tools/bridge_chain_source.py",
    }
    for rel, expected in reader._CHAIN_PINS.items():
        assert len(expected) == 64 and expected == expected.lower()
        lf_bytes = (ROOT / rel).read_bytes().replace(b"\r\n", b"\n")
        assert _sha(lf_bytes) == expected, rel

    # history_prefix_readonly.py remains completely unchanged.
    hist_lf = (ROOT / reader._HISTORY_CODE).read_bytes().replace(b"\r\n", b"\n")
    assert _sha(hist_lf) == reader._HISTORY_SHA256 == (
        "8e0aadbcaa73584cc171adbd488140f6e950fda40561eb7048ac18637820a68d"
    )

    _apply_checkout_crlf_seams(monkeypatch)
    mod = reader._chain_dependency()
    assert mod is chain_source

    # Corrupt _CHAIN_PINS: generationless and legacy wd-history-v1-* MUST still succeed!
    monkeypatch.setattr(
        reader,
        "_CHAIN_PINS",
        {rel: "0" * 64 for rel in reader._CHAIN_PINS},
    )
    with pytest.raises(ValueError, match="dependency_changed"):
        reader._chain_dependency()

    # 1) Generationless projection works with broken/absent _CHAIN_PINS.
    genless_dir = tmp_path / "genless"
    genless_dir.mkdir()
    row_bytes = (
        _raw(
            _event(
                1,
                "generationless log still works without chain modules",
                ts_utc="2026-01-01T00:01:00.000000Z",
                task_id="task-intact",
            )
        )
        + b"\n"
    )
    genless_log = genless_dir / "events.jsonl"
    genless_log.write_bytes(row_bytes)
    genless_cursor = bridge.BridgeCursor(len(row_bytes), _file_id(genless_log), None)
    genless_inputs = _build_all_tasks_inputs(genless_log, genless_cursor, _sha(row_bytes))
    proj_genless = reader.rederive_complete_message_projection(**genless_inputs)
    assert proj_genless["messages"]["accepted"] == 1

    # 2) Legacy wd-history-v1-* split projection also works with broken/absent _CHAIN_PINS.
    leg_dir = tmp_path / "legacy_split"
    (leg_dir / "archive").mkdir(parents=True)
    r1 = (
        _raw(
            _event(
                1,
                "legacy split archived row",
                ts_utc="2026-01-01T00:01:00.000000Z",
                task_id="task-leg",
            )
        )
        + b"\n"
    )
    r2 = (
        _raw(
            _event(
                2,
                "legacy split retained row",
                ts_utc="2026-01-01T00:01:10.000000Z",
                task_id="task-leg",
            )
        )
        + b"\n"
    )
    whole_sha = _sha(r1 + r2)
    leg_tok = f"wd-history-v1-{len(r1)}-{len(r1) + len(r2)}-{whole_sha}"
    (leg_dir / "archive" / f"{whole_sha}.jsonl").write_bytes(r1)
    leg_active = leg_dir / "events.jsonl"
    leg_active.write_bytes(r2)
    (leg_dir / "events.generation.json").write_bytes(_raw({"generation": leg_tok}))
    leg_cursor = bridge.BridgeCursor(len(r1) + len(r2), _file_id(leg_active), leg_tok)
    leg_inputs = _build_all_tasks_inputs(leg_active, leg_cursor, whole_sha)
    proj_leg = reader.rederive_complete_message_projection(**leg_inputs)
    assert proj_leg["messages"]["accepted"] == 2


def test_real_projected_semantic_query_and_narrow_resolution_on_two_segments_plus_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apply_checkout_crlf_seams(monkeypatch)
    active_path, manifest, seg0, seg1, act_prefix = _setup_two_segments_plus_active(
        tmp_path / "chain_case"
    )
    frozen_bytes = seg0 + seg1 + act_prefix
    frozen_sha = _sha(frozen_bytes)
    chain_token = chain_source.make_chain_generation_token(
        manifest["total_bytes"], manifest["head"]
    )
    cursor = bridge.BridgeCursor(
        offset=len(frozen_bytes),
        file_identity=_file_id(active_path),
        generation=chain_token,
    )
    chain_inputs = _build_all_tasks_inputs(active_path, cursor, frozen_sha)
    chain_proj = reader.rederive_complete_message_projection(**chain_inputs)
    # 5 clean rows kept (across seg0, seg1 including out-of-order replay, and active); 1 PII row dropped.
    assert chain_proj["messages"]["accepted"] == 5

    # Compare against an unsplit single-file baseline of the exact same bytes: records must match 100%!
    flat_dir = tmp_path / "flat_baseline"
    flat_dir.mkdir()
    flat_log = flat_dir / "events.jsonl"
    flat_log.write_bytes(frozen_bytes)
    flat_cursor = bridge.BridgeCursor(len(frozen_bytes), _file_id(flat_log), None)
    flat_inputs = _build_all_tasks_inputs(flat_log, flat_cursor, frozen_sha)
    flat_proj = reader.rederive_complete_message_projection(**flat_inputs)
    assert chain_proj["messages"]["records"] == flat_proj["messages"]["records"]

    proj_bytes = _serialized(chain_proj)
    snapshot = dict(
        chain_inputs,
        projection_bytes=proj_bytes,
        projection_sha256=_sha(proj_bytes),
    )
    _, verified_ctx, report = reader._verified_complete(snapshot)
    assert report["status"] == "MATCH"

    # Run real complete projected semantic queries targeting Segment 0, Segment 1 (replayed),
    # and Active events.jsonl in turn, resolving each back to verified stored_text!
    for expected_hit in (
        "segment zero bridge semantic projection review",
        "replayed spool bridge semantic projection diagnostic",
        "active tail bridge semantic projection ready",
    ):
        query_case = _attach_semantic_query_inputs(
            snapshot,
            chain_proj,
            "retry network outage",
            target_text=expected_hit,
        )
        answer = reader.query_complete_content_snapshot(**query_case)
        assert answer["schema"] == "wd.q4-content-snapshot-query.v3"
        assert answer["status"] in ("ANSWER", "SEMANTIC_CANDIDATE")
        assert answer["authority"] == "none"
        assert answer["results"], answer

        query_hits = [
            {
                "ref_sha256": item["ref_sha256"],
                "doc_id_sha256": item["doc_id_sha256"],
                "ref_kind": item["ref_kind"],
                "canonical_event": item["canonical_event"],
            }
            for item in answer["results"]
        ]
        resolved_from_query = reader.resolve_content_results(
            query_hits, QUERY_TIME, _complete=True, **snapshot
        )
        assert [item["stored_text"] for item in resolved_from_query] == [expected_hit]

    # Also exercise _check_narrow_source and _open_split random-access byte resolution
    # for every accepted record across seg0, seg1, and active events.jsonl!
    reader._check_narrow_source(verified_ctx)
    hits = [
        {
            "ref_sha256": _sha(rec["provenance"]["event_ref"].encode("utf-8")),
            "doc_id_sha256": _sha(rec["record_id"].encode("utf-8")),
            "ref_kind": "sha256_of_projected_metadata",
            "canonical_event": False,
        }
        for rec in chain_proj["messages"]["records"]
    ]
    resolved = reader.resolve_content_results(
        hits, QUERY_TIME, _complete=True, **snapshot
    )
    assert len(resolved) == 5
    assert [r["stored_text"] for r in resolved] == [
        rec["stored_text"] for rec in chain_proj["messages"]["records"]
    ]


@pytest.mark.parametrize(
    "fault",
    [
        "active_prefix_drift",
        "segment_0_drift",
        "segment_1_missing_gap",
        "active_replaced_swap",
        "seal_intent_present",
        "mixed_generation_sidecar_on_chain",
        "live_rotation_extended_chain",
        "tampered_chain_module_pin",
    ],
)
def test_chain_projected_query_rejects_drift_mixed_seal_intent_and_live_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    _apply_checkout_crlf_seams(monkeypatch)
    active_path, manifest, seg0, seg1, act_prefix = _setup_two_segments_plus_active(
        tmp_path
    )
    shared = active_path.parent
    archive = shared / "archive"
    frozen_bytes = seg0 + seg1 + act_prefix
    cursor = bridge.BridgeCursor(
        offset=len(frozen_bytes),
        file_identity=_file_id(active_path),
        generation=chain_source.make_chain_generation_token(
            manifest["total_bytes"], manifest["head"]
        ),
    )
    chain_inputs = _build_all_tasks_inputs(active_path, cursor, _sha(frozen_bytes))
    chain_proj = reader.rederive_complete_message_projection(**chain_inputs)
    proj_bytes = _serialized(chain_proj)
    snapshot = dict(
        chain_inputs,
        projection_bytes=proj_bytes,
        projection_sha256=_sha(proj_bytes),
    )
    _, verified_ctx, _ = reader._verified_complete(snapshot)

    if fault == "active_prefix_drift":
        raw_act = bytearray(active_path.read_bytes())
        raw_act[10] ^= 0x01
        active_path.write_bytes(bytes(raw_act))
    elif fault == "segment_0_drift":
        p0 = archive / f"{_sha(seg0)}.jsonl"
        raw0 = bytearray(p0.read_bytes())
        raw0[8] ^= 0x01
        p0.write_bytes(bytes(raw0))
    elif fault == "segment_1_missing_gap":
        (archive / f"{_sha(seg1)}.jsonl").unlink()
    elif fault == "active_replaced_swap":
        repl = shared / "events.jsonl.swap"
        repl.write_bytes(active_path.read_bytes())
        os.rename(active_path, shared / "events.jsonl.retired")
        os.rename(repl, active_path)
    elif fault == "seal_intent_present":
        (shared / "events.seal-intent.json").write_bytes(b'{"sealing":true}\n')
    elif fault == "mixed_generation_sidecar_on_chain":
        (shared / "events.generation.json").write_bytes(
            _raw({"generation": f"wd-history-v1-10-20-{'a' * 64}"})
        )
    elif fault == "live_rotation_extended_chain":
        # Seal active prefix into segment 2 and extend events.chain.json after snapshot bind!
        (archive / f"{_sha(act_prefix)}.jsonl").write_bytes(act_prefix)
        m_ext = segment_chain.build_manifest([seg0, seg1, act_prefix])
        (shared / "events.chain.json").write_bytes(segment_chain.dump_manifest(m_ext))
    elif fault == "tampered_chain_module_pin":
        bad_pins = dict(reader._CHAIN_PINS)
        bad_pins["tools/bridge_chain_source.py"] = "f" * 64
        monkeypatch.setattr(reader, "_CHAIN_PINS", bad_pins)

    # Full projected semantic query MUST refuse with fixed ContentQueryRefused token.
    bad_query = _attach_semantic_query_inputs(snapshot, chain_proj, "bridge review")
    with pytest.raises(reader.ContentQueryRefused, match="^content_query_refused$"):
        reader.query_complete_content_snapshot(**bad_query)

    # Re-derivation MUST also refuse.
    with pytest.raises(reader.ContentQueryRefused, match="^content_query_refused$"):
        reader.rederive_complete_message_projection(**chain_inputs)

    # Runtime narrow source checks (_check_narrow_source / _open_split) MUST also refuse:
    # metadata/pin/layout faults fail at _check_narrow_source; payload byte flips fail at _open_split.
    narrow_failed = False
    try:
        reader._check_narrow_source(verified_ctx)
        with reader._open_split(verified_ctx) as stream:
            stream.read()
    except ValueError:
        narrow_failed = True
    assert narrow_failed, fault


@pytest.mark.parametrize(
    "mixed_case",
    [
        "chain_manifest_on_legacy_split",
        "seal_intent_on_legacy_split",
        "chain_manifest_on_generationless",
        "seal_intent_on_generationless",
    ],
)
def test_legacy_and_generationless_paths_reject_mixed_chain_or_seal_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mixed_case: str
) -> None:
    _apply_checkout_crlf_seams(monkeypatch)
    r1 = (
        _raw(
            _event(
                1,
                "first event row",
                ts_utc="2026-01-01T00:01:00.000000Z",
                task_id="task-mix",
            )
        )
        + b"\n"
    )
    r2 = (
        _raw(
            _event(
                2,
                "second event row",
                ts_utc="2026-01-01T00:01:10.000000Z",
                task_id="task-mix",
            )
        )
        + b"\n"
    )
    shared = tmp_path / "shared"
    (shared / "archive").mkdir(parents=True)
    active = shared / "events.jsonl"

    if "legacy_split" in mixed_case:
        whole_sha = _sha(r1 + r2)
        tok = f"wd-history-v1-{len(r1)}-{len(r1) + len(r2)}-{whole_sha}"
        (shared / "archive" / f"{whole_sha}.jsonl").write_bytes(r1)
        active.write_bytes(r2)
        (shared / "events.generation.json").write_bytes(_raw({"generation": tok}))
        cursor = bridge.BridgeCursor(len(r1) + len(r2), _file_id(active), tok)
        inputs = _build_all_tasks_inputs(active, cursor, whole_sha)
    else:
        active.write_bytes(r1 + r2)
        cursor = bridge.BridgeCursor(len(r1) + len(r2), _file_id(active), None)
        inputs = _build_all_tasks_inputs(active, cursor, _sha(r1 + r2))

    # Positive control before injecting the mixed file.
    proj = reader.rederive_complete_message_projection(**inputs)
    assert proj["messages"]["accepted"] == 2
    snap = dict(
        inputs,
        projection_bytes=_serialized(proj),
        projection_sha256=_sha(_serialized(proj)),
    )
    _, ctx, _ = reader._verified_complete(snap)
    reader._check_narrow_source(ctx)

    if "chain_manifest" in mixed_case:
        (shared / "events.chain.json").write_bytes(
            segment_chain.dump_manifest(segment_chain.build_manifest([r1]))
        )
    else:
        (shared / "events.seal-intent.json").write_bytes(b"{}\n")

    with pytest.raises(ValueError):
        reader._check_narrow_source(ctx)
    with pytest.raises(reader.ContentQueryRefused, match="^content_query_refused$"):
        reader.rederive_complete_message_projection(**inputs)


@pytest.mark.parametrize(
    "bundle_case",
    [
        "ok", "missing_chain_pin", "wrong_chain_pin", "seal_intent",
        "mixed_generation", "unlisted_segment", "changed_segment",
    ],
)
def test_startup_bind_history_source_in_lf_bundle_subprocess(
    tmp_path: Path, bundle_case: str
) -> None:
    """Verify startup._bind_history_source with unpatched LF _CHAIN_PINS and _REQUIRED_CODE."""
    bundle = tmp_path / "bundle"
    boot = bundle / "tools-bootstrap"
    boot.mkdir(parents=True)
    runtime_root = tmp_path / "runtime"
    active_path, manifest, seg0, seg1, act_prefix = _setup_two_segments_plus_active(
        runtime_root
    )
    frozen_bytes = seg0 + seg1 + act_prefix
    frozen_sha = _sha(frozen_bytes)
    active_id = _file_id(active_path)
    token = chain_source.make_chain_generation_token(
        manifest["total_bytes"], manifest["head"]
    )

    fleet_bytes = _raw({"schema_version": 2, "runtime_root": str(runtime_root)})
    (bundle / "wd-fleet.json").write_bytes(fleet_bytes)
    files_map: dict[str, str] = {"wd-fleet.json": _sha(fleet_bytes).upper()}

    packaged_relpaths = (
        set(reader._REQUIRED_CODE)
        | set(reader._CHAIN_PINS)
        | {
            "tools/wd_mind_content_query_readonly.py",
            "tools/wd_mind_startup_content.py",
        }
    )
    for rel in sorted(packaged_relpaths):
        lf_data = (ROOT / rel).read_bytes().replace(b"\r\n", b"\n")
        dest = boot.joinpath(*rel.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(lf_data)
        files_map["tools-bootstrap/" + rel] = _sha(lf_data).upper()

    if bundle_case == "missing_chain_pin":
        files_map.pop("tools-bootstrap/tools/bridge_chain_source.py")
    elif bundle_case == "wrong_chain_pin":
        files_map["tools-bootstrap/tools/bridge_chain_source.py"] = "0" * 64
    elif bundle_case == "seal_intent":
        (active_path.parent / "events.seal-intent.json").write_bytes(b"{}\n")
    elif bundle_case == "unlisted_segment":
        data = b'{"extra":true}\n'
        extra = active_path.parent / "archive" / f"{_sha(data)}.jsonl"
        assert not extra.exists()
        extra.write_bytes(data)
    elif bundle_case == "changed_segment":
        segment = active_path.parent / "archive" / f"{_sha(seg0)}.jsonl"
        assert segment.read_bytes() == seg0
        segment.write_bytes(bytes([seg0[0] ^ 1]) + seg0[1:])
    elif bundle_case == "mixed_generation":
        (active_path.parent / "events.generation.json").write_bytes(
            _raw({"generation": f"wd-history-v1-10-20-{'a' * 64}"})
        )

    dep_manifest_bytes = _raw({"schema_version": 1, "files": files_map})
    (bundle / "deployment-manifest.json").write_bytes(dep_manifest_bytes)
    dep_manifest_sha = _sha(dep_manifest_bytes)

    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(boot)!r})\n"
        "from tools import wd_mind_content_query_readonly as reader\n"
        "from tools import wd_mind_startup_content as startup\n"
        "from waggledance.core import bridge_log_reader as bridge\n"
        f"cursor = bridge.BridgeCursor({len(frozen_bytes)}, {active_id!r}, {token!r})\n"
        "binding = startup._bind_history_source(\n"
        f"    bundle_root={str(bundle)!r},\n"
        f"    expected_manifest_sha256={dep_manifest_sha!r},\n"
        "    cursor=cursor,\n"
        f"    expected_prefix_sha256={frozen_sha!r},\n"
        ")\n"
        "assert reader._chain_dependency().__name__ == 'tools.bridge_chain_source'\n"
        "print('BOUND_OK', binding.prefix_sha256)\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AGENT_BRIDGE_", "WD_AGENT_", "WD_BRIDGE_", "WD_REBOOT_"))
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-E", "-B", "-c", script],
        cwd=bundle,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if bundle_case == "ok":
        assert proc.returncode == 0, proc.stderr
        assert f"BOUND_OK {frozen_sha}" in proc.stdout
    else:
        assert proc.returncode != 0
        assert "StartupSourceRefused" in proc.stderr


def test_idle_history_cancellation_context_contract_and_thread_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Thread-scoped ContextVar contract, nesting, None no-op, and copy_context thread fence."""
    import contextvars
    import threading

    _apply_checkout_crlf_seams(monkeypatch)
    active_path, manifest, seg0, seg1, act_prefix = _setup_two_segments_plus_active(
        tmp_path
    )
    frozen_bytes = seg0 + seg1 + act_prefix
    token = chain_source.make_chain_generation_token(
        manifest["total_bytes"], manifest["head"]
    )
    cursor = bridge.BridgeCursor(len(frozen_bytes), _file_id(active_path), token)
    inputs = _build_all_tasks_inputs(active_path, cursor, _sha(frozen_bytes))

    # No-context and None-context are pure no-ops.
    reader._check_idle_cancelled()
    with reader._idle_history_cancellation(None):
        reader._check_idle_cancelled()
    baseline = reader.rederive_complete_message_projection(**inputs)

    with reader._idle_history_cancellation(lambda: False):
        assert reader.rederive_complete_message_projection(**inputs) == baseline

    for invalid in (True, 123, "stop"):
        with pytest.raises(ValueError, match="^invalid_idle_cancellation$"):
            with reader._idle_history_cancellation(invalid):
                pass

    # Without an active cancellation context, internal ValueError('owner_stopping')
    # still follows unchanged ContentQueryRefused fail-closed behavior.
    with monkeypatch.context() as mp:
        mp.setattr(
            reader,
            "_projection",
            lambda *a, **kw: (_ for _ in ()).throw(ValueError("owner_stopping")),
        )
        with pytest.raises(reader.ContentQueryRefused, match="^content_query_refused$"):
            reader.rederive_complete_message_projection(**inputs)

    # Nested contexts honor outer OR inner cancellation and restore cleanly on exit.
    outer_flag = False
    inner_flag = False
    with reader._idle_history_cancellation(lambda: outer_flag):
        reader._check_idle_cancelled()
        with reader._idle_history_cancellation(lambda: inner_flag):
            inner_flag = True
            with pytest.raises(ValueError, match="^owner_stopping$"):
                reader._check_idle_cancelled()
        inner_flag = False
        reader._check_idle_cancelled()
        outer_flag = True
        with reader._idle_history_cancellation(lambda: False):
            # Inner False must never mask an outer True stop signal!
            with pytest.raises(ValueError, match="^owner_stopping$"):
                reader._check_idle_cancelled()
    reader._check_idle_cancelled()

    # Another thread (even launched under contextvars.copy_context().run) never
    # inherits or triggers this thread's active cancellation context.
    worker_outcomes: list[object] = []
    with reader._idle_history_cancellation(lambda: True):
        copied_ctx = contextvars.copy_context()

        def run_other_thread() -> None:
            try:
                copied_ctx.run(reader._check_idle_cancelled)
                proj = copied_ctx.run(
                    lambda: reader.rederive_complete_message_projection(**inputs)
                )
                worker_outcomes.append(proj["messages"]["accepted"])
            except BaseException as exc:  # pragma: no cover
                worker_outcomes.append(exc)

        t = threading.Thread(target=run_other_thread)
        t.start()
        t.join(timeout=15)
        assert not t.is_alive()
        with pytest.raises(ValueError, match="^owner_stopping$"):
            reader._check_idle_cancelled()

    assert worker_outcomes == [baseline["messages"]["accepted"]]


def test_idle_history_cancellation_aborts_per_record_projection_and_clears_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Projection polls per record and aborts mid-loop without screening remaining records."""
    _apply_checkout_crlf_seams(monkeypatch)
    shared = tmp_path / "shared"
    (shared / "archive").mkdir(parents=True)
    active = shared / "events.jsonl"

    rows = [
        _raw(
            _event(
                i,
                f"build lane record payload number {i} for cancellation test",
                ts_utc=f"2026-01-01T00:01:{i:02d}.000000Z",
                task_id=f"task-cancel-{i}",
            )
        )
        + b"\n"
        for i in range(1, 25)
    ]
    seg0 = b"".join(rows[:12])
    act_bytes = b"".join(rows[12:])
    manifest = segment_chain.build_manifest([seg0])
    (shared / "archive" / f"{_sha(seg0)}.jsonl").write_bytes(seg0)
    (shared / "events.chain.json").write_bytes(segment_chain.dump_manifest(manifest))
    active.write_bytes(act_bytes)

    whole = seg0 + act_bytes
    token = chain_source.make_chain_generation_token(
        manifest["total_bytes"], manifest["head"]
    )
    cursor = bridge.BridgeCursor(len(whole), _file_id(active), token)
    inputs = _build_all_tasks_inputs(active, cursor, _sha(whole))

    screened_count = 0
    orig_classify = reader._classify_with_policy

    def counting_classify(*args, **kwargs):
        nonlocal screened_count
        screened_count += 1
        return orig_classify(*args, **kwargs)

    monkeypatch.setattr(reader, "_classify_with_policy", counting_classify)

    # Cancel right after 3 records are screened: records 4..24 must never be screened!
    with reader._idle_history_cancellation(lambda: screened_count >= 3):
        with pytest.raises(ValueError, match="^owner_stopping$") as exc_info:
            reader.rederive_complete_message_projection(**inputs)

    assert screened_count == 3
    assert exc_info.value.__context__ is None
    assert exc_info.value.__cause__ is None

    # After exiting the context, full derivation succeeds cleanly (all 24 records).
    screened_count = 0
    full_proj = reader.rederive_complete_message_projection(**inputs)
    assert screened_count == 24
    assert full_proj["messages"]["accepted"] == 24


def test_idle_history_cancellation_aborts_split_stream_scan_and_narrow_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Split stream read boundaries (absent._scan, multi-MiB read) and _narrow_row_index abort mid-pass."""
    _apply_checkout_crlf_seams(monkeypatch)
    shared = tmp_path / "shared"
    (shared / "archive").mkdir(parents=True)
    active = shared / "events.jsonl"

    # Build > 3.2 MiB across 2 sealed segments + active so absent._scan & large read()
    # cross multiple 1 MiB chunk boundaries.
    filler = "alpha beta gamma delta " * 90  # ~2 KiB safe message
    seg0_rows = [
        _raw(
            _event(
                i,
                f"seg0 item {i} {filler}",
                ts_utc="2026-01-01T00:01:00.000000Z",
                task_id="task-big-0",
            )
        )
        + b"\n"
        for i in range(600)
    ]
    seg1_rows = [
        _raw(
            _event(
                600 + i,
                f"seg1 item {i} {filler}",
                ts_utc="2026-01-01T00:01:10.000000Z",
                task_id="task-big-1",
            )
        )
        + b"\n"
        for i in range(600)
    ]
    act_rows = [
        _raw(
            _event(
                1200 + i,
                f"act item {i} {filler}",
                ts_utc="2026-01-01T00:01:20.000000Z",
                task_id="task-big-2",
            )
        )
        + b"\n"
        for i in range(400)
    ]
    seg0 = b"".join(seg0_rows)
    seg1 = b"".join(seg1_rows)
    act_bytes = b"".join(act_rows)
    whole = seg0 + seg1 + act_bytes
    assert len(whole) > 3 * 1024 * 1024

    manifest = segment_chain.build_manifest([seg0, seg1])
    (shared / "archive" / f"{_sha(seg0)}.jsonl").write_bytes(seg0)
    (shared / "archive" / f"{_sha(seg1)}.jsonl").write_bytes(seg1)
    (shared / "events.chain.json").write_bytes(segment_chain.dump_manifest(manifest))
    active.write_bytes(act_bytes)

    token = chain_source.make_chain_generation_token(
        manifest["total_bytes"], manifest["head"]
    )
    cursor = bridge.BridgeCursor(len(whole), _file_id(active), token)
    inputs = _build_all_tasks_inputs(active, cursor, _sha(whole))
    ctx = reader._inputs(inputs, complete_source=True)

    # 1. Cancel inside absent._scan at the 2nd 1 MiB chunk read boundary (0 records screened!).
    orig_read = chain_source.ChainByteStream.read
    chunk_reads = 0

    def tracked_read(self, size: int = -1) -> bytes:
        nonlocal chunk_reads
        chunk_reads += 1
        return orig_read(self, size)

    monkeypatch.setattr(chain_source.ChainByteStream, "read", tracked_read)
    monkeypatch.setattr(
        reader,
        "_classify_with_policy",
        lambda *a, **kw: pytest.fail("must abort in absent._scan before record screening"),
    )

    with reader._idle_history_cancellation(lambda: chunk_reads >= 1):
        with pytest.raises(ValueError, match="^owner_stopping$"):
            reader._projection(ctx, complete_records=True)
    assert chunk_reads == 1

    # 2. Cancel during single-call multi-MiB stream.read(cursor.offset) (sub-chunked at 1 MiB).
    chunk_reads = 0
    with reader._open_split(ctx) as stream:
        with reader._idle_history_cancellation(lambda: chunk_reads >= 2):
            with pytest.raises(ValueError, match="^owner_stopping$"):
                stream.read(len(whole))
    assert chunk_reads == 2

    # 3. Cancel mid-way through _narrow_row_index after 5 yielded rows (< 1600 total rows),
    #    and verify history/chain uses bounded block read() rather than unbuffered readline().
    monkeypatch.setattr(
        chain_source.ChainByteStream,
        "readline",
        lambda *a, **kw: pytest.fail("history _narrow_row_index must use bounded block read(), not readline()"),
    )
    orig_history_lines = reader._narrow_history_lines
    yielded_rows = 0

    def tracked_history_lines(stream, absent_mod, budget, total_bytes):
        nonlocal yielded_rows
        for item in orig_history_lines(stream, absent_mod, budget, total_bytes):
            yielded_rows += 1
            yield item

    monkeypatch.setattr(reader, "_narrow_history_lines", tracked_history_lines)
    chunk_reads = 0
    first_ref = _sha(_raw(json.loads(seg0_rows[0])))
    with reader._idle_history_cancellation(lambda: yielded_rows >= 5):
        with pytest.raises(ValueError, match="^owner_stopping$"):
            reader._narrow_row_index(ctx, {first_ref})
    assert yielded_rows == 5
    assert chunk_reads == 1


def test_narrow_row_index_history_bounded_blocks_equivalence_budget_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bounded block reads for history _narrow_row_index preserve exact offsets, digests, budget, and refusals."""
    _apply_checkout_crlf_seams(monkeypatch)
    shared = tmp_path / "shared"
    (shared / "archive").mkdir(parents=True)
    active = shared / "events.jsonl"

    # Build > 2.2 MiB across 2 sealed segments + active so rows straddle 1 MiB block boundaries.
    filler = "block boundary test payload " * 60
    seg0_rows = [
        _raw(
            _event(
                i,
                f"seg0-row-{i} {filler}",
                ts_utc="2026-01-01T00:01:00.000000Z",
                task_id="task-block-0",
            )
        )
        + b"\n"
        for i in range(700)
    ]
    seg1_rows = [
        _raw(
            _event(
                700 + i,
                f"seg1-row-{i} {filler}",
                ts_utc="2026-01-01T00:01:10.000000Z",
                task_id="task-block-1",
            )
        )
        + b"\n"
        for i in range(700)
    ]
    act_rows = [
        _raw(
            _event(
                1400 + i,
                f"act-row-{i} {filler}",
                ts_utc="2026-01-01T00:01:20.000000Z",
                task_id="task-block-2",
            )
        )
        + b"\n"
        for i in range(100)
    ]
    seg0 = b"".join(seg0_rows)
    seg1 = b"".join(seg1_rows)
    act_bytes = b"".join(act_rows)
    whole = seg0 + seg1 + act_bytes
    assert len(seg0) > reader._NARROW_HISTORY_BLOCK_BYTES

    manifest = segment_chain.build_manifest([seg0, seg1])
    (shared / "archive" / f"{_sha(seg0)}.jsonl").write_bytes(seg0)
    (shared / "archive" / f"{_sha(seg1)}.jsonl").write_bytes(seg1)
    (shared / "events.chain.json").write_bytes(segment_chain.dump_manifest(manifest))
    active.write_bytes(act_bytes)

    token = chain_source.make_chain_generation_token(
        manifest["total_bytes"], manifest["head"]
    )
    cursor = bridge.BridgeCursor(len(whole), _file_id(active), token)
    inputs = _build_all_tasks_inputs(active, cursor, _sha(whole))
    ctx = reader._inputs(inputs, complete_source=True)

    # Pick targets at offset 0, straddling >1 MiB in seg0, start of seg1, and last row of active.
    straddle_idx = 0
    acc = 0
    for idx, r in enumerate(seg0_rows):
        if acc < reader._NARROW_HISTORY_BLOCK_BYTES < acc + len(r):
            straddle_idx = idx
            break
        acc += len(r)
    assert straddle_idx > 0

    targets = [
        (0, seg0_rows[0]),
        (acc, seg0_rows[straddle_idx]),
        (len(seg0), seg1_rows[0]),
        (len(whole) - len(act_rows[-1]), act_rows[-1]),
    ]
    refs = {_sha(_raw(json.loads(raw))) for _, raw in targets}

    # Verify history path never calls readline() and charges exact budget.
    monkeypatch.setattr(
        chain_source.ChainByteStream,
        "readline",
        lambda *a, **kw: pytest.fail("history _narrow_row_index must not call readline()"),
    )
    read_sizes: list[int] = []
    orig_read = chain_source.ChainByteStream.read

    def tracked_read(self, size: int = -1) -> bytes:
        read_sizes.append(size)
        return orig_read(self, size)

    monkeypatch.setattr(chain_source.ChainByteStream, "read", tracked_read)
    from tools import wd_mind_absent_generation_prefix_readonly as absent

    # open_chain_source verifies prefix on open (1x), scan reads prefix (1x), close verifies (1x) = 3x
    budget = absent._SourceReadBudget(3 * len(whole))
    entries = reader._narrow_row_index(ctx, refs, source_budget=budget)
    assert budget._remaining == 0
    assert read_sizes and all(0 < sz <= reader._NARROW_HISTORY_BLOCK_BYTES for sz in read_sizes)
    assert set(entries) == refs
    for expected_offset, raw in targets:
        ref = _sha(_raw(json.loads(raw)))
        assert entries[ref] == {
            "offset": expected_offset,
            "length": len(raw),
            "raw_sha256": _sha(raw),
        }

    # Direct refusal & edge checks on _narrow_history_lines.
    import io

    # 1. Empty stream (total_bytes=0)
    assert list(reader._narrow_history_lines(io.BytesIO(b""), absent, None, 0)) == []

    # 2. Missing trailing LF at total_bytes -> ValueError('row_bounds')
    with pytest.raises(ValueError, match="^row_bounds$"):
        list(reader._narrow_history_lines(io.BytesIO(b'{"a":1}'), absent, None, 7))

    # 3. Truncated/short stream before total_bytes -> ValueError('row_bounds')
    with pytest.raises(ValueError, match="^row_bounds$"):
        list(reader._narrow_history_lines(io.BytesIO(b'{"a":1}\n'), absent, None, 20))

    # 4. Line exceeding _NARROW_MAX_ROW_BYTES -> ValueError('row_bounds')
    oversize = b"a" * (reader._NARROW_MAX_ROW_BYTES + 1) + b"\n"
    with pytest.raises(ValueError, match="^row_bounds$"):
        list(reader._narrow_history_lines(io.BytesIO(oversize), absent, None, len(oversize)))

    # 5. Exact _NARROW_MAX_ROW_BYTES line spanning multiple 1 MiB blocks succeeds
    exact_max = b"a" * (reader._NARROW_MAX_ROW_BYTES - 1) + b"\n"
    yielded = list(reader._narrow_history_lines(io.BytesIO(exact_max), absent, None, len(exact_max)))
    assert yielded == [exact_max]


def test_narrow_row_index_non_history_single_file_keeps_readline_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-history single-file _narrow_row_index remains on the original line=True readline path."""
    _apply_checkout_crlf_seams(monkeypatch)
    source = tmp_path / "events.jsonl"
    row0 = _raw(_event(0, "single-file row 0", ts_utc="2026-01-01T00:01:00.000000Z", task_id="task-single")) + b"\n"
    row1 = _raw(_event(1, "single-file row 1", ts_utc="2026-01-01T00:01:01.000000Z", task_id="task-single")) + b"\n"
    raw = row0 + row1
    source.write_bytes(raw)
    cursor = bridge.BridgeCursor(len(raw), _file_id(source), None)
    inputs = _build_all_tasks_inputs(source, cursor, _sha(raw))
    ctx = reader._inputs(inputs, complete_source=True)
    ref1 = _sha(_raw(json.loads(row1)))

    monkeypatch.setattr(
        reader,
        "_narrow_history_lines",
        lambda *a, **kw: pytest.fail("non-history single-file path must not call _narrow_history_lines"),
    )
    entries = reader._narrow_row_index(ctx, {ref1})
    assert entries == {ref1: {"offset": len(row0), "length": len(row1), "raw_sha256": _sha(row1)}}


# --- Synthetic bare-CR-pair & CR-whitespace rolling-chain regression tests ---


def _build_two_seg_chain_fixture(
    tmp_path: Path,
    seg0_bytes: bytes,
    seg1_bytes: bytes,
    active_bytes: bytes,
) -> tuple[Path, bridge.BridgeCursor, str]:
    """Stage a private two-segment rolling chain + active tail under tmp_path."""
    shared = tmp_path / "shared"
    archive = shared / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    manifest = segment_chain.build_manifest([seg0_bytes, seg1_bytes])
    (archive / f"{_sha(seg0_bytes)}.jsonl").write_bytes(seg0_bytes)
    (archive / f"{_sha(seg1_bytes)}.jsonl").write_bytes(seg1_bytes)
    (shared / "events.chain.json").write_bytes(segment_chain.dump_manifest(manifest))
    active = shared / "events.jsonl"
    active.write_bytes(active_bytes)
    whole = seg0_bytes + seg1_bytes + active_bytes
    token = chain_source.make_chain_generation_token(
        manifest["total_bytes"], manifest["head"]
    )
    cursor = bridge.BridgeCursor(len(whole), _file_id(active), token)
    return active, cursor, _sha(whole)


def test_rolling_chain_projection_preserves_cr_whitespace_and_unicode_separators_as_one_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legal JSON CR whitespace and Unicode separators in message stay one projected event."""
    _apply_checkout_crlf_seams(monkeypatch)
    ev0 = _event(
        1,
        "synthetic cr whitespace one\u0085two\u2028three\u2029four",
        ts_utc="2026-01-01T00:01:00.000000Z",
        task_id="task-cr-ws",
    )
    ev1 = _event(
        2,
        "synthetic archived plain second row",
        ts_utc="2026-01-01T00:02:00.000000Z",
        task_id="task-cr-ws",
    )
    ev2 = _event(
        3,
        "synthetic active tail third row",
        ts_utc="2026-01-01T00:03:00.000000Z",
        task_id="task-cr-ws",
    )
    # Legal JSON CR whitespace between tokens + CRLF line terminator (synthetic only).
    raw0 = _raw(ev0)
    seg0 = b"{\r" + raw0[1:-1] + b"\r}\r\n"
    seg1 = _raw(ev1) + b"\n"
    act = _raw(ev2) + b"\n"

    active, cursor, prefix_sha = _build_two_seg_chain_fixture(tmp_path, seg0, seg1, act)
    ctx = reader._inputs(
        _build_all_tasks_inputs(active, cursor, prefix_sha),
        complete_source=True,
    )
    projection = reader._projection(ctx, complete_records=True)
    records = projection["messages"]["records"]
    assert len(records) == 3
    assert [r["time_utc"] for r in records] == [
        "2026-01-01T00:01:00.000000Z",
        "2026-01-01T00:02:00.000000Z",
        "2026-01-01T00:03:00.000000Z",
    ]
    assert [r["provenance"]["source_event_ref"] for r in records] == [
        _sha(_raw(ev0)),
        _sha(_raw(ev1)),
        _sha(_raw(ev2)),
    ]
    assert reader.decode_text(records[0]["stored_text"]) == "synthetic cr whitespace one two three four"


@pytest.mark.parametrize("placement", ["sealed_segment", "active_tail"])
@pytest.mark.parametrize("broken", [False, True], ids=["valid_second", "malformed_second"])
def test_rolling_chain_projection_refuses_synthetic_bare_cr_two_object_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
    broken: bool,
) -> None:
    """Compare test_bridge_chain_gate_pin.py:212: Mind never splits arbitrary bare-CR pairs."""
    _apply_checkout_crlf_seams(monkeypatch)
    first = _event(
        10,
        "synthetic bare cr first\u0085two\u2028three\u2029four",
        ts_utc="2026-01-01T00:01:00.000000Z",
        task_id="task-bare-cr-pair",
    )
    second = _event(
        11,
        "synthetic bare cr second",
        ts_utc="2026-01-01T00:01:30.000000Z",
        task_id="task-bare-cr-pair",
    )
    plain = _event(
        12,
        "synthetic plain companion row",
        ts_utc="2026-01-01T00:02:00.000000Z",
        task_id="task-bare-cr-pair",
    )
    pair_bytes = (
        _raw(first)
        + b"\r"
        + (b"not-json" if broken else _raw(second))
        + b"\r\n"
    )
    plain_bytes = _raw(plain) + b"\n"
    # Segment metadata checks the first and last row before projection.
    # Place the pair inside the segment to exercise the content reader itself.
    before = _raw(dict(plain, seq=13, message="prefix control")) + b"\n"
    after = _raw(dict(plain, seq=14, message="suffix control")) + b"\n"
    if placement == "sealed_segment":
        seg0, seg1, act = before + pair_bytes + after, plain_bytes, after
    else:
        seg0, seg1, act = before, plain_bytes, pair_bytes

    active, cursor, prefix_sha = _build_two_seg_chain_fixture(tmp_path, seg0, seg1, act)
    ctx = reader._inputs(
        _build_all_tasks_inputs(active, cursor, prefix_sha),
        complete_source=True,
    )
    with pytest.raises(ValueError, match="^invalid_json$"):
        reader._projection(ctx, complete_records=True)


# --- B1 Negative control: altered bytes in a sealed CR-whitespace segment ---


@pytest.mark.parametrize(
    "tamper_kind",
    ["single_bit_flip", "valid_json_message_change"],
)
def test_rolling_chain_projection_refuses_altered_bytes_in_sealed_cr_segment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper_kind: str,
) -> None:
    """Negative control: mutating even 1 byte of a sealed segment fails closed."""
    _apply_checkout_crlf_seams(monkeypatch)
    ev0 = _event(
        20,
        "synthetic archived cr control row",
        ts_utc="2026-01-01T00:01:00.000000Z",
        task_id="task-cr-tamper",
    )
    ev1 = _event(
        21,
        "synthetic archived second row",
        ts_utc="2026-01-01T00:02:00.000000Z",
        task_id="task-cr-tamper",
    )
    ev2 = _event(
        22,
        "synthetic active third row",
        ts_utc="2026-01-01T00:03:00.000000Z",
        task_id="task-cr-tamper",
    )
    raw0 = _raw(ev0)
    seg0 = b"{\r" + raw0[1:-1] + b"\r}\r\n"
    seg1 = _raw(ev1) + b"\n"
    act = _raw(ev2) + b"\n"

    active, cursor, prefix_sha = _build_two_seg_chain_fixture(tmp_path, seg0, seg1, act)
    ctx = reader._inputs(
        _build_all_tasks_inputs(active, cursor, prefix_sha),
        complete_source=True,
    )
    # Positive control before tampering.
    assert len(reader._projection(ctx, complete_records=True)["messages"]["records"]) == 3

    seg0_path = active.parent / "archive" / f"{_sha(seg0)}.jsonl"
    if tamper_kind == "single_bit_flip":
        mutated = bytearray(seg0)
        mutated[0] ^= 0x01
        seg0_path.write_bytes(bytes(mutated))
    else:
        altered = dict(ev0, message="synthetic archived cr control roX")
        raw_alt = _raw(altered)
        seg0_alt = b"{\r" + raw_alt[1:-1] + b"\r}\r\n"
        assert len(seg0_alt) == len(seg0)
        seg0_path.write_bytes(seg0_alt)

    with pytest.raises((segment_chain.SegmentChainError, chain_source.ChainSourceError)):
        reader._projection(ctx, complete_records=True)


# --- P1: Actual Gate vs Mind on identical synthetic bare-CR pairs (distinct sealed bounds) ---


def _build_distinct_cr_pair_chain(
    tmp_path: Path,
    *,
    placement: str,
    second_raw: bytes,
) -> tuple[Path, bridge.BridgeCursor, str, str, list[dict], dict]:
    """Stage a 2-segment rolling chain with distinct first/last sealed bounds around a CR pair."""
    task_id = "task-distinct-cr-gate-mind"
    seg0_first = _event(
        30,
        "synthetic sealed seg0 distinct first row",
        ts_utc="2026-01-01T00:00:30.000000Z",
        task_id=task_id,
    )
    first = _event(
        31,
        "synthetic bare cr first\u0085two\u2028three\u2029four\rend",
        ts_utc="2026-01-01T00:01:00.000000Z",
        task_id=task_id,
    )
    seg0_last = _event(
        33,
        "synthetic sealed seg0 distinct last row",
        ts_utc="2026-01-01T00:02:00.000000Z",
        task_id=task_id,
    )
    seg1_row = _event(
        34,
        "synthetic sealed seg1 distinct row",
        ts_utc="2026-01-01T00:03:00.000000Z",
        task_id=task_id,
    )
    active_row = _event(
        35,
        "synthetic active tail distinct row",
        ts_utc="2026-01-01T00:04:00.000000Z",
        task_id=task_id,
    )
    pair_bytes = _raw(first) + b"\r" + second_raw + b"\r\n"
    if placement == "sealed_segment":
        seg0 = _raw(seg0_first) + b"\n" + pair_bytes + _raw(seg0_last) + b"\n"
        seg1 = _raw(seg1_row) + b"\n"
        act = _raw(active_row) + b"\n"
        prefix_events = [seg0_first, first]
        suffix_events = [seg0_last, seg1_row, active_row]
        expected_seg0_lf_rows = 3
    elif placement == "active_tail":
        seg0 = _raw(seg0_first) + b"\n" + _raw(seg0_last) + b"\n"
        seg1 = _raw(seg1_row) + b"\n"
        act = pair_bytes
        prefix_events = [seg0_first, seg0_last, seg1_row, first]
        suffix_events = []
        expected_seg0_lf_rows = 2
    else:
        raise ValueError(f"unexpected placement: {placement}")

    active, cursor, prefix_sha = _build_two_seg_chain_fixture(tmp_path, seg0, seg1, act)
    manifest = json.loads((active.parent / "events.chain.json").read_text(encoding="utf-8"))
    assert manifest["entries"][0]["first_ts_utc"] == seg0_first["ts_utc"]
    assert manifest["entries"][0]["last_ts_utc"] == seg0_last["ts_utc"]
    assert manifest["entries"][0]["first_ts_utc"] != manifest["entries"][0]["last_ts_utc"]
    assert manifest["entries"][0]["rows"] == expected_seg0_lf_rows
    pin = f"{cursor.generation}|{cursor.file_identity}|{cursor.offset}|{prefix_sha}"
    meta = {
        "task_id": task_id,
        "prefix_events": prefix_events,
        "suffix_events": suffix_events,
        "lf_lines": expected_seg0_lf_rows + 2,
    }
    return active, cursor, prefix_sha, pin, prefix_events, meta


@pytest.mark.parametrize("placement", ["sealed_segment", "active_tail"])
def test_gate_and_mind_distinguish_valid_bare_cr_pair_with_distinct_sealed_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
) -> None:
    """On identical synthetic bytes, current gate retains both CR-pair events; Mind refuses.

    Distinguishes current behavior from desired contract without asserting that gate
    and Mind must enforce identical parsing policies.
    """
    from tools import check_bridge_changes_requested as veto
    from tools import check_rco_pass_present as approval

    _apply_checkout_crlf_seams(monkeypatch)
    task_id = "task-distinct-cr-gate-mind"
    second = _event(
        32,
        "synthetic bare cr second veto",
        ts_utc="2026-01-01T00:01:30.000000Z",
        task_id=task_id,
        event_type="decision",
        agent="claude-rco-1",
    )
    second["status"] = "changes_requested"
    second["payload"] = {"exact_head": "a" * 40}

    active, cursor, prefix_sha, pin, prefix_events, meta = _build_distinct_cr_pair_chain(
        tmp_path,
        placement=placement,
        second_raw=_raw(second),
    )
    expected_gate_events = [*prefix_events, second, *meta["suffix_events"]]
    assert len(expected_gate_events) == meta["lf_lines"] + 1

    # 1. Actual review gate on identical synthetic bytes: retains both events & sees veto.
    monkeypatch.setenv("WD_BRIDGE_EXPECTED_HISTORY", pin)
    for gate_reader in (veto._read_events, approval._read_events):
        events = gate_reader(active)
        assert len(events) == len(expected_gate_events)
        assert events == expected_gate_events
        verdict = veto.check_bridge_clear_to_merge(
            events=events,
            task_id=task_id,
            merging_agent="codex-lead-1",
            identity_registry=ROSTER,
        )
        assert verdict["clear_to_merge"] is False

    # 2. Actual Mind projection on identical synthetic bytes: currently refuses invalid_json.
    ctx = reader._inputs(
        _build_all_tasks_inputs(active, cursor, prefix_sha),
        complete_source=True,
    )
    with pytest.raises(ValueError, match="^invalid_json$"):
        reader._projection(ctx, complete_records=True)


# --- B1: Bad second event in bare-CR pair on identical bytes (Actual Gate vs Mind) ---


@pytest.mark.parametrize("placement", ["sealed_segment", "active_tail"])
@pytest.mark.parametrize(
    "bad_second,second_raw,gate_pattern",
    [
        ("malformed_json", b"not-json", r"invalid JSON in bridge events at line {line}:"),
        (
            "truncated_json",
            b'{"agent":"claude-rco-1"',
            r"invalid JSON in bridge events at line {line}:",
        ),
        (
            "non_object_array",
            b'["not-an-object"]',
            r"invalid bridge event at line {line}: event must be a JSON object",
        ),
    ],
)
def test_gate_and_mind_refuse_bad_second_event_in_bare_cr_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
    bad_second: str,
    second_raw: bytes,
    gate_pattern: str,
) -> None:
    """Both actual gate and Mind fail closed on a bad second event, with distinct reasons."""
    from tools import check_bridge_changes_requested as veto
    from tools import check_rco_pass_present as approval

    _apply_checkout_crlf_seams(monkeypatch)
    active, cursor, prefix_sha, pin, _, _ = _build_distinct_cr_pair_chain(
        tmp_path,
        placement=placement,
        second_raw=second_raw,
    )
    expected_line = 3 if placement == "sealed_segment" else 5
    pattern = gate_pattern.format(line=expected_line)

    # 1. Actual gate fails closed on the bad second record at the exact split line number.
    monkeypatch.setenv("WD_BRIDGE_EXPECTED_HISTORY", pin)
    for gate_reader in (veto._read_events, approval._read_events):
        with pytest.raises(ValueError, match=pattern):
            gate_reader(active)

    # 2. Actual Mind fails closed on the unsplit LF line with invalid_json.
    ctx = reader._inputs(
        _build_all_tasks_inputs(active, cursor, prefix_sha),
        complete_source=True,
    )
    with pytest.raises(ValueError, match="^invalid_json$"):
        reader._projection(ctx, complete_records=True)


def _historical_cr_line() -> bytes:
    """Use only the committed regression vector, never a runtime log."""
    import base64

    source = (ROOT / ".agent-bridge/bin/Test-BridgeSpoolReplaySmoke.ps1").read_text(
        encoding="utf-8-sig"
    )
    block = source.split("$bareCrPhysicalBase64 = @'", 1)[1].split("'@", 1)[0]
    line = base64.b64decode(block).rstrip(b"\r\n") + b"\r\n"
    assert _sha(line) == "207a8e5cba836e2e3e63b777b537b18d397bc58f01613d2034fa7b899395c0bd"
    return line


def test_pinned_history_line_keeps_both_references_at_one_physical_offset(tmp_path, monkeypatch):
    _apply_checkout_crlf_seams(monkeypatch)
    line = _historical_cr_line()
    pair = [json.loads(part) for part in line[:-2].split(b"\r")]
    refs = [_sha(_raw(item)) for item in pair]
    assert len(set(refs)) == 2
    before, after = b'{"a":1}\n', b'{"a":2}\n'
    path, cursor, digest = _build_two_seg_chain_fixture(
        tmp_path, before + line + after, b'{"a":3}\n', b'{"a":4}\n'
    )
    ctx = reader._inputs(_build_all_tasks_inputs(path, cursor, digest), complete_source=True)
    projection = reader._projection(ctx, complete_records=True)
    assert projection["messages"]["records"] == []
    entries = reader._narrow_row_index(ctx, set(refs))
    for ref, event in zip(refs, pair):
        assert entries[ref] == {"offset": len(before), "length": len(line), "raw_sha256": _sha(line)}
        assert reader._history_event_for_ref(line, False, ref) == event
    with pytest.raises(ValueError, match="event_ref"):
        reader._history_event_for_ref(line, False, "0" * 64)


@pytest.mark.parametrize("change", ["duplicate", "changed", "different_terminator"])
def test_historical_pair_does_not_authorize_another_line(tmp_path, monkeypatch, change):
    _apply_checkout_crlf_seams(monkeypatch)
    line = _historical_cr_line()
    other = {"duplicate": line, "changed": b" " + line, "different_terminator": line[:-2] + b"\n"}[change]
    path, cursor, digest = _build_two_seg_chain_fixture(
        tmp_path, b'{"a":1}\n' + line + b'{"a":2}\n', b'{"a":3}\n', other
    )
    ctx = reader._inputs(_build_all_tasks_inputs(path, cursor, digest), complete_source=True)
    reason = "duplicate_history_pair" if change == "duplicate" else "invalid_json"
    with pytest.raises(ValueError, match=reason):
        reader._projection(ctx, complete_records=True)
    with pytest.raises(ValueError, match=reason):
        reader._narrow_row_index(ctx, set())


@pytest.mark.parametrize("placement", ["first", "last", "only"])
def test_sealed_end_refuses_historical_cr_line(placement: str) -> None:
    """Pinned line on a sealed end is refused by the existing manifest builder.

    No sealer or parser change. only is one LF row, so the first and last
    slices are the same bytes.
    """
    line = _historical_cr_line()
    assert line.count(b"\n") == 1 and line.endswith(b"\r\n")
    ordinary = b'{"a":1}\n'
    if placement == "first":
        data = line + ordinary
    elif placement == "last":
        data = ordinary + line
    elif placement == "only":
        data = line
    else:
        raise AssertionError(placement)
    with pytest.raises(
        segment_chain.SegmentChainError, match="segment row is not valid JSON"
    ):
        segment_chain.describe_segment(data)
    with pytest.raises(
        segment_chain.SegmentChainError, match="segment row is not valid JSON"
    ):
        segment_chain.build_manifest([data])
