# SPDX-License-Identifier: BUSL-1.1
"""Focused offline synthetic verification of selected-row Mind IPC with rolling-segment chain modules.

Exercises packaged optional paired chain module pinning (bridge_segment_chain + bridge_chain_source),
partial-chain-file rejection in both bundle and runtime shared/ trees, legacy bundle compatibility,
read-budget accounting, and end-to-end selected-row candidate verification across sealed segments
and active events.jsonl without opening the live Bridge or starting native model workers.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import bridge_chain_source as chain_source  # noqa: E402
from tools import bridge_segment_chain as segment_chain  # noqa: E402
from tools import wd_bridge_mind_session as session  # noqa: E402
from tools import wd_mind_content_query_readonly as reader  # noqa: E402
from waggledance.core import bridge_log_reader as bridge  # noqa: E402

LANES = ("claude-rco-1", "claude-rco-2", "codex-lead-1", "fable-5")
ALL_LANES = (*LANES, "codex-tools-1")
ROSTER = {
    lane: f"00000000-0000-4000-8000-{idx:012d}"
    for idx, lane in enumerate(ALL_LANES, 1)
}
SCRUB_PREFIXES = ("AGENT_BRIDGE_", "WD_AGENT_", "WD_BRIDGE_", "WD_REBOOT_", "WD_MIND_")

BASE_BUNDLE_CODE = (
    "tools/__init__.py",
    "tools/wd_bridge_mind_session.py",
    "tools/bridge_compact_view.py",
    "tools/wd_bridge_mind_lane_read.py",
    "tools/wd_bridge_mind.py",
    "tools/wd_mind_content_query_readonly.py",
    "tools/wd_mind_content_prefix_readonly.py",
    "tools/wd_mind_content_snapshot_package.py",
    "tools/wd_mind_full_runtime.py",
    "tools/wd_mind_retained_query.py",
    "tools/wd_mind_runtime_process.py",
    "tools/wd_mind_absent_generation_prefix_readonly.py",
    "tools/wd_mind_startup_content.py",
    "waggledance/__init__.py",
    "waggledance/core/__init__.py",
    "waggledance/core/bridge_log_reader.py",
)


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lf_repo_bytes(relative: str) -> bytes:
    raw = (ROOT / relative).read_bytes()
    return raw.replace(b"\r\n", b"\n")


def _scrubbed_env() -> dict[str, str]:
    env = {
        key: val
        for key, val in os.environ.items()
        if not key.upper().startswith(SCRUB_PREFIXES)
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _file_identity(path: Path) -> str:
    with bridge._open_log(path) as stream:
        return bridge._file_identity(stream)


def _make_event_line(
    seq: int,
    message: str,
    *,
    ts_utc: str,
    task_id: str = "synthetic-chain-task",
    agent: str = "codex-lead-1",
    recipient: str = "codex-tools-1",
) -> tuple[dict, bytes]:
    event = {
        "agent": agent,
        "agent_uuid": ROSTER[agent],
        "type": "message",
        "status": "in_progress",
        "task_id": task_id,
        "ts_utc": ts_utc,
        "to": recipient,
        "message": message,
        "seq": seq,
    }
    return event, _canonical(event) + b"\n"


def _candidate_for_row(event: dict, line: bytes, global_offset: int, chunk_index: int = 0) -> dict:
    source_ref = _sha(_canonical(event))
    policy_doc = {
        "schema": "wd.mind-content-policy.v3",
        "lanes": ["codex-lead-1", "codex-tools-1", "fable-5"],
        "types": ["message", "done", "decision"],
        "task_scope": "all_tasks",
        "removed_source_refs": [],
        "max_message_chars": 4096,
        "max_chunk_chars": 300,
    }
    policy = reader._message_policy(policy_doc, None, ROSTER)
    id_policy_bytes = _canonical({"schema": "wd.mind-identifier-policy.v2", "identifiers": []})
    key = b"0" * 32
    private = reader._load_identifier_policy(
        id_policy_bytes,
        key,
        reader.hmac.new(key, id_policy_bytes, hashlib.sha256).hexdigest(),
        allow_empty_v2=True,
    )
    fields = reader._fields(event, policy, ROSTER)
    assert isinstance(fields, dict)
    verdict, screened = reader._classify_with_policy(
        event["message"], policy["max_message_chars"], private
    )
    assert verdict == "KEEP"
    chunks = reader.chunk(screened, policy["max_chunk_chars"])
    record = reader._record(source_ref, fields, chunks, chunk_index)
    return {
        "ref_sha256": _sha(record["provenance"]["event_ref"].encode("utf-8")),
        "doc_id_sha256": _sha(record["record_id"].encode("utf-8")),
        "source_event_sha256": source_ref,
        "source_offset": global_offset,
        "source_length": len(line),
        "chunk_index": chunk_index,
    }


def _build_two_segment_chain_runtime(runtime_root: Path) -> dict:
    shared = runtime_root / "shared"
    archive = shared / "archive"
    archive.mkdir(parents=True, exist_ok=True)

    ev0, line0 = _make_event_line(
        1,
        "segment zero architectural milestone ready",
        ts_utc="2026-01-01T00:01:00.000000Z",
    )
    ev1, line1 = _make_event_line(
        2,
        "segment one replayed out of order delivery",
        ts_utc="2026-01-01T00:00:30.000000Z",
        agent="fable-5",
    )
    ev2, line2 = _make_event_line(
        3,
        "active tail verified latest build summary",
        ts_utc="2026-01-01T00:02:00.000000Z",
    )
    trailing = b'{"uncommitted_tail":true}\n'

    (archive / f"{_sha(line0)}.jsonl").write_bytes(line0)
    (archive / f"{_sha(line1)}.jsonl").write_bytes(line1)

    chain_manifest = segment_chain.build_manifest([line0, line1])
    (shared / "events.chain.json").write_bytes(segment_chain.dump_manifest(chain_manifest))

    active = shared / "events.jsonl"
    active.write_bytes(line2 + trailing)

    prefix_bytes = line0 + line1 + line2
    sealed_bytes = len(line0) + len(line1)
    token = chain_source.make_chain_generation_token(sealed_bytes, chain_manifest["head"])
    cursor = bridge.BridgeCursor(len(prefix_bytes), _file_identity(active), token)

    candidates = [
        _candidate_for_row(ev0, line0, 0),
        _candidate_for_row(ev1, line1, len(line0)),
        _candidate_for_row(ev2, line2, len(line0) + len(line1)),
    ]
    return {
        "shared": shared,
        "archive": archive,
        "active": active,
        "chain_manifest": chain_manifest,
        "segments": (line0, line1),
        "active_prefix": line2,
        "prefix_bytes": prefix_bytes,
        "prefix_sha256": _sha(prefix_bytes),
        "sealed_bytes": sealed_bytes,
        "cursor": cursor,
        "candidates": candidates,
        "events": (ev0, ev1, ev2),
    }


def _stage_synthetic_bundle(
    base_dir: Path,
    runtime_root: Path,
    *,
    include_chain_segment: bool = True,
    include_chain_source: bool = True,
    include_legacy_history: bool = False,
    uppercase_pins: bool = True,
    history_descriptor: dict | None = None,
) -> dict:
    bundle = base_dir / "bundle"
    bootstrap = bundle / "tools-bootstrap"
    files: dict[str, str] = {}

    def put(relative: str, data: bytes, *, in_manifest: bool = True) -> Path:
        dest = bundle.joinpath(*relative.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if in_manifest:
            digest = _sha(data)
            files[relative] = digest.upper() if uppercase_pins else digest
        return dest

    code_list = list(BASE_BUNDLE_CODE)
    if include_legacy_history:
        code_list.append("tools/wd_mind_history_prefix_readonly.py")
    if include_chain_segment:
        code_list.append("tools/bridge_segment_chain.py")
    if include_chain_source:
        code_list.append("tools/bridge_chain_source.py")

    for rel in code_list:
        put("tools-bootstrap/" + rel, _lf_repo_bytes(rel))

    fleet = {
        "schema_version": 2,
        "runtime_root": str(runtime_root),
        "lanes": [{"agent": lane, "agent_uuid": ROSTER[lane]} for lane in LANES],
        "tools_supervisor": {
            "agent": "codex-tools-1",
            "agent_uuid": ROSTER["codex-tools-1"],
        },
    }
    message_policy = {
        "schema": "wd.mind-content-policy.v3",
        "lanes": ["codex-lead-1", "codex-tools-1", "fable-5"],
        "types": ["message", "done", "decision"],
        "task_scope": "all_tasks",
        "removed_source_refs": [],
        "max_message_chars": 4096,
        "max_chunk_chars": 300,
    }
    identifier_policy_bytes = _canonical(
        {"schema": "wd.mind-identifier-policy.v2", "identifiers": []}
    )
    identifier_policy_sha = _sha(identifier_policy_bytes)
    approval_sha = "c" * 64
    approval_doc = {
        "schema": "wd.mind-identifier-policy-approval.v1",
        "identifier_policy_sha256": identifier_policy_sha,
        "approval_reference_sha256": approval_sha,
    }

    put("wd-fleet.json", _canonical(fleet))
    put("wd-mind-message-policy.json", _canonical(message_policy))
    put("wd-mind-identifier-policy-approval.json", _canonical(approval_doc))
    if history_descriptor is not None:
        put("wd-mind-history-prefix.json", _canonical(history_descriptor))

    manifest_bytes = _canonical(
        {"schema_version": 1, "source_commit": "a" * 40, "files": files}
    )
    (bundle / "deployment-manifest.json").write_bytes(manifest_bytes)
    return {
        "bundle": bundle,
        "bootstrap": bootstrap,
        "files": files,
        "manifest_sha256": _sha(manifest_bytes),
        "identifier_policy_bytes": identifier_policy_bytes,
        "identifier_policy_sha256": identifier_policy_sha,
        "approval_reference_sha256": approval_sha,
    }


def _rewrite_manifest(bundle: Path, files: dict[str, object]) -> str:
    manifest_bytes = _canonical(
        {"schema_version": 1, "source_commit": "a" * 40, "files": files}
    )
    (bundle / "deployment-manifest.json").write_bytes(manifest_bytes)
    return _sha(manifest_bytes)


def _run_bundle_python(bootstrap: Path, code: str, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", code, str(bootstrap), *extra_args],
        cwd=bootstrap.parent,
        env=_scrubbed_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_packaged_chain_selected_row_ipc_end_to_end_across_segments(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"
    chain_case = _build_two_segment_chain_runtime(runtime_root)
    cursor = chain_case["cursor"]
    descriptor = {
        "schema": "wd.mind-history-prefix.v1",
        "offset": cursor.offset,
        "generation": cursor.generation,
        "file_identity": cursor.file_identity,
        "prefix_sha256": chain_case["prefix_sha256"],
    }
    staged = _stage_synthetic_bundle(
        tmp_path,
        runtime_root,
        include_chain_segment=True,
        include_chain_source=True,
        include_legacy_history=False,
        uppercase_pins=True,
        history_descriptor=descriptor,
    )
    policy_path = tmp_path / "id-policy.json"
    policy_path.write_bytes(staged["identifier_policy_bytes"])
    question_path = tmp_path / "question.txt"
    question_path.write_text("what changed across segments\n", encoding="utf-8")

    row_read_bytes = sum(
        item["source_length"] + int(item["source_offset"] > 0)
        for item in chain_case["candidates"]
    )
    exact_budget = 10 * max(cursor.offset, chain_case["sealed_bytes"]) + 2 * row_read_bytes

    payload_path = tmp_path / "case.json"
    payload_path.write_text(
        json.dumps(
            {
                "bundle_root": str(staged["bundle"]),
                "manifest_sha256": staged["manifest_sha256"],
                "policy_path": str(policy_path),
                "policy_sha256": staged["identifier_policy_sha256"],
                "approval_sha256": staged["approval_reference_sha256"],
                "question_path": str(question_path),
                "candidates": chain_case["candidates"],
                "exact_budget": exact_budget,
            }
        ),
        encoding="utf-8",
    )

    script = """
