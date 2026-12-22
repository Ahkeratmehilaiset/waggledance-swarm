# SPDX-License-Identifier: BUSL-1.1
"""Private Windows replay fixtures. No production bridge paths or mutexes."""
import hashlib
import json
import os
import shutil
import subprocess

import pytest

from test_bridge_spool_split_history import (
    BIN, DIGEST, FIRST, NEW, TAIL, TOKEN, _pause_after_split_scan, replay,  # noqa: F401
)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows queue replay")


@pytest.mark.parametrize("marker", ["events.chain.json", "events.seal-intent.json"])
@pytest.mark.parametrize("mode", ["legacy", "split", "during-scan"])
def test_unbound_or_mixed_marker(replay, marker, mode):
    shared, env, run = replay
    (shared / "events.jsonl").write_bytes(TAIL)
    if mode == "split":
        (shared / "archive" / f"{DIGEST}.jsonl").write_bytes(FIRST)
        (shared / "events.generation.json").write_text(json.dumps({"generation": TOKEN}))
        env["WD_BRIDGE_EXPECTED_HISTORY"] = TOKEN

    def add_marker():
        path = shared / marker
        path.write_bytes(b"{}")
        return path

    hook = add_marker if mode == "during-scan" else None
    if not hook:
        add_marker()
    result = run(NEW, dry=True, during_scan=hook)
    assert result.returncode != 0 and "unsafe replay" in result.stderr, result



ACTIVE = FIRST.replace(b'"a"', b'"d"')
SUFFIX = FIRST.replace(b'"a"', b'"e"')
PIN = "WD_BRIDGE_EXPECTED_HISTORY"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def identity(path):
    # Use the same Windows handle fields as BridgeLogReader, independently
    # of Python's version-dependent st_dev and 128-bit file index.
    import ctypes
    import msvcrt

    info = (ctypes.c_uint32 * 13)()
    with path.open("rb") as stream:
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
        if not ctypes.windll.kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError()
    return f"windows-v1:{info[7]:08x}:{info[11]:08x}{info[12]:08x}"


@pytest.fixture
def pinned_history(replay):
    shared, env, run = replay
    head = "wd-chain-v1"
    entries = []
    for row in (FIRST, TAIL):
        sha = digest(row)
        (shared / "archive" / f"{sha}.jsonl").write_bytes(row)
        head = digest(f"{head}\n{sha}".encode("ascii"))
        entries.append(dict(sha256=sha, bytes=len(row), rows=1, chain=head,
                            first_ts_utc=None, last_ts_utc=None))
    size = len(FIRST + TAIL)
    manifest = dict(schema="wd.bridge-segment-chain.v1", entries=entries,
                    total_bytes=size, total_rows=2, head=head)
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    (shared / "events.chain.json").write_bytes(raw.encode("ascii") + b"\n")
    events = shared / "events.jsonl"
    events.write_bytes(ACTIVE + SUFFIX)
    prefix = FIRST + TAIL + ACTIVE
    env[PIN] = f"wd-history-chain-v1-{size}-{head}|{identity(events)}|{len(prefix)}|{digest(prefix)}"
    return events, env, run


@pytest.fixture
def chain(pinned_history, tmp_path):
    helper = "BridgeVerifiedChain.ps1"
    shutil.copyfile(BIN / helper, tmp_path / "bin" / helper)
    return pinned_history


def test_missing_verifier_never_falls_back(pinned_history):
    _, _, run = pinned_history
    result = run(NEW)
    # Windows PowerShell wraps long diagnostic paths even inside a filename.
    assert result.returncode != 0, result
    assert "BridgeVerifiedChain.ps1" in "".join(result.stderr.splitlines()), result


@pytest.mark.parametrize("row", [FIRST, TAIL, ACTIVE, SUFFIX, NEW],
                         ids=["oldest", "second", "active", "suffix", "new"])
