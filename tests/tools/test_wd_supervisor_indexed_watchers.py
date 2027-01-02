"""Observe the Limited and supervised child boundaries on a private fleet."""
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, ROOT
from tools.wd_wake_first_publication import publish_first


AGENTS = ['codex-tools-1', 'claude-rco-1', 'claude-rco-2', 'fable-5']

DRIVER = r"""
param($Bootstrap, $PrivateSupervisor, $Context, $Hash, $Case)
$ErrorActionPreference = 'Stop'
. $Bootstrap
$hostPath = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$options = @{
    HostPath = $hostPath; SupervisorScript = $PrivateSupervisor; ConfigPath = $Context
    Apply = $true; TimeoutSeconds = 35
}
if ($Case -cne 'default') {
    $options.WakeWatcherContextPath = $Context
    $options.WakeWatcherContextSha256 = $Hash
}
# The default child must not inherit options left in the caller's environment.
$env:WD_SUPERVISED_WAKE_CONTEXT_PATH = 'stale-context'
$env:WD_SUPERVISED_WAKE_CONTEXT_SHA256 = 'stale-hash'
Invoke-WdBridgeSupervisorOnce @options | ConvertTo-Json -Compress
"""

PRIVATE_SUPERVISOR = r"""
param([switch]$Apply, [switch]$BridgeWorkersOnly, [string]$ConfigPath)
$ErrorActionPreference = 'Stop'
if (-not $Apply -or -not $BridgeWorkersOnly) { throw 'Unexpected bootstrap switches' }
if (-not $env:WD_SUPERVISED_WAKE_CONTEXT_PATH) {
    @{ context = $env:WD_SUPERVISED_WAKE_CONTEXT_PATH; hash = $env:WD_SUPERVISED_WAKE_CONTEXT_SHA256 } |
        ConvertTo-Json -Compress
    exit 0
}
if ($env:WD_SUPERVISED_WAKE_CONTEXT_PATH -cne $ConfigPath) { throw 'Wrong context passed to child' }

$ast = [Management.Automation.Language.Parser]::ParseFile($env:FIXTURE_SUPERVISOR, [ref]$null, [ref]$null)
foreach ($name in @(
    'Read-Utf8SupervisorSnapshot', 'Assert-WdSupervisorPathWithoutReparse',
    'Get-WdSupervisorIndexedWatchers', 'Assert-WdExactWatcherAgentSet', 'Test-WdSupervisorIndexedWatcherReady',
    'Start-WdSupervisorWatcherProcess', 'Invoke-WithChildIdentity',
    'Start-OutOfTaskJobPowerShell', 'ConvertTo-WindowsCommandLineArgument',
    'Test-WdCanonicalWatcherProcess', 'Get-WdPowerShellFileInvocation',
    'Test-WdPowerShellHostOptionToken', 'Test-WdPowerShellSwitchToken',
    'Get-WdPowerShellHostKind', 'Test-WdPowerShellFileSwitchToken',
    'Test-WdEncodedCommandValue', 'ConvertFrom-WdWindowsCommandLine',
    'Initialize-WdSupervisorCommandLineParser', 'Get-WdWatcherReconcileDisposition',
    'Invoke-WdWatcherFleetPlan'
)) {
    $fn = $ast.Find({
        param($node)
        $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -ceq $name
    }, $true)
    if ($null -eq $fn) { throw "Missing supervisor function $name" }
    . ([ScriptBlock]::Create($fn.Extent.Text))
}
. (Join-Path $env:FIXTURE_BUNDLE 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1')

$agents = @('codex-tools-1', 'claude-rco-1', 'claude-rco-2', 'fable-5')
$indexed = Get-WdSupervisorIndexedWatchers -ContextPath $env:WD_SUPERVISED_WAKE_CONTEXT_PATH -ContextSha256 $env:WD_SUPERVISED_WAKE_CONTEXT_SHA256 -Agents $agents
$watcher = Join-Path $env:FIXTURE_BUNDLE 'tools-bootstrap/.agent-bridge/bin/Watch-Bridge.ps1'
$hostPath = Join-Path $PSHOME 'powershell.exe'
$actions = [Collections.Generic.List[string]]::new()
$ids = @{}
$commandLines = @{}
$observedProcesses = @{}

# The Tools sandbox denies WMI Create. Retain the real supervisor's generated
# command line and startup environment, then launch the real private process.
function Invoke-CimMethod {
    [CmdletBinding()]
    param($ClassName, $MethodName, $Arguments)

    $hostToken = (ConvertTo-WindowsCommandLineArgument $hostPath) + ' '
    $line = [string]$Arguments.CommandLine
    if ($ClassName -cne 'Win32_Process' -or $MethodName -cne 'Create' -or
        $Arguments.ProcessStartupInformation.CreateFlags -ne 0x08000400 -or
        -not $line.StartsWith($hostToken, [StringComparison]::Ordinal)) {
        throw 'Unexpected supervisor Win32 launch contract'
    }
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $hostPath
    $info.Arguments = $line.Substring($hostToken.Length)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.EnvironmentVariables.Clear()
    foreach ($entry in $Arguments.ProcessStartupInformation.EnvironmentVariables) {
        $name, $value = $entry -split '=', 2
        $info.EnvironmentVariables[$name] = $value
    }
    $process = [Diagnostics.Process]::Start($info)
    try {
        $commandLines[$process.Id] = $line
        [pscustomobject]@{ReturnValue = 0; ProcessId = $process.Id}
    }
    finally { $process.Dispose() }
}

try {
    foreach ($agent in $agents) {
        Start-WdSupervisorWatcherProcess -HostPath $hostPath -ScriptPath $watcher -Agent $agent -RuntimeRoot $env:FIXTURE_RUNTIME -BundleRoot $env:FIXTURE_BUNDLE -Indexed $indexed[$agent]
        if ($actions[$actions.Count - 1] -notmatch ' pid=([0-9]+) ') { throw 'Missing watcher creation receipt' }
        $ids[$agent] = [int]$Matches[1]
    }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $observed = @(foreach ($agent in $agents) {
        $watcherPid = $ids[$agent]
        do {
            $ready = Test-WdSupervisorIndexedWatcherReady -ProcessId $watcherPid -Agent $agent -Indexed $indexed[$agent]
            if (-not $ready -and $clock.ElapsedMilliseconds -lt 10000) { Start-Sleep -Milliseconds 50 }
        } while (-not $ready -and $clock.ElapsedMilliseconds -lt 10000)
        $live = Get-Process -Id $watcherPid
        try {
            $child = [pscustomobject]@{
                ProcessId = $live.Id; Name = $live.ProcessName + '.exe'
                ExecutablePath = $live.MainModule.FileName; CommandLine = $commandLines[$live.Id]
            }
        } finally { $live.Dispose() }
        $observedProcesses[$agent] = $child
        $match = @{
            Process = $child; ExpectedExecutable = $hostPath; ScriptPath = $watcher
            Agent = $agent; RuntimeRoot = $env:FIXTURE_RUNTIME
        }
        $argsSeen = (Get-WdPowerShellFileInvocation -CommandLine $child.CommandLine -HostKind WindowsPowerShell).arguments
        $leasePath = Join-Path $indexed[$agent].LaneDirectory 'wake-waiter-lease.json'
        $lease = if (Test-Path -LiteralPath $leasePath) { Get-Content -LiteralPath $leasePath -Raw | ConvertFrom-Json }
        @{
            agent = $agent; pid = $watcherPid; ready = $ready; arguments = @($argsSeen | Select-Object -Skip 10)
            lease = $lease; indexed_match = (Test-WdCanonicalWatcherProcess @match -Indexed $indexed[$agent])
            default_match = (Test-WdCanonicalWatcherProcess @match)
            executable_path = $child.ExecutablePath; process_name = $child.Name
        }
    })
    $currentPlans = @(foreach ($watch in $observed) {
        if (-not $watch.indexed_match) { throw ('Unexpected process tuple: ' + ($watch | ConvertTo-Json -Compress -Depth 10)) }
        @{agent = $watch.agent; action = Get-WdWatcherReconcileDisposition -AllCount 1 -ExactCount ([int]$watch.indexed_match)}
    })
    $repeat = Invoke-WdWatcherFleetPlan -Apply -Plans $currentPlans -PrepareAction {} -ReportAction {} -StopAction {
        throw 'A repeat reconcile attempted to stop a watcher'
    } -LaunchAction {
        throw 'A repeat reconcile attempted to launch a duplicate watcher'
    }
    $tools = $indexed['codex-tools-1']
    $wrong = [pscustomobject]@{Arguments = $tools.Arguments.Clone()}
    $wrong.Arguments[7] = 'c' * 32
    $wrongMatch = Test-WdCanonicalWatcherProcess -Process $observedProcesses['codex-tools-1'] -ExpectedExecutable $hostPath -ScriptPath $watcher -Agent 'codex-tools-1' -RuntimeRoot $env:FIXTURE_RUNTIME -Indexed $wrong
    $wrongDisposition = Get-WdWatcherReconcileDisposition -AllCount 1 -ExactCount ([int]$wrongMatch)
    [IO.File]::WriteAllText($tools.ReadyPath, '2026-01-01T00:00:00Z')
    $staleAccepted = Test-WdSupervisorIndexedWatcherReady -ProcessId $ids['codex-tools-1'] -Agent 'codex-tools-1' -Indexed $tools
    @{
        observed = $observed; stale_accepted = $staleAccepted; supervisor_pid = $PID
        repeat_reconcile = $repeat; wrong_generation_disposition = $wrongDisposition
        transport = 'private_process_start_using_supervisor_win32_arguments'
        observed_utc = [datetime]::UtcNow.ToString('o')
        staged_tools_pid_still_alive = [bool](Get-Process -Id $ids['codex-tools-1'] -ErrorAction SilentlyContinue)
    } | ConvertTo-Json -Depth 10 -Compress
} finally {
    Request-WdWakeWaiterStop -Directory $env:FIXTURE_FLEET -FleetRunId 'private-fleet' | Out-Null
}
"""


