# SPDX-License-Identifier: BUSL-1.1
"""Use the same anchored prefix for launcher, owner and review gates."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tools import bridge_segment_chain as chain
from tools import check_bridge_changes_requested as veto
from tools import check_rco_pass_present as approval
from waggledance.core import bridge_log_reader as bridge

PIN = "WD_BRIDGE_EXPECTED_HISTORY"
ROOT = Path(__file__).resolve().parents[2]


def sha(b):
    return hashlib.sha256(b).hexdigest()


def row(status, year=2026):
    return json.dumps(dict(ts_utc=f"{year}-01-01T00:00:00Z", agent="claude-rco-1",
        agent_uuid="2b2f6ff9-06c2-4ec8-b526-f10071ce7103", type="decision",
        task_id="test/gate-history", status=status, payload={"exact_head": "a" * 40})).encode() + b"\n"


def layout(root, count=2):
    folder = root / "shared"
    archive = folder / "archive"
    archive.mkdir(parents=True)
    parts = [row("changes_requested"), row("seen")][:count]
    for part in parts:
        (archive / f"{sha(part)}.jsonl").write_bytes(part)
    doc = chain.build_manifest(parts)
    (folder / "events.chain.json").write_bytes(chain.dump_manifest(doc))
    sealed = b"".join(parts)
    path = folder / "events.jsonl"
    tail = row("rco_pass")
    path.write_bytes(tail)
    with bridge._open_log(path) as f:
        identity = bridge._file_identity(f)
    token = f"wd-history-chain-v1-{len(sealed)}-{doc['head']}"
    data = sealed + tail
    return path, data, f"{token}|{identity}|{len(data)}|{sha(data)}"


@pytest.mark.parametrize("count", [1, 2])
def test_reviewers_see_all_bytes(tmp_path, monkeypatch, count):
    path, data, pin = layout(tmp_path, count)
    monkeypatch.setenv(PIN, pin)
    with path.open("ab") as f:
        f.write(row("changes_requested", 2024))
    (path.parent / "index.json").write_bytes(b"{}")
    for reader in veto._read_events, approval._read_events:
        events = reader(path)
        assert events == [json.loads(x) for x in (data + row("changes_requested", 2024)).splitlines()]
        assert not veto.check_bridge_clear_to_merge(
            events=events, task_id="test/gate-history", merging_agent="codex-lead-1")["clear_to_merge"]


@pytest.mark.parametrize("fault", ["absent", "length", "digest", "prefix", "archive", "active",
                                  "intent", "replaced", "partial", "legacy", "chain_removed"])
def test_fail_closed(tmp_path, monkeypatch, fault):
    path, data, pin = layout(tmp_path)
    token, identity, size, digest = pin.split("|")
    if fault == "length":
        pin = pin.replace(token, f"wd-history-chain-v1-1-{token[-64:]}")
    if fault == "digest":
        pin = pin.replace(token[-64:], "0" * 64)
    if fault == "prefix":
        pin = pin[:-64] + "0" * 64
    if fault == "archive":
        (path.parent / "archive" / (sha(row("seen")) + ".jsonl")).write_bytes(row("seen", 2025))
    if fault == "active":
        path.write_bytes(row("rco_pass", 2025))
    if fault == "intent":
        (path.parent / "events.seal-intent.json").write_bytes(b"{}")
    if fault == "replaced":
        path.rename(path.with_suffix(".old"))
        path.write_bytes(row("rco_pass"))
    if fault == "partial":
        path.write_bytes(row("rco_pass") + b"{}")
    if fault == "legacy":
        (path.parent / "events.generation.json").write_bytes(b'{"generation":"old"}')
    if fault == "chain_removed":
        (path.parent / "events.chain.json").unlink()
    if fault == "absent":
        monkeypatch.delenv(PIN, raising=False)
    else:
        monkeypatch.setenv(PIN, pin)
    for reader in veto._read_events, approval._read_events:
        with pytest.raises(ValueError):
            reader(path)


def test_gate_streams_and_refuses_a_later_rotation(tmp_path, monkeypatch):
    from tools import bridge_chain_source as source
    path, data, pin = layout(tmp_path)
    monkeypatch.setenv(PIN, pin)
    def forbidden(*args, **kwargs):
        raise AssertionError("materialized chain")
    monkeypatch.setattr(source, "scan_chain_source", forbidden)
    assert len(veto._read_events(path)) == 3
    old = path.read_bytes()
    path.rename(path.parent / "archive" / (sha(old) + ".jsonl"))
    path.write_bytes(row("seen", 2024))
    new = chain.build_manifest([row("changes_requested"), row("seen"), old])
    (path.parent / "events.chain.json").write_bytes(chain.dump_manifest(new))
    with pytest.raises(ValueError):
        veto._read_events(path)


def test_change_during_verified_read(tmp_path, monkeypatch):
    from tools import bridge_chain_source as source
    path, data, pin = layout(tmp_path)
    monkeypatch.setenv(PIN, pin)
    original = source.ChainByteStream.readline
    def changed(self, *args, **kwargs):
        return original(self, *args, **kwargs).replace(b"2026-", b"2024-")
    monkeypatch.setattr(source.ChainByteStream, "readline", changed)
    with pytest.raises(ValueError):
        veto._read_events(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows bootstrap")
@pytest.mark.parametrize("shell", ["pwsh", "powershell.exe"])
def test_launcher_exports_bound_chain(tmp_path, shell):
    if not shutil.which(shell):
        pytest.skip("shell unavailable")
    path, data, pin = layout(tmp_path)
    token, identity, size, digest = pin.split("|")
    descriptor = tmp_path / "wd-mind-history-prefix.json"
    descriptor.write_text(json.dumps(dict(schema="wd.mind-history-prefix.v1", offset=int(size),
        generation=token, file_identity=identity, prefix_sha256=digest)), encoding="utf-8")
    script = tmp_path / "check.ps1"
    script.write_text("""