def test_chain_commit_and_retry(chain, row):
    events, _, run = chain
    expected = ACTIVE + SUFFIX + (NEW if row == NEW else b"")
    run(row, commit=True)
    assert events.read_bytes() == expected
    retry = run(row, retry=True)
    assert retry.returncode == 0 and "already delivered" in retry.stdout, retry
    assert events.read_bytes() == expected


@pytest.mark.parametrize("case", ["head", "digest", "offset", "identity", "segment", "manifest",
                                  "legacy", "intent", "unbound", "bulk", "invalid"])
def test_chain_refuses_before_write(chain, case):
    events, env, run = chain
    shared = events.parent
    generation, file_id, offset, sha = env[PIN].split("|")
    if case == "head":
        generation = generation.rsplit("-", 1)[0] + "-" + "0" * 64
    elif case == "digest":
        sha = "0" * 64
    elif case == "offset":
        offset = str(int(offset) + 1)
    elif case == "identity":
        events.rename(shared / "previous")
        events.write_bytes(ACTIVE + SUFFIX)
        assert identity(events) != file_id
    elif case == "segment":
        (shared / "archive" / f"{digest(FIRST)}.jsonl").write_bytes(NEW)
    elif case == "manifest":
        (shared / "events.chain.json").write_bytes(b"{}\n")
    elif case == "legacy":
        (shared / "events.generation.json").write_text(json.dumps({"generation": TOKEN}))
    elif case == "intent":
        (shared / "events.seal-intent.json").touch()
    elif case == "invalid":
        offset = "0" + offset
    env[PIN] = "|".join((generation, file_id, offset, sha))
    if case == "unbound":
        del env[PIN]
    result = run(NEW, bulk=case == "bulk")
    assert result.returncode != 0, result


@pytest.mark.parametrize("case", ["append", "rewrite", "intent", "extra"])
def test_chain_scan_race(chain, case, tmp_path):
    _pause_after_split_scan(tmp_path)
    events, _, run = chain

    def change():
        if case == "append":
            with events.open("ab") as stream:
                stream.write(NEW)
            return events
        if case == "rewrite":
            with events.open("r+b") as stream:
                stream.seek(len(ACTIVE))
                stream.write(NEW)
            return events
        if case == "intent":
            path = events.parent / "events.seal-intent.json"
        else:
            path = events.parent / "archive" / f"{digest(NEW)}.jsonl"
        path.write_bytes(NEW)
        return path

    result = run(NEW, during_scan=change, commit=case == "append")
    if case == "append":
        assert events.read_bytes() == ACTIVE + SUFFIX + NEW
    else:
        assert result.returncode != 0, result


def test_chain_archived_wal_requires_canonical_key(chain):
    events, _, run = chain
    run(NEW, commit=True)
    events.write_bytes(ACTIVE + SUFFIX)
    result = run(NEW, retry=True)
    assert result.returncode != 0 and "delivered WAL absent" in result.stderr, result


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_capability_is_pure_boolean_delegation(shell):
    exe = shutil.which(shell)
    if not exe:
        pytest.skip(f"{shell} unavailable")
    # Inspect the top-level declaration without executing the replay script.
    script = r"""
$ErrorActionPreference = 'Stop'
$ast = [Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $PWD 'Restore-BridgeSpool.ps1'), [ref]$null, [ref]$null)
$fn = @($ast.EndBlock.Statements | Where-Object {
    $_ -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $_.Name -ceq 'Test-BridgeSpoolChainPin'
})
if ($fn.Count -ne 1) { throw 'missing or duplicate marker' }
. ([scriptblock]::Create($fn[0].Extent.Text))
function Test-BridgeChainHistoryPin { param([string] $Pin) return ($Pin -ceq 'sentinel') }
foreach ($value in 'sentinel', 'bad', '') {
    $out = @(Test-BridgeSpoolChainPin -Pin $value)
    if ($out.Count -ne 1 -or $out[0] -isnot [bool] -or $out[0] -ne ($value -ceq 'sentinel')) {
        throw 'unexpected capability output'
    }
}
"""
    subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", script],
                   cwd=BIN, check=True, timeout=30)