@pytest.fixture
def private_fleet(tmp_path):
    bundle = tmp_path / 'fixture bundle' / ('a' * 40)
    bin_path = bundle / 'tools-bootstrap/.agent-bridge/bin'
    shutil.copytree(ROOT / '.agent-bridge/bin', bin_path)
    tools = bundle / 'tools-bootstrap/tools'
    tools.mkdir()
    helpers = [tools / name for name in ('wd_wake_waiter_lease.ps1', 'wd_wake_guard.ps1')]
    for path in helpers:
        shutil.copyfile(ROOT / 'tools' / path.name, path)
    wrapper = bundle / 'Invoke-WdBridgePython.ps1'
    wrapper.write_text("throw 'A startup-only fixture cannot invoke the live index'\n", encoding='ascii')
    pinned = [bin_path / 'Watch-Bridge.ps1', wrapper, *helpers]
    manifest = json.dumps({'schema_version': 1, 'files': {
        path.relative_to(bundle).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in pinned
    }}).encode('ascii')
    (bundle / 'deployment-manifest.json').write_bytes(manifest)

    runtime = tmp_path / 'fixture runtime'
    log = runtime / 'shared/events.jsonl'
    log.parent.mkdir(parents=True)
    log.write_bytes(b'{"type":"fixture"}\n')
    fleet = tmp_path / 'private-fleet'
    generation = 'b' * 32
    lanes = []
    for agent in AGENTS:
        lane = fleet / f'lane {agent}'
        lane.mkdir(parents=True)
        lanes.append({'agent': agent, 'lane_directory': str(lane), 'session_generation': f'{agent}-fixture'})
    (fleet / 'wake-fleet.json').write_text(json.dumps({
        'schema': 'wd.wake-fleet.v1', 'fleet_run_id': fleet.name,
        'lanes': [{'agent': lane['agent'], 'folder': lane['lane_directory']} for lane in lanes],
    }), encoding='ascii')
    (fleet / 'wake-log-generation.json').write_text(json.dumps({'generation': generation}), encoding='ascii')

    context = {
        'schema': 'wd.supervised-wake.v1', 'fleet_directory': str(fleet), 'fleet_run_id': fleet.name,
        'log_generation': generation, 'lanes': lanes,
    }
    # The supervisor forwards its whole environment to each watcher it starts, so a paired
    # run id of the process that runs the tests would reach these unpaired watchers.
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(('WD_BRIDGE_', 'AGENT_BRIDGE_'))
           and key.upper() not in ('PSMODULEPATH', 'WD_PAIRED_WAKE_RUN_ID')}
    env.update(
        WD_REBOOT_EXPECTED_MANIFEST_HASH=hashlib.sha256(manifest).hexdigest(),
        WAGGLE_BRIDGE_WAKE_ENABLED='1',
        FIXTURE_BUNDLE=str(bundle), FIXTURE_RUNTIME=str(runtime), FIXTURE_FLEET=str(fleet),
        FIXTURE_SUPERVISOR=str(ROOT / 'ops/windows/reboot/wd_supervisor.ps1'),
    )
    driver = tmp_path / 'limited-driver.ps1'
    driver.write_text(DRIVER, encoding='ascii')
    supervisor = tmp_path / 'private-supervisor.ps1'
    supervisor.write_text(PRIVATE_SUPERVISOR, encoding='ascii')
    return driver, supervisor, context, env