import io, json, pathlib, sys, time
sys.path.insert(0, sys.argv[1])
case = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
from tools import wd_bridge_mind_session as session
from tools import wd_mind_content_query_readonly as content

policy_bytes = pathlib.Path(case["policy_path"]).read_bytes()

# 1. Exact budget resolves all 3 candidates across seg0, seg1, and active events.jsonl.
resolver = session.create_selected_row_resolver(
    enabled=True,
    bundle_root=case["bundle_root"],
    expected_manifest_sha256=case["manifest_sha256"],
    identifier_policy_bytes=policy_bytes,
    expected_identifier_policy_sha256=case["policy_sha256"],
    expected_approval_reference_sha256=case["approval_sha256"],
    source_read_limit=case["exact_budget"],
)
assert "tools.wd_mind_history_prefix_readonly" not in sys.modules
assert "tools.bridge_segment_chain" in sys.modules
assert "tools.bridge_chain_source" in sys.modules

nonce = "1" * 64
frame = {
    "schema": "wd.mind-pipe-candidates.v2",
    "nonce": nonce,
    "lane": "claude-rco-1",
    "scope": "shared",
    "status": "CANDIDATES",
    "candidates": case["candidates"],
}
res = resolver.resolve(
    ipc_bytes=content._canonical(frame),
    expected_nonce=nonce,
    lane="claude-rco-1",
    scope="shared",
    deadline_monotonic=time.monotonic() + 60,
)
assert res["schema"] == "wd.mind-flat-verified-session.v1"
assert res["authority"] == "none"
assert res["sender_authentication"] == "UNKNOWN"
assert [r["source_event_sha256"] for r in res["results"]] == [
    c["source_event_sha256"] for c in case["candidates"]
]
assert [r["source_agent"] for r in res["results"]] == [
    "codex-lead-1", "fable-5", "codex-lead-1"
]
assert resolver._source_budget._remaining == 0

