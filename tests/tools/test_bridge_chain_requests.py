# SPDX-License-Identifier: BUSL-1.1
"""Offline synthetic regression. Run from a candidate tree with its tools importable."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tools import bridge_chain_source as source, bridge_next_action as action
from tools import bridge_segment_chain as chain
from waggledance.core import bridge_log_reader as reader

TARGET = "codex-tools-1"
OWNER = dict(agent="codex-lead-1", session_id="fixture-session", run_id="fixture-run")
REQUEST = dict(**OWNER, type="message", status="open", task_id="fixture", to=TARGET,
               message="review fixture", ts_utc="2026-12-21T11:00:00Z",
               request_id="fixture-open", request_digest="a" * 64)
OTHER = dict(type="liveness", agent="fixture", message="alive", ts_utc="2026-12-21T11:01:00Z")
ANSWER = dict(type="done", status="done", agent=TARGET, to=OWNER["agent"],
              task_id="fixture", ts_utc="2026-12-21T11:02:00Z", message="review complete",
              in_reply_to_request_id=REQUEST["request_id"], in_reply_to_requester=OWNER,
              in_reply_to_request_digest=REQUEST["request_digest"])


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(row):
    return json.dumps(row, sort_keys=True).encode("ascii") + b"\n"


def check_decision(rows, closed):
    result = action.recommend_next_action(
        agent=TARGET, events=rows, claims=[], production_idle_warn_minutes=None,
        now_utc=datetime(2026, 12, 21, 11, 5, tzinfo=timezone.utc))
    assert result["ok"] is True
    if closed:
        assert result["open_incoming_count"] == 0
        assert result["action"] == "claim_unblocked_work"
        assert "incoming" not in result
    else:
        assert result["open_incoming_count"] == 1
        assert result["action"] == "answer_incoming"
        assert result["incoming"]["request_id"] == REQUEST["request_id"]


# Supply a launcher pin only to a fresh interpreter. No CLI, shared environment
# mutation, reader replacement or test-only file identity conversion.
READ = """
import json, sys
from pathlib import Path
from tools import bridge_next_action as action, bridge_chain_source as source
if any(Path(m.__file__).resolve() != Path(p) for m,p in zip((action,source),sys.argv[2:])):
    raise RuntimeError('candidate import mismatch')
try:
    rows, _ = action.read_events_covering(Path(sys.argv[1]), tail=50000, covers_since=None)
except action.BridgeNextActionError as failure:
    print(json.dumps(failure.report))
else:
    print(json.dumps(dict(ok=True, rows=rows)))
"""


def read(path, pin=None):
    assert callable(source.read_pinned_tail), "candidate chain reader required"
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG"}}
    modules = [Path(m.__file__).resolve() for m in (action, source, chain, reader)]
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(str(p.parents[1]) for p in modules[:3]))
    env["PYTHONPATH"] += os.pathsep + str(modules[3].parents[2])
    if pin is not None:
        env["WD_BRIDGE_EXPECTED_HISTORY"] = pin
    out = subprocess.check_output(
        [sys.executable, "-B", "-s", "-c", READ, str(path), *map(str, modules[:2])],
        env=env, cwd=path.parent, text=True, timeout=30)
    return json.loads(out)


def check_refusal(report):
    assert report["ok"] is False
    assert report["decision"] == "bridge_next_action_error"
    assert any("chain_history_unavailable" in err for err in report["errors"])
    assert "action" not in report and "incoming" not in report


@pytest.mark.parametrize("case", ["open", "stale-session", "closed"])
def test_split_request(tmp_path, case):
    path = tmp_path / "shared" / "events.jsonl"
    archive = path.parent / "archive"
    archive.mkdir(parents=True)
    parts = [encode(REQUEST), encode(OTHER)]
    for data in parts:
        (archive / (digest(data) + ".jsonl")).write_bytes(data)
    doc = chain.build_manifest(parts)
    manifest = chain.dump_manifest(doc)
    (path.parent / "events.chain.json").write_bytes(manifest)
    sealed = b"".join(parts)
    path.write_bytes(b"")
    with reader._open_log(path) as stream:
        identity = reader._file_identity(stream)
    token = source.make_chain_generation_token(len(sealed), doc["head"])
    pin = f"{token}|{identity}|{len(sealed)}|{digest(sealed)}"
    expected = [REQUEST, OTHER]
    if case != "open":
        answer = dict(ANSWER)
        if case == "stale-session":
            answer["in_reply_to_requester"] = dict(OWNER, session_id="previous")
        with path.open("ab") as stream:
            stream.write(encode(answer))
        expected.append(answer)

    verified = source.scan_chain_source(
        path, pinned_chain_digest=doc["head"], expected_active_file_identity=identity,
        expected_manifest_sha256=digest(manifest))
    rows = [json.loads(line) for line in verified.to_bytes().splitlines()]
    assert rows == expected
    check_decision(rows, case == "closed")

    report = read(path, pin)
    if os.name == "nt":
        assert report["ok"] is True and report["rows"] == expected
        check_decision(report["rows"], case == "closed")
    else:
        assert identity.startswith("posix-v1:")
        check_refusal(report)
        # Exercise the normal row parser with identical bytes on POSIX too.
        plain = tmp_path / "events.jsonl"
        plain.write_bytes(verified.to_bytes())
        result = read(plain)
        assert result["rows"] == expected
        check_decision(result["rows"], case == "closed")


def test_marker_without_pin_is_not_empty_inbox(tmp_path):
    path = tmp_path / "events.jsonl"
    path.touch()
    (tmp_path / "events.chain.json").write_bytes(b"{}\n")
    check_refusal(read(path))
