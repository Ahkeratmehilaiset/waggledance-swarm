"""Verify the Limited caller's per-run supervised watcher context."""
import hashlib
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, ROOT


AGENTS = ['codex-tools-1', 'claude-rco-1', 'claude-rco-2', 'fable-5']

DRIVER = r"""
param($Bootstrap, $Supervisor, $Waiter, $InputPath, [switch]$Disabled)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. $Bootstrap
try {
    if ($Disabled) {
        $binding = New-WdSupervisedWatcherContext -FleetDirectory 'missing-and-unreadable'
    } else {
        $data = Get-Content -LiteralPath $InputPath -Raw | ConvertFrom-Json
        $options = @{
            EnableIndexedWake = $true; FleetDirectory = $data.fleet; FleetRunId = $data.run
            FleetRecordSha256 = $data.fleet_sha256; LogGeneration = $data.log
            WatcherSessions = $data.sessions
        }
        $binding = New-WdSupervisedWatcherContext @options

        # Use the supervisor's actual context reader without executing reconcile.
        $ast = [Management.Automation.Language.Parser]::ParseFile($Supervisor, [ref]$null, [ref]$null)
        foreach ($name in 'Read-Utf8SupervisorSnapshot', 'Assert-WdSupervisorPathWithoutReparse', 'Assert-WdExactWatcherAgentSet', 'Get-WdSupervisorIndexedWatchers') {
            $fn = $ast.Find({
                param($node)
                $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -ceq $name
            }, $true)
            if ($null -eq $fn) { throw "Missing context-reader helper $name" }
            . ([ScriptBlock]::Create($fn.Extent.Text))
        }
        . $Waiter
        $context = Get-WdSupervisorIndexedWatchers -ContextPath $binding.WakeWatcherContextPath -ContextSha256 $binding.WakeWatcherContextSha256 -Agents @('codex-tools-1','claude-rco-1','claude-rco-2','fable-5')
        if ($context.Count -ne 4) { throw 'Context reader did not recover four watcher lanes' }
    }
    @{binding=$binding} | ConvertTo-Json -Compress
} catch {
    @{error=$_.Exception.Message} | ConvertTo-Json -Compress
}
"""


@pytest.fixture
def verified_run(tmp_path):
    fleet = tmp_path / 'fixture parent' / 'fleet-1'
    fleet.mkdir(parents=True)
    lanes = []
    sessions = []
    generation = 'c' * 32
    for agent in AGENTS:
        lane = fleet / f'lane {agent}'
        lane.mkdir()
        lanes.append({'agent': agent, 'folder': str(lane)})
        sessions.append({
            'agent': agent, 'fleet_run_id': fleet.name, 'log_generation': generation,
            'session_generation': f'{agent}-reserved-1',
        })
    # The per-run fleet has additional lanes. The supervisor owns exactly four.
    lanes.append({'agent': 'codex-lead-1', 'folder': str(fleet / 'lead')})
    fleet_bytes = json.dumps({
        'schema': 'wd.wake-fleet.v1', 'fleet_run_id': fleet.name, 'lanes': lanes,
    }).encode('ascii')
    (fleet / 'wake-fleet.json').write_bytes(fleet_bytes)
    (fleet / 'wake-log-generation.json').write_text(json.dumps({'generation': generation}), encoding='ascii')
    options = {
        'fleet': str(fleet), 'run': fleet.name, 'fleet_sha256': hashlib.sha256(fleet_bytes).hexdigest(),
        'log': generation, 'sessions': sessions,
    }
    driver = tmp_path / 'context-driver.ps1'
    driver.write_text(DRIVER, encoding='ascii')
    return driver, fleet, options


def write_input(driver, options, name='input'):
    path = driver.parent / f'{name}.json'
    path.write_text(json.dumps(options), encoding='ascii')
    return path