# Second resolve on exhausted budget must refuse and close resolver.
try:
    resolver.resolve(
        ipc_bytes=content._canonical(frame),
        expected_nonce=nonce,
        lane="claude-rco-1",
        scope="shared",
        deadline_monotonic=time.monotonic() + 60,
    )
except session.MindContentSessionRefused:
    assert resolver._closed
else:
    raise AssertionError("exhausted budget accepted")

# 2. One byte short of exact_budget fails closed during resolve().
short_resolver = session.create_selected_row_resolver(
    enabled=True,
    bundle_root=case["bundle_root"],
    expected_manifest_sha256=case["manifest_sha256"],
    identifier_policy_bytes=policy_bytes,
    expected_identifier_policy_sha256=case["policy_sha256"],
    expected_approval_reference_sha256=case["approval_sha256"],
    source_read_limit=case["exact_budget"] - 1,
)
try:
    short_resolver.resolve(
        ipc_bytes=content._canonical(frame),
        expected_nonce=nonce,
        lane="claude-rco-1",
        scope="shared",
        deadline_monotonic=time.monotonic() + 60,
    )
except session.MindContentSessionRefused:
    assert short_resolver._closed
else:
    raise AssertionError("short budget accepted")

# 3. End-to-end _local_candidate_entry (--mind-local-candidate-read & --mind-local-candidate-ask).
from tools import wd_mind_runtime_process as process
seen_requests = []
class SyntheticQuery:
    def __init__(self, request):
        self.request = request
    def start(self):
        pass
    def wait(self, *, timeout):
        reply_frame = dict(
            frame,
            nonce=self.request["nonce"],
            lane=self.request["lane"],
            scope=self.request["scope"],
        )
        return {
            "status": "CANDIDATES",
            "authority": "none",
            "sender_authentication": "UNKNOWN",
            "source_verification": "UNVERIFIED",
            "candidate_frame": content._canonical(reply_frame),
        }
    def status(self):
        return {"state": "STOPPED"}

