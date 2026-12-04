"""Exercise the native Lead options at the real session starter boundary."""
import hashlib
import json
import os
import shutil
import subprocess

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, ROOT
from tools.wd_wake_first_publication import publish_first


pytestmark = [
    pytest.mark.skipif(os.name != "nt", reason="Session bootstrap requires a Windows C drive"),
    pytest.mark.parametrize("ps", LANE_TEST_SHELLS),
]
LAUNCHER = ROOT / "ops/windows/reboot/start-wd-agent.ps1"
RUN = "fleet-1"
GENERATION = "d" * 32


DRIVER = r"""
param($Launcher, $starter, $worktree, $Runtime, $handshakeRootFull,
      $RunId, $WakeFleetRecordSha256, $WakeLogGeneration, $Case)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $Launcher, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
foreach ($name in @('Assert-LanePathWithoutReparse', 'Read-Utf8LaneSnapshot',
                    'Get-WdNativeLeadWakeSessionArguments')) {
    $function = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -ceq $name
    }, $false)
    . ([ScriptBlock]::Create($function.Extent.Text))
}

$indexedWakeRequested = $Case -cne 'standalone'
$nativeLead = $Case -cne 'non-native'
$sourceTreeMode = $Case -ceq 'source-tree'
$handshakeDirectoryFull = Join-Path $handshakeRootFull $RunId
if ($Case -ceq 'wrong-directory') {
    $handshakeDirectoryFull = Join-Path $handshakeDirectoryFull 'unrelated'
}

# Run the launcher's real validation, argument merge and starter invocation.
# Supply only private fixture paths and omit liveness, Git and bridge polling.
$validation = $ast.EndBlock.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $_.Left.Extent.Text -ceq '$indexedWakeSessionArgs'
}
$merge = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.ForEachStatementAst] -and
    $node.Condition.Extent.Text -ceq '$indexedWakeSessionArgs.Keys'
}, $true)
$invoke = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $node.Extent.Text -ceq '$session = . $starter @sessionArgs'
}, $true)
$sessionArgs = @{
    Agent = 'codex-lead-1'; RepoRoot = $worktree; RuntimeRoot = $Runtime
    RunId = $RunId; SkipLiveness = $true; SkipBridgeRead = $true
    SkipGitStatus = $true; SkipHeartbeatJob = $true
    SkipWakeWatcher = (-not $nativeLead)
}
$leasePath = Join-Path $worktree '.codex-audit/wake-waiter-lease.json'
try {
    . ([ScriptBlock]::Create($validation.Extent.Text))
    . ([ScriptBlock]::Create($merge.Extent.Text))
    . ([ScriptBlock]::Create($invoke.Extent.Text))
    $lease = $null
    if (Test-Path -LiteralPath $leasePath) {
        $lease = Get-Content -LiteralPath $leasePath -Raw | ConvertFrom-Json
    }
    @{
        arguments = $indexedWakeSessionArgs; ready = $session.wake_ready
        job = $session.wake_job_id; lease = $lease; parent_pid = $PID
        session_id = $env:AGENT_BRIDGE_SESSION_ID
    } | ConvertTo-Json -Compress -Depth 8
} catch {
    @{
        error = $_.Exception.Message; location = $_.ScriptStackTrace
        jobs = @(Get-Job -Name 'agent-bridge-watcher-codex-lead-1' -ErrorAction SilentlyContinue).Count
    } | ConvertTo-Json -Compress
} finally {
    Get-Job -Name 'agent-bridge-watcher-codex-lead-1' -ErrorAction SilentlyContinue |
        Remove-Job -Force -ErrorAction SilentlyContinue
}
"""


def _ps_command(ps, script, *args):
    return [ps, "-NoProfile", "-NonInteractive", "-File", str(script), *map(str, args)]