def invoke_context(ps, driver, input_path, *, disabled=False):
    reboot = ROOT / 'ops/windows/reboot'
    command = [
        ps, '-NoProfile', '-NonInteractive', '-File', str(driver),
        str(reboot / 'WdBridgeLimitedBootstrap.ps1'), str(reboot / 'wd_supervisor.ps1'),
        str(ROOT / 'tools/wd_wake_waiter_lease.ps1'), str(input_path),
    ]
    if disabled:
        command.append('-Disabled')
    env = {key: value for key, value in os.environ.items() if key.upper() != 'PSMODULEPATH'}
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


@pytest.mark.skipif(os.name != 'nt', reason='Limited bootstrap runs on Windows')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_context_publication_coalesces_retries(ps, verified_run):
    driver, fleet, options = verified_run
    path = write_input(driver, options)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(invoke_context, ps, driver, path)
        second = pool.submit(invoke_context, ps, driver, path)
        result = first.result()
        assert second.result() == result
    assert 'error' not in result, result
    binding = result['binding']
    context_path = Path(binding['WakeWatcherContextPath'])
    assert context_path == fleet / 'wake-supervised-watchers.json'
    data = context_path.read_bytes()
    timestamp = context_path.stat().st_mtime_ns
    assert hashlib.sha256(data).hexdigest().upper() == binding['WakeWatcherContextSha256']
    payload = json.loads(data)
    assert payload['fleet_run_id'] == options['run']
    assert payload['log_generation'] == options['log']
    assert [row['agent'] for row in payload['lanes']] == AGENTS
    for actual, expected in zip(payload['lanes'], options['sessions'], strict=True):
        assert actual['session_generation'] == expected['session_generation']
        assert actual['lane_directory'] == str(fleet / f"lane {expected['agent']}")

    options['sessions'].reverse()
    assert invoke_context(ps, driver, write_input(driver, options, 'retry')) == result
    assert context_path.stat().st_mtime_ns == timestamp

    options['sessions'][0]['session_generation'] += '-changed'
    reply = invoke_context(ps, driver, write_input(driver, options, 'conflict'))
    assert 'already has a different supervised watcher context' in reply['error']
    assert context_path.read_bytes() == data


@pytest.mark.skipif(os.name != 'nt', reason='Limited bootstrap runs on Windows')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize(('case', 'expected'), [
    ('disabled', None),
    ('missing-tools', 'Missing or ambiguous authoritative watcher session generation: codex-tools-1'),
    ('cross-run', 'Watcher session generation is not bound to this run and log: codex-tools-1'),
    ('cross-log', 'Watcher session generation is not bound to this run and log: codex-tools-1'),
    ('wrong-fleet-directory', 'Fleet directory belongs to another run'),
    ('wrong-fleet-pin', 'Fleet record SHA-256 mismatch'),
    ('wrong-log-record', 'Fleet record or log generation belongs to another run'),
    ('missing-log-record', 'wake-log-generation.json'),
])
def test_context_refuses_unavailable_or_cross_run_inputs(ps, verified_run, case, expected):
    driver, fleet, options = verified_run
    if case == 'missing-tools':
        options['sessions'].pop(0)
    if case == 'cross-run':
        options['sessions'][0]['fleet_run_id'] = 'another-run'
    if case == 'cross-log':
        options['sessions'][0]['log_generation'] = 'a' * 32
    if case == 'wrong-fleet-directory':
        options['run'] = 'another-run'
    if case == 'wrong-fleet-pin':
        options['fleet_sha256'] = '0' * 64
    if case == 'wrong-log-record':
        (fleet / 'wake-log-generation.json').write_text('{"generation":"' + 'a' * 32 + '"}', encoding='ascii')
    if case == 'missing-log-record':
        (fleet / 'wake-log-generation.json').unlink()

    before = set(fleet.iterdir())
    if case == 'disabled':
        reply = invoke_context(ps, driver, driver.parent / 'absent.json', disabled=True)
        assert reply == {'binding': {}}
    else:
        reply = invoke_context(ps, driver, write_input(driver, options))
        assert expected in reply['error']
    assert set(fleet.iterdir()) == before
