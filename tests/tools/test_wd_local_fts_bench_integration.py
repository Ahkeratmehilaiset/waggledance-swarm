"""Join the checked-out local-query CLI to the checked-out offline bench.

The test imports the modules in this tree. It does not read Git history, a
commit id, or a blob pin, so a fresh archive without .git can run it.
Nothing here reads a live log, starts a service, or spends a paid call.
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import wd_bridge_mind_session as session  # noqa: E402
from tools import wd_mind_filtered_direct as direct  # noqa: E402
from tools import wd_mind_fts_bench_offline as bench  # noqa: E402

_FLAG = "--mind-local-fts-query"
_WORKERS = ("gemini-build-1", "grok-build-1")


def _uuids() -> dict[str, str]:
    lanes = (*session.lane_reader.LANES, *_WORKERS)
    return {lane: f"00000000-0000-4000-8000-{index + 1:012x}" for index, lane in enumerate(lanes)}


def _run(argv: list[str]) -> tuple[int, dict]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = session.main(argv)
    raw = stdout.getvalue() if code == 0 else stderr.getvalue()
    return code, json.loads(raw)


def _argv(corpus, files: dict[str, tuple[Path, bytes]], case, mode: str) -> list[str]:
    policy_file, policy_raw = files["policy"]
    fleet_file, fleet_raw = files["fleet"]
    worker_file, worker_raw = files["workers"]
    quarantine_file, quarantine_raw = files["quarantine"]
    values = {
        "--mode": mode,
        "--source": str(corpus.source_path),
        "--source-identity": corpus.anchor.source_identity,
        "--generation": corpus.anchor.generation,
        "--boundary-offset": str(corpus.anchor.boundary_offset),
        "--boundary-sha256": corpus.anchor.boundary_sha256,
        "--content-policy": str(policy_file),
        "--content-policy-sha256": hashlib.sha256(policy_raw).hexdigest(),
        "--fleet": str(fleet_file),
        "--fleet-sha256": hashlib.sha256(fleet_raw).hexdigest(),
        "--worker-lanes": str(worker_file),
        "--worker-lanes-sha256": hashlib.sha256(worker_raw).hexdigest(),
        "--quarantine": str(quarantine_file),
        "--quarantine-sha256": hashlib.sha256(quarantine_raw).hexdigest(),
        "--reader-scope": case.reader_scope,
        "--reference-time-utc": corpus.reference_time_utc,
        "--query": case.query,
    }
    if mode == "fts":
        values["--index-dir"] = str(corpus.index_dir)
    argv = [_FLAG]
    for key, value in values.items():
        argv.extend((key, value))
    return argv


def test_checked_out_cli_matches_bench_for_every_builder(tmp_path: Path, monkeypatch) -> None:
    uuids = _uuids()
    corpus = bench.build_synthetic_corpus(tmp_path / "corpus", filler_rows=0, seed=bench.DEFAULT_SEED)
    document = {
        "schema": direct.SCHEMA_CONTENT_POLICY_V3,
        "lanes": sorted(direct.BUILDER_SOURCE_ALLOWLIST),
        "types": sorted(direct.ALLOWED_EVENT_TYPES),
        "task_scope": direct.CONTENT_POLICY_V3_TASK_SCOPE,
        "removed_source_refs": sorted(corpus.policy.removed_source_refs),
        "max_message_chars": direct.MAX_MESSAGE_CHARS,
        "max_chunk_chars": direct.CONTENT_POLICY_V3_MAX_CHUNK_CHARS,
    }
    policy_raw = json.dumps(document, separators=(",", ":")).encode("utf-8")
    quarantine_raw = json.dumps({
        "schema": session._LOCAL_FTS_QUARANTINE_SCHEMA,
        "quarantined_task_ids": [bench.QUARANTINED_TASK_ID],
        "quarantined_event_refs": [],
    }, separators=(",", ":")).encode("utf-8")
    cli_policy = direct.filtered_direct_policy_from_content_v3(
        policy_raw,
        reader_permissions=dict(direct.build_default_five_builder_policy().reader_permissions),
        quarantined_task_ids=[bench.QUARANTINED_TASK_ID],
        quarantined_event_refs=[],
    )
    assert cli_policy.policy_sha256() == corpus.policy.policy_sha256()
    fleet = {
        "lanes": [{"agent": lane, "agent_uuid": uuids[lane]}
                  for lane in session.lane_reader.LANES if lane != "codex-tools-1"],
        "tools_supervisor": {"agent": "codex-tools-1", "agent_uuid": uuids["codex-tools-1"]},
    }
    fleet_raw = json.dumps(fleet, separators=(",", ":")).encode("utf-8")
    worker_raw = json.dumps({
        "schema": "wd.worker-lanes.v1",
        "enabled": True,
        "lanes": [{"agent": lane, "agent_uuid": uuids[lane], "role": "worker",
                   "capabilities": ["mind_read"]} for lane in _WORKERS],
    }, separators=(",", ":")).encode("utf-8")
    files = {
        "policy": (tmp_path / "content-policy-v3.json", policy_raw),
        "fleet": (tmp_path / "fleet.json", fleet_raw),
        "workers": (tmp_path / "worker-lanes.json", worker_raw),
        "quarantine": (tmp_path / "quarantine.json", quarantine_raw),
    }
    for path, raw in files.values():
        path.write_bytes(raw)
    monkeypatch.setenv("WD_MIND_READ_ENABLED", "1")
    monkeypatch.setenv("WD_MIND_LOCAL_FTS_ENABLED", "1")

    seen_builders: set[str] = set()
    negative_cases = 0
    for case in bench.default_bench_cases():
        report = bench.evaluate_bench_case(corpus, case, iterations=1)
        assert report["parity_ok"] is True and report["accuracy_ok"] is True
        monkeypatch.setenv("AGENT_BRIDGE_AGENT", case.reader_lane)
        monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", uuids[case.reader_lane])
        shown = {}
        for mode in ("direct", "fts"):
            code, body = _run(_argv(corpus, files, case, mode))
            assert code == 0 and body["authority"] == "none" and body["raw_fallback_used"] is False
            shown[mode] = body
        assert shown["direct"]["status"] == shown["fts"]["status"] == report["direct_status"]
        direct_offsets = [hit["source_offset"] for hit in shown["direct"]["results"]]
        fts_offsets = [hit["source_offset"] for hit in shown["fts"]["results"]]
        assert direct_offsets == fts_offsets
        assert len(direct_offsets) == report["direct_hit_count"] == report["fts_hit_count"]
        if case.expected_status == "NOT_FOUND":
            negative_cases += 1
            assert shown["direct"]["status"] == "NOT_FOUND" and shown["fts"]["status"] == "NOT_FOUND"
        if case.reader_lane in direct.BUILDER_SOURCE_ALLOWLIST:
            seen_builders.add(case.reader_lane)
            library = direct.search_filtered_direct(
                source_path=corpus.source_path,
                anchor=corpus.anchor,
                policy=corpus.policy,
                reader_lane=case.reader_lane,
                reader_scope=case.reader_scope,
                query=case.query,
                reference_time_utc=corpus.reference_time_utc,
            )
            assert [hit["source_offset"] for hit in library["results"]] == direct_offsets
    assert seen_builders == set(direct.BUILDER_SOURCE_ALLOWLIST)
    assert len(seen_builders) == 5
    assert negative_cases > 0
