# SPDX-License-Identifier: Apache-2.0
"""Exercise the fleet launcher's generation publication with an isolated bundle."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "ops/windows/reboot/start-wd-all.ps1"


def test_fleet_generation_precedes_consumers_and_follows_dry_run():
    source = LAUNCHER.read_text(encoding="utf-8")
    publish = source.index("  Initialize-WdFleetWakeGeneration -BundleRoot")
    assert source.index("DRY RUN: no updates") < source.index("$mutexAcquired = Enter-WdFleetRebootMutex") < publish
    assert publish < source.index("$conversationProcess = Start-WdBridgeConversationWindow")
    assert "WakeFleetPath=(Join-Path $handshakeDirectory 'wake-fleet.json')" in source[publish:]
    assert publish < source.index("foreach ($state in $laneStates)", publish)


@pytest.mark.skipif(os.name != "nt", reason="Windows fleet launcher")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
@pytest.mark.parametrize("workers_enabled", [True, False])
@pytest.mark.parametrize("route", ["indexed", "canonical_explicit", "canonical_automatic"])
def test_fleet_publishes_only_from_pinned_bundle(host, workers_enabled, route, tmp_path):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    tools = tmp_path / "bundle/tools-bootstrap/tools"
    tools.mkdir(parents=True)
    env = {**os.environ, "WD_FIXTURE": str(tmp_path), "WD_LAUNCHER": str(LAUNCHER), "WD_ROUTE": route}
    for label, name in (("GUARD", "wd_wake_guard.ps1"), ("LEASE", "wd_wake_waiter_lease.ps1")):
        data = (ROOT / "tools" / name).read_bytes()
        (tools / name).write_bytes(data)
        env["WD_" + label] = hashlib.sha256(data).hexdigest().upper()
    bundle = tools.parents[1]
    pins = {}
    for name in ("WdWorkerLanes.ps1", "WdWakeFleetRoster.ps1", "start-wd-worker-lane.ps1", "wd-worker-lanes.json", "wd-fleet.json",
                 "WdSupervisedWatcherReservations.ps1", "WdBridgeLimitedBootstrap.ps1"):
        data = (LAUNCHER.parent / name).read_bytes()
        if name in {"wd-fleet.json", "wd-worker-lanes.json"}:
            config = json.loads(data)
            lanes = list(config["lanes"])
            if name == "wd-fleet.json":
                lanes.append(config["tools_supervisor"])
            else:
                config["enabled"] = workers_enabled
            for lane in lanes:
                worktree = tmp_path / "worktrees" / lane["agent"]
                (worktree / ".codex-audit").mkdir(parents=True)
                lane["worktree"] = str(worktree)
            data = json.dumps(config).encode()
        (bundle / name).write_bytes(data)
        pins[name] = hashlib.sha256(data).hexdigest().upper()
    for name in ("BridgeLogReader.ps1", "BridgeIncrementalReader.ps1"):
        data = (ROOT / ".agent-bridge/bin" / name).read_bytes()
        relative = "tools-bootstrap/.agent-bridge/bin/" + name
        target = bundle / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        pins[relative] = hashlib.sha256(data).hexdigest().upper()
    monitor = "tools-bootstrap/.agent-bridge/bin/Monitor-AgentBridge.ps1"
    parameters = ["WakeFleetDirectory", "WakeLaneDirectory", "WakeFleetRunId",
                  "WakeLogGeneration", "WakeSessionGeneration"]
    if workers_enabled:
        parameters.append("WakeFleetRecordSha256")
    data = ("param(" + ",".join("[string]$" + p for p in parameters) + ")\nthrow 'unexpected execution'").encode()
    (bundle / monitor).write_bytes(data)
    pins[monitor] = hashlib.sha256(data).hexdigest()
    # Capture the records at the transport boundary and write them with the real
    # parent-side writer, as the Limited parent does; the real pipe is exercised by
    # test_wd_wake_restore_channel with separate PowerShell processes.
    env["WD_RESTORE_LIBRARY"] = str(LAUNCHER.parent / "WdWakeRestoreChannel.ps1")
    stub = b"""