@pytest.mark.skipif(os.name != 'nt', reason='Requires the Windows PowerShell supervisor boundary')
def test_private_fleet_does_not_pass_on_an_inherited_paired_run_id(monkeypatch, request):
    # Setup only, no shell is started. The fixture is requested after the variable is set.
    monkeypatch.setenv('WD_PAIRED_WAKE_RUN_ID', 'unrelated-launcher-run')
    env = request.getfixturevalue('private_fleet')[3]
    assert 'WD_PAIRED_WAKE_RUN_ID' not in {key.upper() for key in env}


@pytest.mark.skipif(os.name != 'nt', reason='Requires the Windows PowerShell supervisor boundary')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case', ['indexed', 'default', 'wrong-hash', 'shared-lane'])
def test_private_limited_supervisor_watchers(ps, private_fleet, case):
    driver, supervisor, context, env = private_fleet
    context_path = driver.parent / 'watcher context.json'
    if case == 'indexed':
        fleet = Path(context['fleet_directory'])
        path = fleet / 'wake-fleet.json'
        log = Path(env['FIXTURE_RUNTIME']) / 'shared/events.jsonl'
        first = publish_first(fleet, log)['boundary']['log']
        record = json.loads(path.read_bytes())
        record['index_publication'] = 'wd.wake-index-state.v1'
        record['startup_cursor'] = {'offset': first['offset'], 'file_identity': first['file_identity'], 'generation': None}
        path.write_text(json.dumps(record), encoding='ascii')
        context['fleet_record_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
    if case == 'shared-lane':
        context['lanes'][1]['lane_directory'] = context['lanes'][0]['lane_directory']
    data = json.dumps(context).encode('ascii')
    context_path.write_bytes(data)
    digest = '0' * 64 if case == 'wrong-hash' else hashlib.sha256(data).hexdigest()
    bootstrap = ROOT / 'ops/windows/reboot/WdBridgeLimitedBootstrap.ps1'
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(driver), str(bootstrap), str(supervisor),
         str(context_path), digest, case],
        env=env, capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    run = json.loads(result.stdout)
    assert not run['timed_out']
    if case in ('wrong-hash', 'shared-lane'):
        assert run['exit_code'] != 0
        assert ('context hash mismatch' if case == 'wrong-hash' else 'not unique and registered') in run['error_text']
        assert not list(Path(context['fleet_directory']).glob('*/wake-waiter.lock'))
        return

    assert run['exit_code'] == 0, run
    reply = json.loads(run['lines'][0])
    if case == 'default':
        assert not reply['context'] and not reply['hash']
        return
    (driver.parent / 'supervisor-observation.json').write_text(json.dumps(reply), encoding='utf-8')
    assert reply['supervisor_pid'] == run['process_id']
    assert len({item['pid'] for item in reply['observed']}) == len(AGENTS)
    assert reply['repeat_reconcile'] is True
    assert reply['wrong_generation_disposition'] == 'conflict'
    assert not reply['stale_accepted']
    assert reply['staged_tools_pid_still_alive']
    for actual, expected in zip(reply['observed'], context['lanes'], strict=True):
        assert actual['agent'] == expected['agent']
        assert actual['pid'] != reply['supervisor_pid']
        assert actual['ready'] is True, actual
        assert actual['indexed_match'] is True and actual['default_match'] is False
        assert actual['lease']['pid'] == actual['pid']
        assert actual['lease']['session_generation'] == expected['session_generation']
        assert actual['arguments'][:-4] == [
            '-WakeFleetDirectory', context['fleet_directory'],
            '-WakeLaneDirectory', expected['lane_directory'],
            '-WakeFleetRunId', context['fleet_run_id'],
            '-WakeLogGeneration', context['log_generation'],
            '-WakeSessionGeneration', expected['session_generation'],
        ]
        assert actual['arguments'][-4] == '-ReadyPath'
        assert actual['arguments'][-2:] == ['-WakeFleetRecordSha256', context['fleet_record_sha256']]