process.create_local_candidate_query = lambda *, enabled, pipe_name, request: (
    seen_requests.append(request) or SyntheticQuery(request)
)

for mode in ("--mind-local-candidate-read", "--mind-local-candidate-ask"):
    argv = [
        mode,
        "--policy-path", case["policy_path"],
        "--policy-sha256", case["policy_sha256"],
        "--approval-reference-sha256", case["approval_sha256"],
        "--lane", "claude-rco-1",
        "--timeout-seconds", "15",
    ]
    if mode == "--mind-local-candidate-ask":
        argv.extend(["--question-path", case["question_path"]])
    out, err = io.BytesIO(), io.BytesIO()
    rc = session._local_candidate_entry(
        argv, out, err, case["bundle_root"], case["manifest_sha256"]
    )
    assert rc == 0, err.getvalue()
    assert err.getvalue() == b""
    decoded = json.loads(out.getvalue().decode("ascii"))
    assert len(decoded["results"]) == 3

assert seen_requests[0]["query_id"] == "startup_work_overview"
assert seen_requests[1]["query_id"] == process.FREE_TEXT_QUERY_ID
assert seen_requests[1]["query"] == "what changed across segments"
print("PASS")
"""
    proc = _run_bundle_python(staged["bootstrap"], script, str(payload_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip() == "PASS"


@pytest.mark.parametrize(
    "fault",
    [
        "only_segment_packaged",
        "only_source_packaged",
        "manifest_omits_source_with_both_on_disk",
        "manifest_omits_segment_with_both_on_disk",
        "unpinned_segment_on_disk",
        "unpinned_source_on_disk",
        "unpinned_both_on_disk",
        "missing_segment_on_disk",
        "missing_source_on_disk",
        "segment_wrong_version_pin",
        "source_wrong_version_pin",
        "segment_tampered_after_manifest",
        "source_tampered_after_manifest",
        "non_hex_chain_pin",
        "chain_descriptor_without_chain_modules",
        "explicit_chain_cursor_without_chain_modules",
    ],
)
def test_selected_ipc_rejects_partial_or_mispinned_chain_files_before_execution(
    tmp_path: Path, fault: str
) -> None:
    runtime_root = tmp_path / "runtime"
    chain_case = _build_two_segment_chain_runtime(runtime_root)
    cursor = chain_case["cursor"]
    descriptor = (
        {
            "schema": "wd.mind-history-prefix.v1",
            "offset": cursor.offset,
            "generation": cursor.generation,
            "file_identity": cursor.file_identity,
            "prefix_sha256": chain_case["prefix_sha256"],
        }
        if fault == "chain_descriptor_without_chain_modules"
        else None
    )

    inc_seg = fault not in (
        "only_source_packaged",
        "unpinned_segment_on_disk",
        "unpinned_source_on_disk",
        "unpinned_both_on_disk",
        "chain_descriptor_without_chain_modules",
        "explicit_chain_cursor_without_chain_modules",
    )
    inc_src = fault not in (
        "only_segment_packaged",
        "unpinned_segment_on_disk",
        "unpinned_source_on_disk",
        "unpinned_both_on_disk",
        "chain_descriptor_without_chain_modules",
        "explicit_chain_cursor_without_chain_modules",
    )

    staged = _stage_synthetic_bundle(
        tmp_path,
        runtime_root,
        include_chain_segment=inc_seg,
        include_chain_source=inc_src,
        history_descriptor=descriptor,
    )
    bundle = staged["bundle"]
    bootstrap = staged["bootstrap"]
    files = dict(staged["files"])
    sentinel = tmp_path / "executed-untrusted-code"
    poison = (
        b"from pathlib import Path\nPath("
        + repr(str(sentinel)).encode("utf-8")
        + b").write_text('executed', encoding='utf-8')\n"
    )

    seg_key = "tools-bootstrap/tools/bridge_segment_chain.py"
    src_key = "tools-bootstrap/tools/bridge_chain_source.py"
    seg_path = bootstrap / "tools" / "bridge_segment_chain.py"
    src_path = bootstrap / "tools" / "bridge_chain_source.py"

    if fault == "manifest_omits_source_with_both_on_disk":
        files.pop(src_key)
    elif fault == "manifest_omits_segment_with_both_on_disk":
        files.pop(seg_key)
    elif fault == "unpinned_segment_on_disk":
        seg_path.write_bytes(poison)
    elif fault == "unpinned_source_on_disk":
        src_path.write_bytes(poison)
    elif fault == "unpinned_both_on_disk":
        seg_path.write_bytes(poison)
        src_path.write_bytes(poison)
    elif fault == "missing_segment_on_disk":
        seg_path.unlink()
    elif fault == "missing_source_on_disk":
        src_path.unlink()
    elif fault == "segment_wrong_version_pin":
        modified = poison + seg_path.read_bytes()
        seg_path.write_bytes(modified)
        files[seg_key] = _sha(modified).upper()
    elif fault == "source_wrong_version_pin":
        # Even if segment has valid pin, neither module may execute if source pin mismatches.
        seg_modified_check = seg_path.read_bytes()
        assert _sha(seg_modified_check) == reader._CHAIN_PINS["tools/bridge_segment_chain.py"]
        modified = poison + src_path.read_bytes()
        src_path.write_bytes(modified)
        files[src_key] = _sha(modified).upper()
    elif fault == "segment_tampered_after_manifest":
        seg_path.write_bytes(poison)
    elif fault == "source_tampered_after_manifest":
        src_path.write_bytes(poison)
    elif fault == "non_hex_chain_pin":
        files[src_key] = "z" * 64

    manifest_sha = _rewrite_manifest(bundle, files)

    script = """