. $env:WD_RESTORE_LIBRARY
function Send-WdWakeRestoreContext($Name, $ParentProcessId, $ContextSha256, $LogGenerationRecord, $FleetRecord,
    $WatcherContext, $TimeoutMilliseconds, $ReadyFrameTimeoutMilliseconds, [switch]$ReturnRoute) {
    if ($Name -cne 'fixture-channel' -or $ParentProcessId -ne 1729 -or $TimeoutMilliseconds -ne 10000 -or
        $ReadyFrameTimeoutMilliseconds -ne 340000 -or !$ReturnRoute) {
        throw 'Incorrect restore channel'
    }
    $run = Join-Path $env:WD_FIXTURE 'paired'
    if (Test-Path -LiteralPath $run) { throw 'The elevated child wrote into the run directory' }
    [IO.File]::WriteAllText((Join-Path $env:WD_FIXTURE 'sent.sha256'), $ContextSha256)
    Write-WdWakeRestoreRecords -FleetDirectory $run -FleetRunId 'paired' -ContextSha256 $ContextSha256 `
        -LogGenerationRecord $LogGenerationRecord -FleetRecord $FleetRecord -WatcherContext $WatcherContext
    if ($env:WD_ROUTE -like 'canonical*') { return 'canonical' }
    return 'indexed'
}
"""
    (bundle / "WdWakeRestoreChannel.ps1").write_bytes(stub)
    pins["WdWakeRestoreChannel.ps1"] = hashlib.sha256(stub).hexdigest()
    manifest = json.dumps({"files": pins}).encode()
    env["WD_WORKER_PIN"] = pins["WdWakeFleetRoster.ps1"]
    (bundle / "deployment-manifest.json").write_bytes(manifest)
    env["WD_FIXTURE_MANIFEST_HASH"] = hashlib.sha256(manifest).hexdigest()
    (tmp_path / "log").mkdir()
    first_line = b'{"type":"fixture"}\n' if workers_enabled else b''
    (tmp_path / "log/events.jsonl").write_bytes(first_line + b'{"partial":')
    script = r"""
$ErrorActionPreference = 'Stop'
$tree = [Management.Automation.Language.Parser]::ParseFile($env:WD_LAUNCHER,[ref]$null,[ref]$null)
foreach ($name in 'Assert-WdFleetPathWithoutReparse','Initialize-WdFleetWakeGeneration') {
    $fn = $tree.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq $name},$true)
    if (!$fn) {throw "missing $name"}
    . ([scriptblock]::Create($fn.Extent.Text))
}
$bundle = Join-Path $env:WD_FIXTURE 'bundle'
$guard = 'tools-bootstrap/tools/wd_wake_guard.ps1'
$lease = 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
$pins = [pscustomobject]@{$guard=$env:WD_GUARD; $lease=$env:WD_LEASE}
$worker = 'WdWakeFleetRoster.ps1'
$pins | Add-Member -NotePropertyName $worker -NotePropertyValue $env:WD_WORKER_PIN
$manifest = Get-Content -Raw (Join-Path $bundle 'deployment-manifest.json') | ConvertFrom-Json
foreach ($lib in 'WdWorkerLanes.ps1', 'WdSupervisedWatcherReservations.ps1', 'WdBridgeLimitedBootstrap.ps1', 'WdWakeRestoreChannel.ps1',
    'tools-bootstrap/.agent-bridge/bin/BridgeLogReader.ps1','tools-bootstrap/.agent-bridge/bin/BridgeIncrementalReader.ps1',
    'tools-bootstrap/.agent-bridge/bin/Monitor-AgentBridge.ps1') {
    $pins | Add-Member -NotePropertyName $lib -NotePropertyValue $manifest.files.$lib
}
$boot = @{BundleRoot=$bundle; FilePins=$pins; HandshakeDirectory=(Join-Path $env:WD_FIXTURE 'run-one'); LogDirectory=(Join-Path $env:WD_FIXTURE 'log')}
$boot.ExpectedManifestHash = $env:WD_FIXTURE_MANIFEST_HASH
$boot.BootStartedUtc = [datetime]::UtcNow
$boot.SupervisedLaneStates = @((Get-Content -Raw (Join-Path $bundle 'wd-fleet.json') | ConvertFrom-Json).lanes |
    ForEach-Object { [pscustomobject]@{lane=$_; live=@()} })
$boot.AttestationPaths = @{}
$boot.HandshakeDirectory = Join-Path $env:WD_FIXTURE 'paired'
$target = $boot.SupervisedLaneStates | Where-Object { $_.lane.agent -eq 'fable-5' }
$self = [Diagnostics.Process]::GetCurrentProcess()
try {
    $target.live = @([pscustomobject]@{
        ProcessId = $self.Id
        CreationDate = $self.StartTime.ToUniversalTime()
        CommandLine = [Environment]::CommandLine
    })
} finally { $self.Dispose() }
# Exercise the retained path with the test host's real PID and lifetime.
function Test-LaneGenerationAttestation($Lane,$Process) {
    return ($fixtureAttested -and $Lane.agent -ceq 'fable-5' -and $Process.ProcessId -eq $PID)
}
function Get-NamedCommandLineArgumentValue($CommandLine,$Name) {
    if ($Name -cne 'RunId' -or $CommandLine -cne $target.live[0].CommandLine) { throw 'Wrong retained process' }
    return 'prior-run'
}
$boot.RestoreChannel = @{RunId='paired'; Name='fixture-channel'; ParentProcessId=1729; TimeoutMilliseconds=10000; ReadyFrameTimeoutMilliseconds=340000}
$fixtureAttested = $false
$failed = $false
try { Initialize-WdFleetWakeGeneration @boot } catch { $failed = $_ -like '*unique attested launcher*' }
if (!$failed -or (Test-Path $boot.HandshakeDirectory)) {throw 'Bad retained evidence produced a run'}
$fixtureAttested = $true
$boot.RestoreChannel.RunId='another-run'
$failed = $false
try { Initialize-WdFleetWakeGeneration @boot } catch { $failed = $_ -like '*matching paired fleet run*' }
if (!$failed -or (Test-Path $boot.HandshakeDirectory)) {throw 'Accepted mismatched restore channel'}
$boot.RestoreChannel.RunId = 'paired'
foreach ($lib in $guard,$lease,$worker,'WdWorkerLanes.ps1','WdSupervisedWatcherReservations.ps1', 'WdBridgeLimitedBootstrap.ps1', 'WdWakeRestoreChannel.ps1',
    'tools-bootstrap/.agent-bridge/bin/Monitor-AgentBridge.ps1') {
    $priorPin = $pins.$lib
    $pins.$lib = '0' * 64
    $failed = $false
    try { Initialize-WdFleetWakeGeneration @boot } catch { $failed = $_ -like '*hash mismatch*' }
    if (!$failed -or (Test-Path $boot.HandshakeDirectory)) {throw 'Unverified paired helper accepted'}
    $pins.$lib = $priorPin
}
$boot.CanonicalWake = $env:WD_ROUTE -ceq 'canonical_explicit'
$nativePins = Initialize-WdFleetWakeGeneration @boot
$pinResult = @{has_pins=[bool]$nativePins}
if ($nativePins) { $pinResult.pins = $nativePins }
[string]$pinJson = $pinResult | ConvertTo-Json -Compress
[IO.File]::WriteAllText((Join-Path $env:WD_FIXTURE 'native-pins.json'), $pinJson)
$file = Join-Path $boot.HandshakeDirectory 'wake-log-generation.json'
$record = [IO.File]::ReadAllText($file) | ConvertFrom-Json
if ($record.generation -cnotmatch '^[0-9a-f]{32}$') {throw 'bad generation'}
. (Join-Path $bundle $lease)
$toolsFolder = [IO.Path]::Combine($env:WD_FIXTURE, 'worktrees', 'codex-tools-1', '.codex-audit')
$session = Open-WdWakeWaiterLease -Directory $toolsFolder -Agent 'codex-tools-1' -FleetRunId 'paired' `
    -FleetDirectory $boot.HandshakeDirectory -SessionGeneration 'fixture-session'
try {
    if ($session.LogGeneration -cne $record.generation) {throw 'Tools waiter opened a different log generation'}
} finally { $session.Lock.Dispose() }
$failed = $false
try { Initialize-WdFleetWakeGeneration @boot } catch { $failed = $true }
if (!$failed -or ([IO.File]::ReadAllText($file)|ConvertFrom-Json).generation -cne $record.generation) {throw 'replaced an existing run'}

"""
    proc = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                          env=env, capture_output=True, text=True, timeout=40)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (tmp_path / "log/events.jsonl").read_bytes() == first_line + b'{"partial":'
    paired = json.loads((tmp_path / "paired/wake-fleet.json").read_bytes())
    assert paired["startup_cursor"]["offset"] == len(first_line)
    assert paired["startup_cursor"]["file_identity"].startswith("windows-v1:")
    fleet = paired
    assert fleet["schema"] == "wd.wake-fleet.v1"
    assert fleet["fleet_run_id"] == "paired"
    assert fleet["boot_started_utc"].endswith("Z")
    expected = []
    for name in ("wd-fleet.json", "wd-worker-lanes.json"):
        if name == "wd-worker-lanes.json" and not workers_enabled:
            continue
        config = json.loads((bundle / name).read_bytes())
        lanes = list(config["lanes"])
        if name == "wd-fleet.json":
            lanes.append(config["tools_supervisor"])
        for lane in lanes:
            expected.append({"agent": lane["agent"], "folder": str(Path(lane["worktree"]) / ".codex-audit")})
    assert [{"agent": lane["agent"], "folder": lane["folder"]} for lane in fleet["lanes"]] == expected
    context_bytes = (tmp_path / "paired/wake-supervised-watchers.json").read_bytes()
    assert (tmp_path / "sent.sha256").read_text() == hashlib.sha256(context_bytes).hexdigest().upper()
    context = json.loads(context_bytes)
    generation = json.loads((tmp_path / "paired/wake-log-generation.json").read_bytes())["generation"]
    assert ("index_publication" in paired) == (route != "canonical_explicit")
    expected_owners = ["claude-rco-1", "claude-rco-2"] if workers_enabled and route != "canonical_explicit" else []
    assert {row["agent"]: row["wake_owner"] for row in paired["lanes"] if "wake_owner" in row} == {
        agent: "native_monitor" for agent in expected_owners
    }
    result = json.loads((tmp_path / "native-pins.json").read_bytes())
    if route == "indexed":
        assert result["has_pins"] is True
        native_pins = result["pins"]
        assert sorted(native_pins.pop("NativeMonitorAgents")) == expected_owners
        assert native_pins == {
            "FleetRecordSha256": hashlib.sha256((tmp_path / "paired/wake-fleet.json").read_bytes()).hexdigest().upper(),
            "LogGeneration": generation,
        }
    else:
        assert result == {"has_pins": False}
    assert context["fleet_record_sha256"] == hashlib.sha256((tmp_path / "paired/wake-fleet.json").read_bytes()).hexdigest().upper()
    assert context["fleet_run_id"] == "paired" and context["log_generation"] == generation
    reservation = hashlib.sha256(f"wd-watcher-codex-tools-1.v1/paired/{generation}".encode()).hexdigest()
    assert {row["agent"]: row["session_generation"] for row in context["lanes"]} == {
        "codex-tools-1": f"wd-watcher-codex-tools-1-{reservation}",
        "claude-rco-1": "paired", "claude-rco-2": "paired", "fable-5": "prior-run",
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows viewer launcher")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_viewer_child_receives_fleet_path_and_manifest_anchor(host, tmp_path):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    fixture = tmp_path / "fleet with spaces"
    fixture.mkdir()
    viewer = fixture / "viewer.ps1"
    viewer.write_text(r"""
param([string]$RuntimeRoot, [string]$ReaderPath, [string]$WakeFleetPath)
$observation = @{fleet=$WakeFleetPath; anchor=$env:WD_REBOOT_EXPECTED_MANIFEST_HASH}
[IO.File]::WriteAllText((Join-Path $RuntimeRoot 'seen.json'), ($observation | ConvertTo-Json))
""")
    (fixture / "reader.ps1").touch()
    roster = fixture / "wake-fleet.json"
    roster.touch()
    anchor = "A8" * 32
    script = r"""
$ErrorActionPreference = 'Stop'
$tree = [Management.Automation.Language.Parser]::ParseFile($env:WD_LAUNCHER,[ref]$null,[ref]$null)
$fn = $tree.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -ceq 'Start-WdBridgeConversationWindow'},$true)
. ([scriptblock]::Create($fn.Extent.Text))
function Start-Process($FilePath, $ArgumentList, $WindowStyle, [switch]$PassThru) {
    Microsoft.PowerShell.Management\Start-Process -FilePath $FilePath -ArgumentList $ArgumentList -WindowStyle Hidden -PassThru
}
$d = $env:WD_FIXTURE
$proc = Start-WdBridgeConversationWindow -HostExecutable $env:WD_CHILD_HOST -ViewerPath (Join-Path $d 'viewer.ps1') `
    -ReaderPath (Join-Path $d 'reader.ps1') -RuntimeRoot $d -WakeFleetPath (Join-Path $d 'wake-fleet.json')
if (!$proc.WaitForExit(15000) -or $proc.ExitCode -ne 0) {throw 'fixture viewer failed'}
"""
    env = {**os.environ, "WD_FIXTURE": str(fixture), "WD_LAUNCHER": str(LAUNCHER),
           "WD_CHILD_HOST": executable, "WD_REBOOT_EXPECTED_MANIFEST_HASH": anchor}
    proc = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                          env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads((fixture / "seen.json").read_bytes()) == {"fleet": str(roster), "anchor": anchor}


@pytest.mark.skipif(os.name != "nt", reason="Windows fleet launcher")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_terminal_passes_original_pins_only_to_new_native_owners(host):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    source = LAUNCHER.read_text(encoding="utf-8-sig")
    start = source.index("  $launched = @()", source.index("  $launchStartedUtc ="))
    loop = source[start:source.index("  if ($launched.Count -gt 0)", start)]
    script = r"""
$ErrorActionPreference='Stop'
function Write-Host { }
function Join-WdTerminalArguments($Arguments) { return $Arguments -join ' ' }
function Start-Process($FilePath,$ArgumentList,[switch]$PassThru) { $script:commands += $ArgumentList }
$ExternalSessionsPath=''
$pins=@{FleetRecordSha256='F'*64; LogGeneration='a'*32; NativeMonitorAgents=@('fable-5')}
$laneStates=@(
    [pscustomobject]@{native_lead=$true; lane=@{agent='codex-lead-1';worktree='C:\lead'}; live=@()}
    [pscustomobject]@{native_lead=$false; lane=@{agent='fable-5';worktree='C:\fable'}; live=@()}
    [pscustomobject]@{native_lead=$false; lane=@{agent='gemini-build-1';worktree='C:\gemini'}; live=@()}
)
$manifest=@{lanes=@($laneStates[0].lane,$laneStates[1].lane)}
foreach ($mode in 'paired-indexed','paired-canonical','direct') {
    $script:commands=@()
    $wdLimitedOwnsPublisher=$mode -ne 'direct'
    $nativeWakePins=if ($mode -eq 'paired-indexed') {$pins}
    __LOOP__
    $expected='-WakeFleetRecordSha256 '+$pins.FleetRecordSha256+' -WakeLogGeneration '+$pins.LogGeneration
    if ($commands.Count -ne 3 -or $commands[2].Contains('-Wake') -or
        $commands[2].Contains('-PairedWakeControl') -or
        $commands[0].Contains('-PairedWakeControl') -ne $wdLimitedOwnsPublisher -or
        $commands[1].Contains('-PairedWakeControl') -ne $wdLimitedOwnsPublisher -or
        $commands[0].Contains($expected) -ne [bool]$nativeWakePins -or
        $commands[1].Contains($expected) -ne [bool]$nativeWakePins) {
        throw 'Terminal passed unexpected wake arguments'
    }
}
$laneStates[0].live=@('retained')
$laneStates[1].live=@('retained')
$nativeWakePins=$pins
$script:commands=@()
__LOOP__
if ($commands.Count -ne 1 -or !$commands[0].Contains('gemini-build-1') -or $commands[0].Contains('-Wake')) {
    throw 'Retained native lane was relaunched'
}
"""
    proc = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script.replace("__LOOP__", loop)],
                          text=True, capture_output=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
