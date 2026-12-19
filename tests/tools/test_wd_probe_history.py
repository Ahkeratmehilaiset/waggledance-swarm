"""Exercise release history validation in isolation, before any probe writes."""
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHELLS = list(filter(None, (shutil.which("powershell.exe"), shutil.which("pwsh"))))


def _run(ps, root, body):
    script = root / "fixture.ps1"
    script.write_bytes((r"""
param($Repo, $Events)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSEdition -eq 'Desktop') { $env:PSModulePath = Join-Path $PSHOME 'Modules' }
. (Join-Path $Repo 'ops/windows/reboot/Test-WdBridgeResponsiveness.ps1')
. (Join-Path $Repo '.agent-bridge/bin/BridgeReplyIndex.ps1')
""" + body).encode("ascii"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("WD_", "AGENT_BRIDGE_"))}
    env.update(TEMP=str(root), TMP=str(root), TMPDIR=str(root))
    result = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script),
         str(ROOT), str(root / "shared/events.jsonl")],
        cwd=root, env=env, text=True, capture_output=True, timeout=900,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def _hashes(directory):
    return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in directory.iterdir()}


@pytest.mark.parametrize("ps", SHELLS)
@pytest.mark.parametrize("partial", [False, True])
def test_probe_history_complete_prefix_only(tmp_path, ps, partial):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "events.generation.json").write_bytes(b'{"generation":"isolated"}')
    (shared / "monitor_fixture.cursor.json").write_bytes(b'{"offset":3}')
    data = b'{}\n{"unfinished":' if partial else (
        b'{}\n' * 99999 + b'{"request_id":"r"}\n{"in_reply_to_request_id":"r"}\n'
    )
    (shared / "events.jsonl").write_bytes(data)
    before = _hashes(shared)
    result = _run(ps, tmp_path, r"""
try {
    $count = Get-WdProbeHistoryCount -Path $Events
    @{count=$count} | ConvertTo-Json -Compress
} catch {
    @{error=$_.Exception.Message} | ConvertTo-Json -Compress
}
""")
    assert _hashes(shared) == before
    if partial:
        assert "Reply snapshot is incomplete" in result["error"]
    else:
        assert result == {"count": 100001}


@pytest.mark.parametrize("ps", SHELLS)
def test_probe_history_rejects_invalid_index_results(tmp_path, ps):
    assert _run(ps, tmp_path, r"""
function Read-BridgeReplyIndex {
    param($Path, [switch]$NoCache)
    if (-not $NoCache) { throw 'Expected a cold read' }
    return $fixture
}
foreach ($case in 'absent','null_cursor','short','overrun','bad_length','bad_count','no_rows') {
    $fixture = [pscustomobject]@{
        candidate_cursor=[pscustomobject]@{offset=6L;file_identity='fixture'}
        snapshot_length=6L;parsed_rows=2
    }
    switch ($case) {
        'absent'     { $fixture=$null }
        'null_cursor'{ $fixture.candidate_cursor=$null }
        'short'      { $fixture.candidate_cursor.offset=3L }
        'overrun'    { $fixture.candidate_cursor.offset=9L }
        'bad_length' { $fixture.snapshot_length='6' }
        'bad_count'  { $fixture.parsed_rows=-1 }
        'no_rows'    { $fixture.parsed_rows=0 }
    }
    try {
        $null = Get-WdProbeHistoryCount -Path $Events
        throw "Unexpected acceptance of $case"
    } catch {
        if ($_.Exception.Message -notlike 'Full bridge history failed validation*') { throw }
    }
}
$true | ConvertTo-Json
""") is True