import json, sys
sys.path.insert(0, sys.argv[1])
bundle_root, manifest_sha, fault, offset, file_id, gen, prefix_sha, policy_sha, approval = sys.argv[2:]
from tools import wd_bridge_mind_session as session
from waggledance.core import bridge_log_reader as bridge

if fault != "explicit_chain_cursor_without_chain_modules":
    try:
        session._preflight_selected_resolver_code(bundle_root, manifest_sha)
    except Exception:
        pass
    else:
        raise AssertionError(f"preflight unexpectedly accepted {fault}")
    assert "tools.bridge_segment_chain" not in sys.modules
    assert "tools.bridge_chain_source" not in sys.modules

kwargs = dict(
    enabled=True,
    bundle_root=bundle_root,
    expected_manifest_sha256=manifest_sha,
    identifier_policy_bytes=b'{"identifiers":[],"schema":"wd.mind-identifier-policy.v2"}',
    expected_identifier_policy_sha256=policy_sha,
    expected_approval_reference_sha256=approval,
    source_read_limit=1024 * 1024,
)
if fault == "explicit_chain_cursor_without_chain_modules":
    kwargs["history_cursor"] = bridge.BridgeCursor(int(offset), file_id, gen)
    kwargs["expected_history_prefix_sha256"] = prefix_sha

try:
    session.create_selected_row_resolver(**kwargs)
except session.MindContentSessionRefused:
    print("REFUSED")
else:
    raise AssertionError(f"resolver unexpectedly accepted {fault}")
"""
    proc = _run_bundle_python(
        bootstrap,
        script,
        str(bundle),
        manifest_sha,
        fault,
        str(cursor.offset),
        cursor.file_identity,
        cursor.generation,
        chain_case["prefix_sha256"],
        staged["identifier_policy_sha256"],
        staged["approval_reference_sha256"],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip() == "REFUSED"
    assert not sentinel.exists()


def test_post_creation_chain_module_drift_closes_resolver(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"
    chain_case = _build_two_segment_chain_runtime(runtime_root)
    cursor = chain_case["cursor"]
    staged = _stage_synthetic_bundle(tmp_path, runtime_root)

    script = """
