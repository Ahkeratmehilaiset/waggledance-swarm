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
                    'Get-WdIndexedWakeOwner', 'Get-WdIndexedLaneWakeArguments', 'Test-WdLaneIndexInputsPresent',
                    'Get-WdClaudeMonitorInboxArguments')) {
    $function = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -ceq $name
    }, $false)
    . ([ScriptBlock]::Create($function.Extent.Text))
}

$indexedWakeRequested = $Case -cne 'standalone'
$nativeLead = $Case -cne 'non-native'
$Agent = 'codex-lead-1'
$nativeMonitor = $false
$PairedWakeControl = $Case -like 'paired-*'
$deploymentAnchor = if ($PairedWakeControl) { 'anchored private fixture' }
$laneTrustedDrive = [IO.Path]::GetPathRoot($worktree)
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
    if ($PairedWakeControl) {
        $check = $ast.EndBlock.Statements | Where-Object {
            $_ -is [System.Management.Automation.Language.IfStatementAst] -and
            $_.Clauses[0].Item1.Extent.Text -ceq '$PairedWakeControl'
        }
        . ([ScriptBlock]::Create($check.Extent.Text))
        $env:WD_PAIRED_WAKE_RUN_ID = $RunId
        $env:WD_PAIRED_WAKE_REASON = $pairedWakeReason
    }
    . ([ScriptBlock]::Create($validation.Extent.Text))
    . ([ScriptBlock]::Create($merge.Extent.Text))
    . ([ScriptBlock]::Create($invoke.Extent.Text))
    if ($PairedWakeControl) {
        $json = '{"agent":"operator","to":"codex-lead-1","type":"message","status":"requested","task_id":"fixture"}'
        [IO.File]::AppendAllText((Join-Path $Runtime 'shared/events.jsonl'), $json + [char]10)
        $wakePath = Join-Path $Runtime 'wake_codex-lead-1'
        $elapsed = [Diagnostics.Stopwatch]::StartNew()
        while (![IO.File]::Exists($wakePath) -and $elapsed.Elapsed.TotalSeconds -lt 8) { Start-Sleep -Milliseconds 50 }
        if ((Get-Content -LiteralPath $wakePath -Raw | ConvertFrom-Json).metadata.reason -cne 'indexed_start_unavailable') {
            throw 'Fixture did not observe a canonical wake with its startup reason'
        }
    }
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
        # A paired run id of the process that runs the tests is not this fixture's:
        # the paired cases set their own inside the driver.
        and key.upper() not in ("PSMODULEPATH", "WD_PAIRED_WAKE_RUN_ID")
    }
    env.update(
        WAGGLE_BRIDGE_WAKE_ENABLED="1",
        WD_BRIDGE_BUNDLE_ROOT=str(bundle),
        WD_BRIDGE_PYTHON_WRAPPER=str(wrapper),
        WD_REBOOT_EXPECTED_MANIFEST_HASH=hashlib.sha256(manifest.read_bytes()).hexdigest(),
    )
    return bridge_bin / "Start-AgentBridgeSession.ps1", runtime, env