param($script, $root)
$ErrorActionPreference='Stop'
. $script
$env:WD_BRIDGE_EXPECTED_HISTORY=$null
$p=Join-Path $root 'wd-mind-history-prefix.json'
$d=[pscustomobject]@{files=[pscustomobject]@{'wd-mind-history-prefix.json'=(Get-FileHash $p).Hash}}
$pin=Get-WdBridgeHistoryPin $root $d
function Expect-MixedRefusal {
    try { Assert-WdBridgeChainConsumers $root $d $pin; throw 'mixed package accepted' }
    catch { if ($_.Exception.Message -notmatch 'chain consumer') {throw} }
}
Expect-MixedRefusal
$prefix='tools-bootstrap/.agent-bridge/bin/'
$dir=New-Item -ItemType Directory -Force -Path (Join-Path $root $prefix)
function Set-Fixture($name, $value) {
    $file=Join-Path $dir.FullName $name
    Set-Content -LiteralPath $file -Encoding ASCII -Value $value
    $d.files | Add-Member NoteProperty ($prefix+$name) (Get-FileHash $file).Hash -Force
}
Set-Fixture 'BridgeVerifiedChain.ps1' 'throw "should not execute bootstrap code"'
Set-Fixture 'BridgeReplyIndex.ps1' 'function Test-BridgeReplyChainPin {param([string] $Pin); return $true}'
Set-Fixture 'Restore-BridgeSpool.ps1' '# function Test-BridgeSpoolChainPin {param([string] $Pin)}'
Expect-MixedRefusal
Set-Fixture 'Restore-BridgeSpool.ps1' 'function Test-BridgeSpoolChainPin {param([string] $Pin); return $true}'
Assert-WdBridgeChainConsumers $root $d $pin
Add-Content -LiteralPath (Join-Path $dir.FullName 'BridgeVerifiedChain.ps1') -Value '#changed'
Expect-MixedRefusal
$env:WD_BRIDGE_EXPECTED_HISTORY=$pin
if ((Get-WdBridgeHistoryPin $root $d) -cne $pin) {throw 'idempotence'}
$env:WD_BRIDGE_EXPECTED_HISTORY='other'
try { Get-WdBridgeHistoryPin $root $d; throw 'accepted conflict' }
catch { if ($_.Exception.Message -notmatch 'history pin conflict') {throw} }
$pin
""", encoding="ascii")
    p = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File", str(script),
        str(ROOT / "ops/windows/reboot/BridgeCodeContext.ps1"), str(tmp_path)],
        capture_output=True, timeout=30, env={k: v for k, v in os.environ.items()
                                             if k.upper() != "PSMODULEPATH"})
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip().decode("ascii") == pin


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
@pytest.mark.parametrize("mode", ["plain", "split", "chain"])
def test_unicode_in_message_is_not_a_record_boundary(tmp_path, monkeypatch, mode, separator):
    monkeypatch.delenv(PIN, raising=False)
    event = json.loads(row("changes_requested"))
    event["message"] = f"before{separator}after"
    raw = json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\r\n"
    if mode == "chain":
        active, _, pin = layout(tmp_path)
        monkeypatch.setenv(PIN, pin)
        with active.open("ab") as writer:
            writer.write(raw)
    elif mode == "split":
        from test_bridge_gate_history import setup_split
        _, active, _ = setup_split(tmp_path, monkeypatch, raw, row("seen"))
    else:
        active = tmp_path / "events.jsonl"
        active.write_bytes(raw)

    for reader in (veto._read_events, approval._read_events):
        events = reader(active)
        assert events.count(event) == 1
        assert not veto.check_bridge_clear_to_merge(
            events=events, task_id=event["task_id"], merging_agent="codex-lead-1",
        )["clear_to_merge"]


@pytest.mark.parametrize("mode", ["plain", "split", "chain"])
@pytest.mark.parametrize("broken", [False, True])
def test_bare_cr_review_boundary(tmp_path, monkeypatch, mode, broken):
    """The historical CR pair must retain both events and all message text."""
    monkeypatch.delenv(PIN, raising=False)
    first = json.loads(row("seen"))
    first["message"] = "one\u0085two\u2028three\u2029four\rend"
    second = json.loads(row("changes_requested", 2027))
    pair = (json.dumps(first, ensure_ascii=False).encode("utf-8") + b"\r"
            + (b"not-json" if broken else json.dumps(second).encode("utf-8")) + b"\r\n")
    if mode == "chain":
        path, data, pin = layout(tmp_path)
        monkeypatch.setenv(PIN, pin)
        with path.open("ab") as writer:
            writer.write(pair)
        expected = [json.loads(x) for x in data.splitlines()] + [first, second]
    else:
        tail = row("seen", 2025)
        if mode == "split":
            from test_bridge_gate_history import setup_split
            _, path, _ = setup_split(tmp_path, monkeypatch, pair, tail)
        else:
            path = tmp_path / "events.jsonl"
            path.write_bytes(pair + tail)
        expected = [first, second, json.loads(tail)]
    for reader in (veto._read_events, approval._read_events):
        if broken:
            with pytest.raises(ValueError, match="invalid JSON"):
                reader(path)
        else:
            events = reader(path)
            assert events == expected
            assert not veto.check_bridge_clear_to_merge(
                events=events, task_id=second["task_id"], merging_agent="codex-lead-1",
            )["clear_to_merge"]