import json, pathlib, sys, time
sys.path.insert(0, sys.argv[1])
bundle_root, manifest_sha, offset, file_id, gen, prefix_sha, policy_sha, approval, candidate_json = sys.argv[2:]
from tools import wd_bridge_mind_session as session
from tools import wd_mind_content_query_readonly as content
from waggledance.core import bridge_log_reader as bridge

resolver = session.create_selected_row_resolver(
    enabled=True,
    bundle_root=bundle_root,
    expected_manifest_sha256=manifest_sha,
    identifier_policy_bytes=b'{"identifiers":[],"schema":"wd.mind-identifier-policy.v2"}',
    expected_identifier_policy_sha256=policy_sha,
    expected_approval_reference_sha256=approval,
    history_cursor=bridge.BridgeCursor(int(offset), file_id, gen),
    expected_history_prefix_sha256=prefix_sha,
    source_read_limit=1024 * 1024,
)
# Delete one of the paired chain modules after construction -> partial chain files on disk.
(pathlib.Path(bundle_root) / "tools-bootstrap/tools/bridge_chain_source.py").unlink()
frame = {
    "schema": "wd.mind-pipe-candidates.v2",
    "nonce": "2" * 64,
    "lane": "claude-rco-1",
    "scope": "shared",
    "status": "CANDIDATES",
    "candidates": [json.loads(candidate_json)],
}
try:
    resolver.resolve(
        ipc_bytes=content._canonical(frame),
        expected_nonce="2" * 64,
        lane="claude-rco-1",
        scope="shared",
        deadline_monotonic=time.monotonic() + 60,
    )
except session.MindContentSessionRefused:
    assert resolver._closed
    print("CLOSED")
else:
    raise AssertionError("post-init partial chain module deletion accepted")
"""
    proc = _run_bundle_python(
        staged["bootstrap"],
        script,
        str(staged["bundle"]),
        staged["manifest_sha256"],
        str(cursor.offset),
        cursor.file_identity,
        cursor.generation,
        chain_case["prefix_sha256"],
        staged["identifier_policy_sha256"],
        staged["approval_reference_sha256"],
        json.dumps(chain_case["candidates"][0]),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip() == "CLOSED"


@pytest.mark.parametrize(
    "mode",
    [
        "legacy_single_file_no_optional_modules",
        "single_file_with_packaged_chain_modules",
        "legacy_history_v1_no_chain_modules",
        "legacy_history_v1_with_packaged_chain_modules",
    ],
)
def test_legacy_and_hybrid_bundles_preserve_selected_ipc_compatibility(
    tmp_path: Path, mode: str
) -> None:
    runtime_root = tmp_path / "runtime"
    shared = runtime_root / "shared"
    shared.mkdir(parents=True)

    ev0, line0 = _make_event_line(
        1, "legacy first event row preserved", ts_utc="2026-01-01T00:01:00.000000Z"
    )
    ev1, line1 = _make_event_line(
        2, "legacy second event row preserved", ts_utc="2026-01-01T00:02:00.000000Z"
    )
    whole = line0 + line1
    active = shared / "events.jsonl"
    is_legacy_split = mode.startswith("legacy_history_v1")
    with_chain = mode.endswith("with_packaged_chain_modules")

    descriptor = None
    candidates = [_candidate_for_row(ev0, line0, 0), _candidate_for_row(ev1, line1, len(line0))]
    if is_legacy_split:
        cut = len(line0)
        digest = _sha(whole)
        token = f"wd-history-v1-{cut}-{len(whole)}-{digest}"
        archive = shared / "archive" / f"{digest}.jsonl"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(line0)
        active.write_bytes(line1)
        (shared / "events.generation.json").write_bytes(_canonical({"generation": token}))
        descriptor = {
            "schema": "wd.mind-history-prefix.v1",
            "offset": len(whole),
            "generation": token,
            "file_identity": _file_identity(active),
            "prefix_sha256": digest,
        }
    else:
        active.write_bytes(whole)

    staged = _stage_synthetic_bundle(
        tmp_path,
        runtime_root,
        include_chain_segment=with_chain,
        include_chain_source=with_chain,
        include_legacy_history=is_legacy_split,
        history_descriptor=descriptor,
    )

    script = """
import json, sys, time
sys.path.insert(0, sys.argv[1])
bundle_root, manifest_sha, policy_sha, approval, candidates_json, with_chain = sys.argv[2:]
from tools import wd_bridge_mind_session as session
from tools import wd_mind_content_query_readonly as content

