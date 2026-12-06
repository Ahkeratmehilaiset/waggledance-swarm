"""Private-machine smoke test of generated Limited Auto and its restore peer."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, REBOOT, ROOT


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows named-pipe and process fixture")
RUN = "paired-fixture"
THREAD = "11111111-2222-4333-8444-555555555555"
LIBRARIES = (
    "BridgeCodeContext.ps1", "Invoke-WdBridgePython.ps1", "bridge-code-files.json",
    "WdBridgeLimitedBootstrap.ps1", "WdWakePublisherLifecycle.ps1",
    "WdWakePublisherRetirement.ps1", "WdWakeRestoreChannel.ps1",
    "WdSupervisedWatcherReservations.ps1", "WdWorkerLanes.ps1", "WdWakeFleetRoster.ps1", "start-wd-worker-lane.ps1",
    "wd_supervisor.ps1",
)


STAGE = r"""
param($Bundle, $Wheels, $Python)
$ErrorActionPreference = 'Stop'
. (Join-Path $Bundle 'BridgeCodeContext.ps1')
$definition = (Get-WdBridgeCodePackageDefinition (Join-Path $Bundle 'bridge-code-files.json')).Definition
$code = Join-Path $Bundle 'tools-bootstrap'
$options = @{
    Definition=$definition; PythonExecutable=$Python; WheelSource=$Wheels
    WheelDirectory=(Join-Path $code $definition.wheel_store_relative)
    SiteDirectory=(Join-Path $code $definition.python_site_relative)
    WorkDirectory=(Join-Path (Split-Path -Parent $Bundle) 'site-build')
}
$staged = Install-WdBridgePythonSite @options
$pins = @{}
foreach ($group in @($staged.Wheels, $staged.Site)) {
    foreach ($key in $group.Keys) { $pins['tools-bootstrap/' + $key] = $group[$key] }
}
$pins | ConvertTo-Json -Compress
"""

FLEET_TARGET = r"""
param($ManifestPath, $RunId, [switch]$DryRun, [switch]$Apply, [switch]$SupervisorOff,
      [switch]$SkipCliUpdate, [switch]$NoBridgeConversation, [int]$HandshakeTimeoutSeconds)
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
try {
    if ([Security.Principal.WindowsPrincipal]::new($identity).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Fixture restore child is elevated' }
} finally { $identity.Dispose() }
if ($ManifestPath -ine (Join-Path $PSScriptRoot 'wd-fleet.json') -or
    $RunId -cne $env:WD_PAIRED_TEST_RUN -or $DryRun -eq $Apply -or
    !$SupervisorOff -or !$SkipCliUpdate -or !$NoBridgeConversation) { throw 'Wrong fixture fleet launch' }
$machine = $env:WD_PAIRED_TEST_MACHINE
if ($DryRun) {
    [IO.File]::WriteAllText((Join-Path $machine 'child-preflight.json'), (@{pid=$PID} | ConvertTo-Json))
    return
}
$channel = $global:WdLimitedRestoreChannel
if ($channel.RunId -cne $RunId -or $channel.ParentProcessId -eq $PID) { throw 'No separate paired parent' }
$sourceAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:WD_PAIRED_TEST_FLEET_SOURCE, [ref]$null, [ref]$null)
foreach ($name in 'Assert-WdFleetPathWithoutReparse','Initialize-WdFleetWakeGeneration') {
    $function = $sourceAst.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -ceq $name
    }, $true)
    if (!$function) { throw "Missing fleet function $name" }
    $body = $function.Extent.Text
    if ($name -ceq 'Initialize-WdFleetWakeGeneration') {
        # Observe the handoff after the real paired initializer has captured
        # the cursor. The probe forwards to the unmodified named-pipe helper.
        $commands = @($function.FindAll({
            param($node)
            $node -is [System.Management.Automation.Language.CommandAst] -and
                $node.GetCommandName() -ceq 'Send-WdWakeRestoreContext'
        }, $true))
        if ($commands.Count -ne 1) { throw 'Expected one staged restore handoff' }
        $callee = $commands[0].CommandElements[0].Extent
        $offset = $callee.StartOffset - $function.Extent.StartOffset
        $body = $body.Remove($offset, $callee.Text.Length).Insert($offset, 'Invoke-FixtureRestoreHandoff')
    }
    . ([scriptblock]::Create($body))
}
$fleet = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
$manifest = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'deployment-manifest.json') -Raw | ConvertFrom-Json
$run = Join-Path $fleet.handshake_root $RunId
$options = @{
    BundleRoot=$PSScriptRoot; FilePins=$manifest.files; ExpectedManifestHash=$env:WD_REBOOT_EXPECTED_MANIFEST_HASH
    BootStartedUtc=[datetime]::UtcNow; HandshakeDirectory=$run; AttestationPaths=@{}
    LogDirectory=(Join-Path $fleet.runtime_root 'shared'); RestoreChannel=$channel
    SupervisedLaneStates=@($fleet.lanes | ForEach-Object { [pscustomobject]@{lane=$_; live=@()} })
}
function Invoke-FixtureRestoreHandoff {
    param($Name, $ParentProcessId, $ContextSha256, $LogGenerationRecord, $FleetRecord, $WatcherContext,
          $TimeoutMilliseconds, $ReadyFrameTimeoutMilliseconds, [switch]$ReturnRoute)
    if ($Name -cne $channel.Name -or $ParentProcessId -ne $channel.ParentProcessId) {
        throw 'Staged restore handoff used a different pipe or parent'
    }
    # The restore child builds the records but leaves the run directory to the Limited parent.
    if (Test-Path -LiteralPath $run) { throw 'Restore child wrote into the run directory' }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = [BitConverter]::ToString($sha.ComputeHash([byte[]]$WatcherContext)).Replace('-', '')
        $fleetHash = [BitConverter]::ToString($sha.ComputeHash([byte[]]$FleetRecord)).Replace('-', '')
    } finally { $sha.Dispose() }
    $utf8 = [Text.UTF8Encoding]::new($false)
    $context = $utf8.GetString($WatcherContext) | ConvertFrom-Json
    $fleetObject = $utf8.GetString($FleetRecord) | ConvertFrom-Json
    $log = Join-Path $options.LogDirectory 'events.jsonl'
    $prelaunchSize = (Get-Item -LiteralPath $log).Length
    if ($digest -cne $ContextSha256 -or $context.fleet_record_sha256 -cne $fleetHash -or
        $fleetObject.startup_cursor.offset -ne $prelaunchSize -or !$fleetObject.startup_cursor.file_identity) {
        throw 'Staged paired initializer did not bind the startup cursor'
    }
    $statePath = Join-Path $run 'wake-index/state.json'
    $sent = $digest
    $sentGeneration = $LogGenerationRecord
    switch ($env:WD_PAIRED_TEST_CASE) {
        'wrong-digest' { $sent = '0' * 64 }
        'wrong-generation' {
            $different = if ($context.log_generation -ceq ('a'*32)) {'b'*32} else {'a'*32}
            $sentGeneration = [Text.Encoding]::ASCII.GetBytes(('{"generation":"' + $different + '"}'))
        }
        'matched' {
            [IO.File]::AppendAllText($log, ('{"type":"fixture","phase":"after-cursor"}' + [char]10), [Text.UTF8Encoding]::new($false))
        }
    }
    [IO.File]::WriteAllText((Join-Path $machine 'child-digest.json'), (@{
        ticks=[Diagnostics.Stopwatch]::GetTimestamp(); ts_utc=[DateTimeOffset]::UtcNow.ToString('o')
        child_pid=$PID; parent_pid=$ParentProcessId; digest=$digest; sent=$sent
        generation=$context.log_generation; sent_generation=$utf8.GetString($sentGeneration); elevated=$false
        fleet_sha256=$fleetHash; startup_cursor=$fleetObject.startup_cursor; prelaunch_size=$prelaunchSize
    } | ConvertTo-Json -Depth 6 -Compress))
    $send = @{
        Name=$Name; ParentProcessId=$ParentProcessId; ContextSha256=$sent; TimeoutMilliseconds=$TimeoutMilliseconds
        ReadyFrameTimeoutMilliseconds=$ReadyFrameTimeoutMilliseconds
        LogGenerationRecord=$sentGeneration; FleetRecord=$FleetRecord; WatcherContext=$WatcherContext
    }
    $route = Send-WdWakeRestoreContext @send -ReturnRoute:$ReturnRoute
    $ready = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
    if ($ready.state -cne 'ready' -or $ready.fleet_run_id -cne $RunId -or
        $ready.generation -cne $context.log_generation -or
        $ready.boundary.log.generation -cne $context.log_generation -or
        $ready.boundary.log.file_identity -cne $fleetObject.startup_cursor.file_identity -or
        $ready.boundary.log.offset -le $fleetObject.startup_cursor.offset) {
        throw 'Acknowledgement did not identify a published boundary past the startup cursor'
    }
    [IO.File]::WriteAllText((Join-Path $machine 'child-ack.json'), (@{
        ticks=[Diagnostics.Stopwatch]::GetTimestamp(); ts_utc=[DateTimeOffset]::UtcNow.ToString('o')
        pid=$PID; boundary=$ready
    } | ConvertTo-Json -Depth 10 -Compress))
    return $route
}
$nativePins = Initialize-WdFleetWakeGeneration @options
[IO.File]::WriteAllText((Join-Path $machine 'child-native-pins.json'), ($nativePins | ConvertTo-Json -Compress))
"""

SUPERVISOR_TARGET = r"""
param([switch]$Apply, [switch]$BridgeWorkersOnly, $ConfigPath)
$ErrorActionPreference = 'Stop'
$machine = $env:WD_PAIRED_TEST_MACHINE
$bundle = Split-Path -Parent $ConfigPath
$fleet = Get-Content -LiteralPath (Join-Path $bundle 'wd-fleet.json') -Raw | ConvertFrom-Json
if (!$BridgeWorkersOnly -or $ConfigPath -ine (Join-Path $env:WD_PAIRED_TEST_BUNDLE 'wd_supervisor_loop.json')) {
    throw 'Only the private BridgeWorkersOnly fixture is allowed'
}
$digestEvent = Get-Content -LiteralPath (Join-Path $machine 'child-digest.json') -Raw | ConvertFrom-Json
$ack = Get-Content -LiteralPath (Join-Path $machine 'child-ack.json') -Raw | ConvertFrom-Json
$running = Get-Process -Id $digestEvent.child_pid -ErrorAction SilentlyContinue
if ($running) { throw 'Supervised reconcile ran before the restore child exited' }
$contextPath = Join-Path (Join-Path $fleet.handshake_root $env:WD_PAIRED_TEST_RUN) 'wake-supervised-watchers.json'
$hash = (Get-FileHash -LiteralPath $contextPath -Algorithm SHA256).Hash
if ($env:WD_SUPERVISED_WAKE_CONTEXT_PATH -ine $contextPath -or
    $env:WD_SUPERVISED_WAKE_CONTEXT_SHA256 -cne $hash -or $digestEvent.digest -cne $hash -or
    $ack.boundary.generation -cne $digestEvent.generation) { throw 'Supervised reconcile context was not the acknowledged one' }