@pytest.mark.skipif(os.name != 'nt', reason='Requires the Windows supervisor boundary')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_paired_native_monitor_ownership(ps, private_fleet):
    driver, _, context, env = private_fleet
    fleet_file = Path(context['fleet_directory']) / 'wake-fleet.json'
    record = json.loads(fleet_file.read_bytes())
    log = Path(env['FIXTURE_RUNTIME']) / 'shared/events.jsonl'
    boundary = publish_first(fleet_file.parent, log)['boundary']['log']
    record['startup_cursor'] = {'offset': boundary['offset'], 'file_identity': boundary['file_identity'], 'generation': None}
    record['index_publication'] = 'wd.wake-index-state.v1'
    context['lanes'][1]['session_generation'] = context['fleet_run_id']
    record['lanes'][1]['wake_owner'] = 'native_monitor'
    fleet_file.write_text(json.dumps(record), encoding='ascii')
    context['fleet_record_sha256'] = hashlib.sha256(fleet_file.read_bytes()).hexdigest()
    context_path = driver.parent / 'owner.json'
    context_path.write_text(json.dumps(context), encoding='ascii')
    probe = driver.parent / 'ownership.ps1'
    setup = PRIVATE_SUPERVISOR[PRIVATE_SUPERVISOR.index('$ast ='):PRIVATE_SUPERVISOR.index('$watcher =')]
    probe.write_text("$ErrorActionPreference='Stop'\n" + setup + r"""
$native = @($agents | Where-Object { $indexed[$_].NativeMonitorOwner })
$indexedWatchers = $indexed
$watcherConflictRoot = $env:FIXTURE_FLEET
$guards = @($ast.FindAll({
    param($node)
    $node -is [Management.Automation.Language.IfStatementAst] -and
    $node.Clauses[0].Item1.Extent.Text -eq '$indexedWatchers.ContainsKey($agent) -and $indexedWatchers[$agent].NativeMonitorOwner'
}, $true))
if ($guards.Count -ne 2) { throw 'Expected both planning and verification ownership checks' }
foreach ($guard in $guards) {
    $checkGuard = [scriptblock]::Create('foreach ($agent in $native) {' + $guard.Extent.Text +
        '; throw "Supervisor continued past native Monitor reservation" }')
    $allAgentWatchers = $allVerifiedAgentWatchers = @()
    & $checkGuard
    $allAgentWatchers = $allVerifiedAgentWatchers = @(100)
    try { & $checkGuard; throw 'Missing watcher conflict' }
    catch { if ($_.Exception.Message -notmatch 'Cannot hand|conflict after') { throw } }
}
@{native=$native; tools=$indexed['codex-tools-1'].NativeMonitorOwner} | ConvertTo-Json -Compress
""", encoding='ascii')

    def check():
        env['WD_SUPERVISED_WAKE_CONTEXT_PATH'] = str(context_path)
        env['WD_SUPERVISED_WAKE_CONTEXT_SHA256'] = hashlib.sha256(context_path.read_bytes()).hexdigest()
        return subprocess.run([ps, '-NoProfile', '-NonInteractive', '-File', str(probe)],
                              env=env, text=True, capture_output=True, timeout=20)

    result = check()
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'native': ['claude-rco-1'], 'tools': False}
    context['lanes'][1]['session_generation'] = 'retained-session'
    context_path.write_text(json.dumps(context), encoding='ascii')
    result = check()
    assert result.returncode != 0 and 'native Monitor reservation' in result.stderr
    context['lanes'][1]['session_generation'] = context['fleet_run_id']
    del context['fleet_record_sha256']
    context_path.write_text(json.dumps(context), encoding='ascii')
    result = check()
    assert result.returncode != 0 and 'native Monitor reservation' in result.stderr