resolver = session.create_selected_row_resolver(
    enabled=True,
    bundle_root=bundle_root,
    expected_manifest_sha256=manifest_sha,
    identifier_policy_bytes=b'{"identifiers":[],"schema":"wd.mind-identifier-policy.v2"}',
    expected_identifier_policy_sha256=policy_sha,
    expected_approval_reference_sha256=approval,
    source_read_limit=session._STARTUP_SOURCE_READ_LIMIT,
)
assert ("tools.bridge_segment_chain" in sys.modules) == (with_chain == "1")
assert ("tools.bridge_chain_source" in sys.modules) == (with_chain == "1")

candidates = json.loads(candidates_json)
frame = {
    "schema": "wd.mind-pipe-candidates.v2",
    "nonce": "3" * 64,
    "lane": "codex-lead-1",
    "scope": "own",
    "status": "CANDIDATES",
    "candidates": candidates,
}
res = resolver.resolve(
    ipc_bytes=content._canonical(frame),
    expected_nonce="3" * 64,
    lane="codex-lead-1",
    scope="own",
    deadline_monotonic=time.monotonic() + 60,
)
assert [r["source_event_sha256"] for r in res["results"]] == [
    c["source_event_sha256"] for c in candidates
]
print("COMPAT_OK")
"""
    proc = _run_bundle_python(
        staged["bootstrap"],
        script,
        str(staged["bundle"]),
        staged["manifest_sha256"],
        staged["identifier_policy_sha256"],
        staged["approval_reference_sha256"],
        json.dumps(candidates),
        "1" if with_chain else "0",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip() == "COMPAT_OK"


@pytest.mark.parametrize(
    "runtime_fault",
    [
        "non_split_never_promotes_active_tail_with_chain_manifest",
        "non_split_refuses_seal_intent",
        "seal_intent_present",
        "legacy_generation_sidecar_present",
        "missing_chain_manifest",
        "missing_listed_segment",
        "unfinished_part_file_in_archive",
        "unlisted_segment_in_archive",
        "unreset_active_duplicates_newest_segment",
        "tampered_sealed_segment_bytes",
        "rotated_active_between_create_and_resolve",
    ],
)
def test_runtime_partial_or_corrupt_chain_state_fails_closed(
    tmp_path: Path, runtime_fault: str
) -> None:
    runtime_root = tmp_path / "runtime"
    chain_case = _build_two_segment_chain_runtime(runtime_root)
    shared = chain_case["shared"]
    archive = chain_case["archive"]
    active = chain_case["active"]
    cursor = chain_case["cursor"]
    staged = _stage_synthetic_bundle(tmp_path, runtime_root)

    non_split = runtime_fault.startswith("non_split_")
    post_create = runtime_fault == "rotated_active_between_create_and_resolve"

    if runtime_fault == "non_split_refuses_seal_intent":
        (shared / "events.chain.json").unlink()
        (shared / "events.seal-intent.json").write_bytes(b"{}")
    elif runtime_fault == "seal_intent_present":
        (shared / "events.seal-intent.json").write_bytes(b"{}")
    elif runtime_fault == "legacy_generation_sidecar_present":
        (shared / "events.generation.json").write_bytes(
            _canonical({"generation": "wd-history-v1-10-20-" + "a" * 64})
        )
    elif runtime_fault == "missing_chain_manifest":
        (shared / "events.chain.json").unlink()
    elif runtime_fault == "missing_listed_segment":
        (archive / f"{_sha(chain_case['segments'][1])}.jsonl").unlink()
    elif runtime_fault == "unfinished_part_file_in_archive":
        (archive / f"{'f' * 64}.jsonl.part").write_bytes(b"{}\n")
    elif runtime_fault == "unlisted_segment_in_archive":
        (archive / f"{'e' * 64}.jsonl").write_bytes(b"{}\n")
    elif runtime_fault == "unreset_active_duplicates_newest_segment":
        dup_active = chain_case["segments"][1] + chain_case["active_prefix"]
        active.write_bytes(dup_active)
        full = chain_case["segments"][0] + chain_case["segments"][1] + dup_active
        cursor = replace(cursor, offset=len(full), file_identity=_file_identity(active))
        chain_case["prefix_sha256"] = _sha(full)
    elif runtime_fault == "tampered_sealed_segment_bytes":
        seg0_file = archive / f"{_sha(chain_case['segments'][0])}.jsonl"
        orig = seg0_file.read_bytes()
        seg0_file.write_bytes(b" " + orig[1:])

    script = """
import json, os, pathlib, sys, time
sys.path.insert(0, sys.argv[1])
(bundle_root, manifest_sha, policy_sha, approval, non_split, post_create,
 active_str, offset, file_id, gen, prefix_sha, candidate_json) = sys.argv[2:]