def _private_runtime(tmp_path):
    bundle = tmp_path / ("1" * 40)
    source = bundle / "tools-bootstrap"
    bridge_bin = source / ".agent-bridge/bin"
    shutil.copytree(ROOT / ".agent-bridge/bin", bridge_bin)
    (source / "tools").mkdir()
    lease = source / "tools/wd_wake_waiter_lease.ps1"
    guard = source / "tools/wd_wake_guard.ps1"
    for path in (lease, guard):
        shutil.copyfile(ROOT / "tools" / path.name, path)
    wrapper = bundle / "Invoke-WdBridgePython.ps1"
    wrapper.write_text("throw 'Session startup should not query the index'\n", encoding="ascii")
    watcher = bridge_bin / "Watch-Bridge.ps1"
    manifest = bundle / "deployment-manifest.json"
    pins = {
        path.relative_to(bundle).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (watcher, lease, guard, wrapper)
    }
    manifest.write_text(json.dumps({"schema_version": 1, "files": pins}), encoding="ascii")
    runtime = tmp_path / "runtime"
    log = runtime / "shared/events.jsonl"
    log.parent.mkdir(parents=True)
    log.write_bytes(b'{"type":"fixture"}\n')
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("WD_BRIDGE_", "AGENT_BRIDGE_"))
        and key.upper() != "PSMODULEPATH"
    }
    env.update(
        WAGGLE_BRIDGE_WAKE_ENABLED="1",
        WD_BRIDGE_BUNDLE_ROOT=str(bundle),
        WD_BRIDGE_PYTHON_WRAPPER=str(wrapper),
        WD_REBOOT_EXPECTED_MANIFEST_HASH=hashlib.sha256(manifest.read_bytes()).hexdigest(),
    )
    return bridge_bin / "Start-AgentBridgeSession.ps1", runtime, env


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("indexed", None),
        ("standalone", None),
        ("wrong-hash", "fleet record SHA-256 mismatch"),
        ("wrong-run", "fleet record belongs to another run or schema"),
        ("wrong-generation", "log generation mismatch"),
        ("wrong-lane", "exact registered Lead worktree directory"),
        ("duplicate-lane", "exact registered Lead worktree directory"),
        ("wrong-directory", "handshake directory belongs to another run"),
        ("non-native", "requires the deployed native Lead lane"),
        ("source-tree", "requires the deployed native Lead lane"),
    ],
)
def test_native_lead_launch_passes_indexed_arguments_to_real_session(ps, tmp_path, case, error):
    starter, runtime, env = _private_runtime(tmp_path)
    repo = tmp_path / "lead worktree"
    audit = repo / ".codex-audit"
    audit.mkdir(parents=True)
    (repo / ".git").touch()
    handshake_root = tmp_path / "handshakes"
    fleet = handshake_root / RUN
    fleet.mkdir(parents=True)
    fleet_record = fleet / "wake-fleet.json"
    owner = {
        "agent": "codex-lead-1",
        "folder": str(repo / "unrelated" if case == "wrong-lane" else audit),
    }
    fleet_record.write_text(
        json.dumps({
            "schema": "wd.wake-fleet.v1",
            "index_publication": "wd.wake-index-state.v1",
            "fleet_run_id": "unrelated" if case == "wrong-run" else RUN,
            "lanes": [owner, owner] if case == "duplicate-lane" else [owner],
        }),
        encoding="ascii",
    )
    (fleet / "wake-log-generation.json").write_text(
        json.dumps({"generation": GENERATION}), encoding="ascii",
    )
    if case == "indexed":
        boundary = publish_first(fleet, runtime / "shared/events.jsonl")["boundary"]["log"]
        record = json.loads(fleet_record.read_bytes())
        record["startup_cursor"] = {key: boundary[key] for key in ("offset", "file_identity")}
        record["startup_cursor"]["generation"] = None
        fleet_record.write_text(json.dumps(record), encoding="ascii")
    digest = "0" * 64 if case == "wrong-hash" else hashlib.sha256(fleet_record.read_bytes()).hexdigest()
    generation = "e" * 32 if case == "wrong-generation" else GENERATION
    driver = tmp_path / "driver.ps1"
    driver.write_text(DRIVER, encoding="ascii")
    process = subprocess.run(
        _ps_command(ps, driver, LAUNCHER, starter, repo, runtime, handshake_root, RUN,
                    digest, generation, case),
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    reply = json.loads(process.stdout)
    if error:
        assert error in reply["error"]
        assert reply["jobs"] == 0
    else:
        assert "error" not in reply, reply
        assert reply["job"]
        assert reply["session_id"] == RUN
        if case == "indexed":
            assert reply["ready"] is True
            assert reply["arguments"] == {
                "WakeFleetDirectory": str(fleet),
                "WakeLaneDirectory": str(audit),
                "WakeFleetRunId": RUN,
                "WakeLogGeneration": GENERATION,
                "WakeSessionGeneration": RUN,
                "WakeFleetRecordSha256": digest.upper(),
            }
            assert reply["lease"]["state"] == "waiting"
            assert reply["lease"]["pid"] != reply["parent_pid"]
            assert reply["lease"]["agent"] == "codex-lead-1"
            assert reply["lease"]["fleet_run_id"] == RUN
            assert reply["lease"]["session_generation"] == RUN
            (tmp_path / "lead-indexed-observation.json").write_text(
                json.dumps(reply), encoding="ascii",
            )
            return
        assert reply["ready"] is None
        assert reply["arguments"] == {}
    assert not (audit / "wake-waiter-lease.json").exists()


@pytest.mark.parametrize(
    ("agent", "missing", "switch", "error"),
    [
        ("fable-5", None, None, "only for native Lead"),
        ("codex-lead-1", "-WakeLogGeneration", None, "requires explicit RunId"),
        ("codex-lead-1", "-ExpectedManifestHash", None, "requires explicit RunId"),
        ("codex-lead-1", None, "-RecoverInteractive", "requires a normal native Lead startup"),
    ],
)
def test_paired_opt_in_refuses_invalid_invocation_before_bootstrap(
    ps, tmp_path, agent, missing, switch, error,
):
    options = {
        "-Agent": agent,
        "-RunId": RUN,
        "-HandshakeDirectory": str(tmp_path / RUN),
        "-ExpectedManifestHash": "1" * 64,
        "-WakeFleetRecordSha256": "2" * 64,
        "-WakeLogGeneration": GENERATION,
    }
    if missing:
        del options[missing]
    args = [arg for item in options.items() for arg in item]
    if switch:
        args.append(switch)
    process = subprocess.run(
        _ps_command(ps, LAUNCHER, *args, "-DryRun"),
        capture_output=True, text=True, timeout=15,
    )
    assert process.returncode != 0
    assert error in process.stderr
    assert not (tmp_path / RUN).exists()