. (Join-Path $bundle 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1')
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $bundle 'wd_supervisor.ps1'), [ref]$null, [ref]$null)
foreach ($name in 'Assert-WdSupervisorPathWithoutReparse','Read-Utf8SupervisorSnapshot','Assert-WdExactWatcherAgentSet','Get-WdSupervisorIndexedWatchers') {
    $definition = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -ceq $name
    }, $true)
    if (!$definition) { throw "Missing supervisor function $name" }
    . ([scriptblock]::Create($definition.Extent.Text))
}
$config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
$indexed = Get-WdSupervisorIndexedWatchers -ContextPath $env:WD_SUPERVISED_WAKE_CONTEXT_PATH -ContextSha256 $env:WD_SUPERVISED_WAKE_CONTEXT_SHA256 -Agents $config.watchers.agents
$mode = if ($Apply) {'APPLY'} else {'dry-run'}
[IO.File]::WriteAllText((Join-Path $machine ("reconcile-$mode.json")), (@{
    ticks=[Diagnostics.Stopwatch]::GetTimestamp(); ts_utc=[DateTimeOffset]::UtcNow.ToString('o')
    process_id=$PID; context_path=$contextPath; context_sha256=$hash
    generation=$digestEvent.generation; bridge_workers_only=[bool]$BridgeWorkersOnly
    restore_child_exited=$true; indexed_watchers=$indexed
} | ConvertTo-Json -Depth 8 -Compress))
if ($Apply) {
    # This is the worker launch boundary. Provide the readiness and process
    # facts of the substitute instead of starting Tools or a provider.
    $when = [DateTimeOffset]::UtcNow.ToString('o')
    [IO.File]::WriteAllText($fleet.tools_supervisor.readiness_path, (@{
        schema='wd.tools-consumer-ready.v3'; status='terminal_ready'; readiness_scope='native_cli_only'
        conversation_surface='native_terminal'; agent='codex-tools-1'
        generation=[IO.Path]::GetFileName($bundle); thread_id=$env:WD_PAIRED_TEST_THREAD
        pid=1001; native_pid=1002; native_parent_pid=1001; process_start_utc=$when
        native_process_start_utc=$when; ready_at_utc=$when; task_completion_verified=$false
    } | ConvertTo-Json -Compress))
}
"[$([datetime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ'))] [$mode] host=private-fixture :: fixture"
"""

DRIVER = r"""
param($Deployer, $FixtureTarget)
$ErrorActionPreference = 'Stop'
$machine = $env:WD_PAIRED_TEST_MACHINE
$bundle = $env:WD_PAIRED_TEST_BUNDLE
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
try {
    if ([Security.Principal.WindowsPrincipal]::new($identity).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) { exit 77 }
} finally { $identity.Dispose() }
$anchor = (Get-FileHash -LiteralPath (Join-Path $bundle 'deployment-manifest.json') -Algorithm SHA256).Hash
$commit = Split-Path -Leaf $bundle
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Deployer, [ref]$null, [ref]$null)
$generator = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -ceq 'New-ForwardingWrapper'
}, $true)
if (!$generator) { throw 'Missing forwarding-wrapper generator' }
. ([scriptblock]::Create($generator.Extent.Text))
$wrapper = Join-Path $machine 'start-wd-all.ps1'
$generate = @{
    Target=$FixtureTarget; ExpectedHash=(Get-FileHash -LiteralPath $FixtureTarget).Hash
    ExpectedManifestHash=$anchor; ExpectedFinalCommit=$commit; ExpectedFinalManifestHash=$anchor
    WrapperKind='fleet'
}
[IO.File]::WriteAllText($wrapper, (New-ForwardingWrapper @generate), [Text.UTF8Encoding]::new($true))
[IO.File]::WriteAllText((Join-Path $machine 'WD_REBOOT_STATE_CURRENT.json'), (@{
    active_bundle=$bundle; source_commit=$commit; final_commit=$commit
    manifest_sha256=$anchor; final_manifest_sha256=$anchor
} | ConvertTo-Json -Compress))