from tools import wd_bridge_mind_session as session
from tools import wd_mind_content_query_readonly as content
from waggledance.core import bridge_log_reader as bridge

kwargs = dict(
    enabled=True,
    bundle_root=bundle_root,
    expected_manifest_sha256=manifest_sha,
    identifier_policy_bytes=b'{"identifiers":[],"schema":"wd.mind-identifier-policy.v2"}',
    expected_identifier_policy_sha256=policy_sha,
    expected_approval_reference_sha256=approval,
    source_read_limit=1024 * 1024,
)
if non_split != "1":
    kwargs["history_cursor"] = bridge.BridgeCursor(int(offset), file_id, gen)
    kwargs["expected_history_prefix_sha256"] = prefix_sha

if post_create != "1":
    try:
        session.create_selected_row_resolver(**kwargs)
    except session.MindContentSessionRefused:
        print("REFUSED_CREATE")
        sys.exit(0)
    raise AssertionError("corrupt runtime chain state accepted at create")

resolver = session.create_selected_row_resolver(**kwargs)
active = pathlib.Path(active_str)
next_active = active.with_name("events.jsonl.next")
next_active.write_bytes(active.read_bytes())
retired = active.with_name("events.jsonl.retired")
os.rename(active, retired)
os.rename(next_active, active)

frame = {
    "schema": "wd.mind-pipe-candidates.v2",
    "nonce": "4" * 64,
    "lane": "claude-rco-1",
    "scope": "shared",
    "status": "CANDIDATES",
    "candidates": [json.loads(candidate_json)],
}
try:
    resolver.resolve(
        ipc_bytes=content._canonical(frame),
        expected_nonce="4" * 64,
        lane="claude-rco-1",
        scope="shared",
        deadline_monotonic=time.monotonic() + 60,
    )
except session.MindContentSessionRefused:
    assert resolver._closed
    print("REFUSED_RESOLVE")
else:
    raise AssertionError("rotated active log accepted without refresh")
"""
    proc = _run_bundle_python(
        staged["bootstrap"],
        script,
        str(staged["bundle"]),
        staged["manifest_sha256"],
        staged["identifier_policy_sha256"],
        staged["approval_reference_sha256"],
        "1" if non_split else "0",
        "1" if post_create else "0",
        str(active),
        str(cursor.offset),
        cursor.file_identity,
        cursor.generation,
        chain_case["prefix_sha256"],
        json.dumps(chain_case["candidates"][0]),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip() in ("REFUSED_CREATE", "REFUSED_RESOLVE")


def _apply_checkout_crlf_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow in-process checks on Windows autocrlf=true checkouts after verifying LF parity."""
    req_pins = {}
    for rel, expected in reader._REQUIRED_CODE.items():
        data = (ROOT / rel).read_bytes()
        digest = _sha(data)
        norm = _sha(data.replace(b"\r\n", b"\n"))
        assert digest == expected or norm == expected, rel
        req_pins[rel] = digest
    monkeypatch.setattr(reader, "_REQUIRED_CODE", req_pins)


def test_chain_history_read_budget_preflights_full_sealed_extent_and_eager_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_checkout_crlf_seams(monkeypatch)
    # A short cursor inside Segment 0 still verifies all sealed segments (sealed_bytes = 5000).
    token = chain_source.make_chain_generation_token(5000, "a" * 64)
    short_cursor = bridge.BridgeCursor(200, "synthetic-file-id", token)

    # 10 * 200 is insufficient when sealed_bytes == 5000 (requires >= 50_000).
    with pytest.raises(session._SelectedSourcePrefixBudgetRefused):
        session._history_read_budget(reader, short_cursor, "b" * 64, 10 * 200)

    budget = session._history_read_budget(reader, short_cursor, "b" * 64, 10 * 5000)
    assert budget._remaining == 50000

    # Malformed chain generation tokens reject before budget allocation.
    for bad_token in (
        "wd-history-chain-v1-0-" + "a" * 64,
        "wd-history-chain-v1-5000-" + "A" * 64,
        "wd-history-chain-v1-5000-short",
        "wd-history-chain-v2-5000-" + "a" * 64,
    ):
        bad_cursor = bridge.BridgeCursor(200, "synthetic-file-id", bad_token)
        with pytest.raises(ValueError):
            session._history_read_budget(reader, bad_cursor, "b" * 64, 100000)

    # Eager cap refusal preserves exact _SelectedEagerSourceBudgetRefused token.
    monkeypatch.setattr(reader, "_max_eager_source_bytes", lambda: 1000)
    over_eager = bridge.BridgeCursor(1001, "synthetic-file-id", token)
    with pytest.raises(session._SelectedEagerSourceBudgetRefused):
        session._history_read_budget(reader, over_eager, "b" * 64, 100000)
