# SPDX-License-Identifier: BUSL-1.1
"""Exercise replay only against synthetic files and private fixture mutexes."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid

import pytest

BIN = Path(__file__).resolve().parents[2] / ".agent-bridge" / "bin"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows queue replay")
FIRST = b'{"type":"message","agent":"fixture","task_id":"a","status":"complete"}\n'
TAIL = FIRST.replace(b'"a"', b'"b"')
NEW = FIRST.replace(b'"a"', b'"c"')
DIGEST = hashlib.sha256(FIRST + TAIL).hexdigest()
TOKEN = f"wd-history-v1-{len(FIRST)}-{len(FIRST + TAIL)}-{DIGEST}"


@pytest.fixture(params=["powershell", "pwsh"])
def replay(request, tmp_path):
    shell = shutil.which(request.param)
    if not shell:
        pytest.skip(f"{request.param} unavailable")
    code = tmp_path / "bin"
    code.mkdir()
    prefix = "Local\\Replay-" + uuid.uuid4().hex
    for name in ("Restore-BridgeSpool", "BridgeNamedMutex", "BridgeLogReader"):
        script = BIN / f"{name}.ps1"
        text = script.read_text(encoding="utf-8-sig")
        (code / script.name).write_text(
            text.replace(r"Global\WaggleDanceBridge", prefix), encoding="utf-8-sig"
        )
    root = tmp_path / "runtime"
    shared = root / "shared"
    (shared / "archive").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("WD_", "AGENT_BRIDGE_"))}
    env["AGENT_BRIDGE_RUNTIME_ROOT"] = str(root)

    def run(row, *, bulk=False, dry=False, split_during_scan=False):
        spool = root / "spool"
        ready = spool if bulk else spool / "accepted-v1" / "ready"
        ready.mkdir(parents=True, exist_ok=True)
        leaf = "failed-append-test.jsonl" if bulk else "bridge-wal-v1-" + "c" * 32 + ".jsonl"
        wal = ready / leaf
        wal.write_bytes(row)
        args = ["-LegacyBulk"] if bulk else [
            "-AcceptedWalLeaf", wal.name, "-ExpectedWalSha256", hashlib.sha256(row).hexdigest()
        ]
        if dry:
            args.append("-DryRun")

        def snapshot():
            return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}

        before = snapshot()
        command = [
            shell, "-NoProfile", "-NonInteractive", "-File", str(code / "Restore-BridgeSpool.ps1"),
            "-BridgeRoot", str(root), *args,
        ]
        hook = tmp_path / "scanning"
        if split_during_scan:
            env["AGENT_BRIDGE_TEST_CANONICAL_SCAN_READY"] = str(hook)
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                if split_during_scan:
                    deadline = time.monotonic() + 30
                    while not hook.exists() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    assert hook.exists()
                    marker = shared / "events.generation.json"
                    marker.write_text(json.dumps({"generation": TOKEN}))
                    before[marker] = marker.read_bytes()
                    hook.with_suffix(".release").touch()
                stdout, stderr = proc.communicate(timeout=45)
            finally:
                if proc.poll() is None:
                    proc.kill()
        result = subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
        assert snapshot() == before, result
        return result

    return shared, env, run


@pytest.mark.parametrize("row,expected", [(FIRST, "exact duplicate"), (NEW, "would replay")],
                         ids=["duplicate", "new"])
def test_plain_then_split(replay, row, expected):
    shared, env, run = replay
    events = shared / "events.jsonl"
    events.write_bytes(FIRST + TAIL)
    plain = run(row, dry=True)
    assert plain.returncode == 0 and expected in plain.stdout, plain
    (shared / "archive" / f"{DIGEST}.jsonl").write_bytes(FIRST)
    (shared / "events.generation.json").write_text(json.dumps({"generation": TOKEN}))
    events.write_bytes(TAIL)
    env["WD_BRIDGE_EXPECTED_HISTORY"] = TOKEN
    split = run(row, dry=True)
    assert split.returncode != 0 and "unsafe replay" in split.stderr, split


@pytest.mark.parametrize("case", [
    "missing-pin", "missing-archive", "corrupt", "mismatch", "archive-only", "invalid", "pin-only",
])
def test_refuse_before_mutation(replay, case):
    shared, env, run = replay
    (shared / "events.jsonl").write_bytes(TAIL + NEW[:20] if case == "missing-pin" else TAIL)
    if case not in {"missing-archive", "pin-only", "invalid"}:
        (shared / "archive" / f"{DIGEST.upper()}.jsonl").write_bytes(
            NEW if case == "corrupt" else FIRST
        )
    if case not in {"archive-only", "pin-only"}:
        marker = "legacy" if case == "mismatch" else TOKEN
        (shared / "events.generation.json").write_text(
            "{" if case == "invalid" else json.dumps({"generation": marker})
        )
    if case not in {"missing-pin", "archive-only", "invalid"}:
        env["WD_BRIDGE_EXPECTED_HISTORY"] = TOKEN
    result = run(NEW, bulk=case in {"archive-only", "missing-archive"})
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result


def test_legacy_generation_and_empty_archive(replay):
    shared, _, run = replay
    (shared / "events.jsonl").write_bytes(TAIL)
    (shared / "events.generation.json").write_text('{"generation":"legacy-1"}')
    result = run(NEW, dry=True)
    assert result.returncode == 0 and "would replay" in result.stdout, result


def test_split_marker_appearing_while_scan_unlocked(replay):
    shared, _, run = replay
    (shared / "events.jsonl").write_bytes(TAIL)
    result = run(NEW, split_during_scan=True)
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result


def test_multiply_linked_marker_is_unknown(replay):
    shared, _, run = replay
    (shared / "events.jsonl").write_bytes(TAIL)
    marker = shared / "events.generation.json"
    marker.write_text('{"generation":"legacy-1"}')
    os.link(marker, shared / "alias")
    result = run(NEW)
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result