function Start-Process {
    [CmdletBinding()]
    param($FilePath, $Verb, $ArgumentList, $WindowStyle, [switch]$PassThru)
    if ($Verb -cne 'RunAs' -or !$PassThru -or $WindowStyle -ne 'Hidden' -or $script:fixtureChild -or
        $FilePath -ine (Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell/v1.0/powershell.exe')) {
        throw 'Unexpected fixture process launch'
    }
    # Preserve the generated child command and drop only elevation.
    $info = [Diagnostics.ProcessStartInfo]::new($FilePath, ($ArgumentList -join ' '))
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardError = $true
    $info.RedirectStandardOutput = $true
    $script:fixtureChild = [Diagnostics.Process]::Start($info)
    $script:fixtureChildId = $script:fixtureChild.Id
    $script:fixtureProbe = [Diagnostics.Process]::GetProcessById($script:fixtureChildId)
    $null = $script:fixtureProbe.Handle
    $script:fixtureError = $script:fixtureChild.StandardError.ReadToEndAsync()
    $script:fixtureOutput = $script:fixtureChild.StandardOutput.ReadToEndAsync()
    return $script:fixtureChild
}
function Get-ScheduledTask {
    [CmdletBinding()]param()
    foreach ($name in 'fixture-supervisor','fixture-driver','fixture-legacy') {
        [pscustomobject]@{TaskPath='\'; TaskName=$name; State='Disabled'; Settings=@{Enabled=$false}}
    }
}
function Get-CimInstance {
    [CmdletBinding()]param($ClassName,$Filter)
    $file = Join-Path $machine 'tools-ready.json'
    if ($ClassName -cne 'Win32_Process' -or !(Test-Path -LiteralPath $file)) { throw 'Unexpected process facts query' }
    $ready = Get-Content -LiteralPath $file -Raw | ConvertFrom-Json
    switch -CaseSensitive ($Filter) {
        'ProcessId=1001' { [pscustomobject]@{ProcessId=1001; ParentProcessId=$PID; Name='fixture-worker'; CreationDate=[datetime]$ready.process_start_utc} }
        'ProcessId=1002' { [pscustomobject]@{ProcessId=1002; ParentProcessId=1001; Name='codex.exe'; CreationDate=[datetime]$ready.native_process_start_utc} }
        default { throw 'Query was outside fixture worker ids' }
    }
}

$script:fixtureChild = $null
$script:fixtureChildId = $null
$script:fixtureProbe = $null
$failure = $null
$retirement = $null
$childExit = $null
$childError = $null
try {
    . $wrapper -Auto -RunId $env:WD_PAIRED_TEST_RUN -HandshakeTimeoutSeconds 65 -SupervisorOff -SkipCliUpdate -NoBridgeConversation
} catch { $failure = $_.Exception.Message }
finally {
    $owned = Get-Variable wdPublisher -ErrorAction SilentlyContinue
    if ($owned -and $owned.Value -and $owned.Value.State -ceq 'started' -and $owned.Value.Session) {
        $retirement = Close-WdWakePublisherOwner -HandshakeRoot (Join-Path $machine 'handshakes') -Session $owned.Value.Session -TimeoutMilliseconds 10000 -LockTimeoutMilliseconds 1000
    }
    if ($script:fixtureProbe) {
        try {
            # The generated wrapper disposes its own process object.
            if (!$script:fixtureProbe.WaitForExit(18000) -or
                !$script:fixtureError.Wait(18000) -or !$script:fixtureOutput.Wait(18000)) {
                throw 'Fixture restore child did not finish'
            }
            $childExit = $script:fixtureProbe.ExitCode
            $childError = $script:fixtureError.Result
        } finally { $script:fixtureProbe.Dispose() }
    }
    [IO.File]::WriteAllText((Join-Path $machine 'parent-result.json'), (@{
        pid=$PID; child_pid=$script:fixtureChildId; child_exit=$childExit; child_stderr=$childError; error=$failure
        perf_counter_frequency=[Diagnostics.Stopwatch]::Frequency
        retirement=if ($retirement) {@{state=$retirement.State; recorded=$retirement.Recorded}} else {$null}
    } | ConvertTo-Json -Depth 5 -Compress))
}
"""


def _json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def _run(ps, script, env, *args, timeout):
    return subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-File", str(script), *map(str, args)],
        cwd=ROOT, env=env, capture_output=True, timeout=timeout,
    )


def _stage_machine(ps, root, env):
    definition = _read(REBOOT / "bridge-code-files.json")
    wheel_source = os.environ.get("WD_PAIRED_FIXTURE_WHEEL_SOURCE")
    if not wheel_source:
        pytest.skip("Point WD_PAIRED_FIXTURE_WHEEL_SOURCE at the local pinned wheel cache")
    wheels = Path(wheel_source).resolve(strict=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    machine = root / "machine"
    bundle = machine / commit
    bundle.mkdir(parents=True)
    env.update(WD_PAIRED_TEST_MACHINE=str(machine), WD_PAIRED_TEST_BUNDLE=str(bundle))
    for name in LIBRARIES:
        shutil.copyfile(REBOOT / name, bundle / name)
    for name in definition["python_files"]:
        dst = bundle / "tools-bootstrap" / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, dst)
    for name in ("wd_wake_waiter_lease.ps1", "wd_wake_guard.ps1"):
        shutil.copyfile(ROOT / "tools" / name, bundle / "tools-bootstrap/tools" / name)
    readers = bundle / "tools-bootstrap/.agent-bridge/bin"
    readers.mkdir(parents=True)
    for name in ("BridgeLogReader.ps1", "BridgeIncrementalReader.ps1"):
        shutil.copyfile(ROOT / ".agent-bridge/bin" / name, readers / name)
    # This fixture exercises the supervised fallback with a pre-cursor Monitor.
    (readers / "Monitor-AgentBridge.ps1").write_text("param([string]$Agent)\n", encoding="utf-8")

    workers = _read(REBOOT / "wd-worker-lanes.json")
    workers["enabled"] = False
    for lane in workers["lanes"]:
        lane["worktree"] = str(machine / "worktrees" / lane["agent"])
    _json(bundle / "wd-worker-lanes.json", workers)
    fleet_source = _read(REBOOT / "wd-fleet.json")
    fleet = {
        "schema_version": fleet_source["schema_version"],
        "bridge_python": {"executable": sys.executable},
        "runtime_root": str(machine / "runtime"),
        "handshake_root": str(machine / "handshakes"),
        "lanes": [
            {"agent": lane["agent"], "agent_uuid": lane["agent_uuid"]}
            for lane in fleet_source["lanes"]
        ],
        "tools_supervisor": {"agent": "codex-tools-1"},
    }
    for lane in [*fleet["lanes"], fleet["tools_supervisor"]]:
        worktree = machine / "worktrees" / lane["agent"]
        (worktree / ".codex-audit").mkdir(parents=True)
        lane["worktree"] = str(worktree)
    tools = fleet["tools_supervisor"]
    tools.update(task_name="fixture-supervisor", wait_seconds=2, readiness_path=str(machine / "tools-ready.json"))
    thread = Path(tools["worktree"]) / ".codex-audit/wd-turn-loop/conversation.json"
    thread.parent.mkdir()
    _json(thread, {"schema": "wd.codex-conversation.v1", "agent": "codex-tools-1",
                   "worktree": tools["worktree"], "thread_id": THREAD})
    _json(bundle / "wd-fleet.json", fleet)
    config = {
        "driver_containment": {"standing_task": "fixture-driver", "legacy_task": "fixture-legacy"},
        "watchers": {"agents": _read(REBOOT / "wd_supervisor_loop.json")["watchers"]["agents"]},
    }
    _json(bundle / "wd_supervisor_loop.json", config)
    log = machine / "runtime/shared/events.jsonl"
    log.parent.mkdir(parents=True)
    log.write_bytes(b'{"type":"fixture"}\n')
    (machine / "wd_supervisor.ps1").write_text(SUPERVISOR_TARGET, encoding="ascii")
    target = bundle / "fixture-fleet.ps1"
    target.write_text(FLEET_TARGET, encoding="ascii")
    stage = root / "stage.ps1"
    stage.write_text(STAGE, encoding="ascii")
    result = _run(ps, stage, env, bundle, wheels, sys.executable, timeout=65)
    assert result.returncode == 0, (result.stdout, result.stderr)
    staged = json.loads(result.stdout)
    files = {path.relative_to(bundle).as_posix(): _sha(path)
             for path in bundle.rglob("*") if path.is_file()}
    assert all(files[path] == digest.upper() for path, digest in staged.items())
    _json(bundle / "deployment-manifest.json", {"schema_version": 1, "source_commit": commit, "files": files})
    return machine, target


@pytest.mark.parametrize("ps", LANE_TEST_SHELLS)
@pytest.mark.parametrize(("case", "error"), [
    ("matched", None),
    ("wrong-digest", "does not match the external anchor"),
    ("wrong-generation", "does not match the selected fleet run and log generation"),
])
def test_generated_limited_auto_pairs_real_restore_peer_before_reconcile(ps, tmp_path, case, error):
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("AGENT_BRIDGE_", "WD_BRIDGE_", "WD_REBOOT_", "WD_SUPERVISED_"))
           and key.upper() != "PSMODULEPATH"}
    env.update(WD_PAIRED_TEST_CASE=case, WD_PAIRED_TEST_RUN=RUN, WD_PAIRED_TEST_THREAD=THREAD,
               WD_PAIRED_TEST_FLEET_SOURCE=str(REBOOT / "start-wd-all.ps1"))
    machine, target = _stage_machine(ps, tmp_path, env)
    driver = tmp_path / "driver.ps1"
    driver.write_text(DRIVER, encoding="ascii")
    result = _run(ps, driver, env, REBOOT / "Deploy-WdRebootBundle.ps1", target, timeout=150)
    (tmp_path / "driver.stdout").write_bytes(result.stdout)
    (tmp_path / "driver.stderr").write_bytes(result.stderr)
    if result.returncode == 77:
        pytest.skip("Fixture requires a non-elevated Windows process")
    assert result.returncode == 0, (result.stdout, result.stderr)
    report = _read(machine / "parent-result.json")
    sent = _read(machine / "child-digest.json")
    preflight = _read(machine / "child-preflight.json")
    run = machine / "handshakes" / RUN
    context = run / "wake-supervised-watchers.json"
    fleet_record = run / "wake-fleet.json"
    assert report["child_pid"] == sent["child_pid"] == preflight["pid"] != report["pid"]
    assert sent["parent_pid"] == report["pid"] and sent["elevated"] is False
    assert sent["startup_cursor"]["offset"] == sent["prelaunch_size"] == len(b'{"type":"fixture"}\n')
    if error:
        assert error in report["error"].lower()
        assert report["child_exit"] == 1
        assert not (machine / "child-ack.json").exists()
        assert not list(machine.glob("reconcile-*.json"))
        # The parent refuses before its first write: no run directory, no publisher.
        assert not run.exists()
        assert report["retirement"] is None
        if case == "wrong-digest":
            assert sent["sent"] != sent["digest"]
        else:
            assert sent["sent"] == sent["digest"] and sent["generation"] not in sent["sent_generation"]
        return
    generation = _read(run / "wake-log-generation.json")["generation"]
    assert sent["sent_generation"] == '{"generation":"%s"}' % generation
    assert sent["digest"] == _sha(context)
    context_record = _read(context)
    assert len(context_record["lanes"]) == 4
    assert sent["fleet_sha256"] == context_record["fleet_record_sha256"] == _sha(fleet_record)
    assert sent["startup_cursor"] == _read(fleet_record)["startup_cursor"]
    # Every record in the run directory belongs to the Limited parent's user, written at its level.
    paths = [run, context, fleet_record, run / "wake-log-generation.json"]
    owners = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-Command",
         "$u=[Security.Principal.WindowsIdentity]::GetCurrent().User.Translate([Security.Principal.NTAccount]).Value; "
         "foreach ($p in $env:WD_OWNER_PATHS.Split('|')) { (Get-Acl -LiteralPath $p).Owner -ceq $u }"],
        env={**env, "WD_OWNER_PATHS": "|".join(map(str, paths))}, capture_output=True, text=True, timeout=30)
    assert owners.stdout.split() == ["True"] * 4, (owners.stdout, owners.stderr)
    assert report["error"] is None, (report, result.stdout, result.stderr)
    assert report["child_exit"] == 0
    assert _read(machine / "child-native-pins.json") == {
        "FleetRecordSha256": sent["fleet_sha256"], "LogGeneration": generation, "NativeMonitorAgents": [],
    }
    ack = _read(machine / "child-ack.json")
    apply = _read(machine / "reconcile-APPLY.json")
    verify = _read(machine / "reconcile-dry-run.json")
    assert sent["sent"] == sent["digest"] == apply["context_sha256"] == verify["context_sha256"]
    assert sent["generation"] == generation == ack["boundary"]["boundary"]["log"]["generation"]
    boundary = ack["boundary"]["boundary"]["log"]
    log = machine / "runtime/shared/events.jsonl"
    assert boundary["offset"] == log.stat().st_size
    assert boundary["offset"] > sent["startup_cursor"]["offset"]
    assert boundary["file_identity"] == sent["startup_cursor"]["file_identity"]
    assert boundary["prefix_sha256"].upper() == _sha(log)
    assert ack["boundary"]["publisher_pid"] not in {sent["child_pid"], report["pid"]}
    assert ack["pid"] == sent["child_pid"]
    assert sent["ticks"] < ack["ticks"] <= apply["ticks"] <= verify["ticks"]
    for reconcile in (apply, verify):
        assert Path(reconcile["context_path"]) == context
        assert reconcile["generation"] == generation
        assert reconcile["restore_child_exited"] and reconcile["bridge_workers_only"]
        assert set(reconcile["indexed_watchers"]) == {"codex-tools-1", "claude-rco-1", "claude-rco-2", "fable-5"}
        for watcher in reconcile["indexed_watchers"].values():
            arguments = dict(zip(watcher["Arguments"][::2], watcher["Arguments"][1::2]))
            assert arguments["-WakeLogGeneration"] == generation
            assert arguments["-WakeFleetRunId"] == RUN
            assert arguments["-WakeFleetRecordSha256"] == sent["fleet_sha256"]
    assert report["retirement"] == {"state": "stopped", "recorded": True}