def test_private_runtime_does_not_pass_on_an_inherited_paired_run_id(ps, tmp_path, monkeypatch):
    # Setup only, no shell is started: the unpaired cases must not inherit the variable.
    monkeypatch.setenv("WD_PAIRED_WAKE_RUN_ID", "unrelated-launcher-run")
    _, _, env = _private_runtime(tmp_path)
    assert "WD_PAIRED_WAKE_RUN_ID" not in {key.upper() for key in env}
    # The intentional paired cases do not depend on inheritance.
    assert "$env:WD_PAIRED_WAKE_RUN_ID = $RunId" in DRIVER


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("indexed", None),
        ("standalone", None),
        ("paired-missing-argument", None),
        ("paired-malformed-json", None),
        ("paired-missing-fleet-generation-conflict", "log generation mismatch"),
        ("wrong-hash", "fleet record SHA-256 mismatch"),
        ("wrong-run", "fleet record belongs to another run or schema"),
        ("wrong-generation", "log generation mismatch"),
        ("wrong-lane", "exact registered lane worktree directory"),
        ("duplicate-lane", "exact registered lane worktree directory"),
        ("wrong-directory", "handshake directory belongs to another run"),
        ("non-native", "requires a deployed native Lead or Claude Monitor lane"),
        ("source-tree", "requires a deployed native Lead or Claude Monitor lane"),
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
    if case.startswith("paired-"):
        if case == "paired-missing-argument":
            generation = ""
        elif case == "paired-missing-fleet-generation-conflict":
            fleet_record.unlink()
            generation = "e" * 32
        else:
            fleet_record.write_bytes(b'{')
            digest = hashlib.sha256(fleet_record.read_bytes()).hexdigest()
        bundle = starter.parents[3]
        roster = bundle / "wd-fleet.json"
        roster.write_text(json.dumps({
            "schema_version": 2, "runtime_root": str(runtime), "handshake_root": str(handshake_root),
            "lanes": [{"agent": "codex-lead-1", "agent_uuid": "fixture-uuid", "worktree": str(repo)}],
        }))
        (audit / 'wake-waiter.lock').touch()
        manifest_path = bundle / "deployment-manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        for name in ('BridgeLogReader', 'BridgeIncrementalReader', 'BridgeEventClassifier', 'BridgeRequestContract', 'BridgeTelemetry'):
            relative = f'tools-bootstrap/.agent-bridge/bin/{name}.ps1'
            manifest["files"][relative] = hashlib.sha256((bundle / relative).read_bytes()).hexdigest()
        manifest["files"]["wd-fleet.json"] = hashlib.sha256(roster.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
        env.update(WD_REBOOT_EXPECTED_MANIFEST_HASH=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
                   WD_AGENT_CURRENT_STATE=str(audit / "wd-current-state.json"), AGENT_BRIDGE_AGENT_UUID="fixture-uuid")
    driver = tmp_path / "driver.ps1"
    driver.write_text(DRIVER, encoding="ascii")
    process = subprocess.run(
        _ps_command(ps, driver, LAUNCHER, starter, repo, runtime, handshake_root, RUN,
                    digest, generation, case),
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    if case.startswith("paired-") and error is None:
        assert "indexed_start_unavailable" in process.stdout
    reply = json.loads(process.stdout.splitlines()[-1])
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
        if case.startswith("paired-"):
            assert reply["ready"] is True
        else:
            assert reply["ready"] is None
        assert reply["arguments"] == {}
    assert not (audit / "wake-waiter-lease.json").exists()


@pytest.mark.parametrize(
    ("agent", "missing", "switch", "error"),
    [
        ("codex-tools-1", None, None, "Unsupported indexed wake lane"),
        ("claude-rco-3", None, None, "Unsupported indexed wake lane"),
        ("codex-lead-1", "-WakeLogGeneration", None, "requires explicit RunId"),
        ("codex-lead-1", "-ExpectedManifestHash", None, "requires explicit RunId"),
        ("codex-lead-1", None, "-RecoverInteractive", "requires a normal interactive startup"),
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


@pytest.mark.parametrize('agent', ['fable-5', 'claude-rco-1', 'claude-rco-2'])
def test_claude_monitor_receives_pinned_lane_arguments(ps, tmp_path, agent):
    run = tmp_path / RUN
    run.mkdir()
    repo = tmp_path / "lane's worktree"
    audit = repo / '.codex-audit'
    audit.mkdir(parents=True)
    fleet = run / 'wake-fleet.json'
    record = {'schema': 'wd.wake-fleet.v1', 'fleet_run_id': RUN,
              'index_publication': 'wd.wake-index-state.v1',
              'startup_cursor': {'offset': 0, 'file_identity': 'fixture', 'generation': None},
              'lanes': [{'agent': agent, 'folder': str(audit), 'wake_owner': 'native_monitor'}]}
    (run / 'wake-log-generation.json').write_text(json.dumps({'generation': GENERATION}))
    probe = tmp_path / 'probe.ps1'
    source = DRIVER[DRIVER.index('$tokens ='):DRIVER.index('$indexedWakeRequested')]
    probe.write_text(
        "param($Launcher,$root,$repo,$agent,$pin,$gen,$monitor)\n$ErrorActionPreference='Stop'\n"
        + source
        + r"""
$options = Get-WdIndexedLaneWakeArguments -Requested -Agent $agent -NativeMonitor -AnchoredDeployment -RunId 'fleet-1' -HandshakeRoot $root -HandshakeDirectory (Join-Path $root 'fleet-1') -Worktree $repo -FleetRecordSha256 $pin -LogGeneration $gen
$argsText = Get-WdClaudeMonitorInboxArguments -Agent $agent -WakeOptions $options -MonitorPath $monitor
& ([scriptblock]::Create('& $monitor ' + $argsText))
""", encoding='ascii')
    monitor = tmp_path / 'Monitor-AgentBridge.ps1'
    monitor.write_text(
        'param($Agent,[switch]$TargetedOnly,[switch]$IncludeWakeRequests,[switch]$Json,$PollIntervalMs,'
        '$WakeFleetDirectory,$WakeLaneDirectory,$WakeFleetRunId,$WakeSessionGeneration,$WakeLogGeneration,'
        '$WakeFleetRecordSha256)\n$PSBoundParameters|ConvertTo-Json -Compress', encoding='ascii')

    def invoke():
        fleet.write_text(json.dumps(record))
        pin = hashlib.sha256(fleet.read_bytes()).hexdigest()
        return subprocess.run(_ps_command(ps, probe, LAUNCHER, tmp_path, repo, agent, pin, GENERATION, monitor),
                              capture_output=True, text=True, timeout=15)

    result = invoke()
    assert result.returncode == 0, result.stderr
    options = json.loads(result.stdout)
    assert options['Agent'] == agent and options['WakeLaneDirectory'] == str(audit)
    assert options['WakeFleetDirectory'] == str(run) and options['WakeSessionGeneration'] == RUN
    assert options['WakeFleetRunId'] == RUN and options['WakeLogGeneration'] == GENERATION
    assert options['WakeFleetRecordSha256'] == hashlib.sha256(fleet.read_bytes()).hexdigest().upper()
    monitor.write_text('param($Agent)\nthrow "unexpected invocation"', encoding='ascii')
    result = invoke()
    assert result.returncode != 0 and 'startup cursor parameter' in result.stderr
    del record['lanes'][0]['wake_owner']
    result = invoke()
    assert result.returncode != 0 and 'native Monitor owner' in result.stderr
