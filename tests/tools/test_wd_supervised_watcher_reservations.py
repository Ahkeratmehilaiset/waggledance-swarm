"""Exercise watcher identity ownership without starting a fleet."""
import hashlib
import json
import os
import subprocess

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, ROOT


AGENTS = ['claude-rco-1', 'claude-rco-2', 'fable-5']

DRIVER = r"""
param($Reservations, $Bootstrap, $OptionsPath, $Case)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. $Reservations
. $Bootstrap

$data = Get-Content -LiteralPath $OptionsPath -Raw | ConvertFrom-Json
$plans = @($data.plans)
$retained = @()
if ($Case -in @('retained','missing-retained','wrong-session','wrong-uuid','wrong-start','missing-process','shared-pid','duplicate-evidence','planned-with-evidence')) {
    $process = Get-Process -Id $PID
    try { $started = $process.StartTime.ToUniversalTime().ToString('o') }
    finally { $process.Dispose() }
    $plans[0].mode = 'retained'
    $plans[0].session_id = 'retained-lane-session'
    $row = [pscustomobject]@{
        agent = $plans[0].agent; agent_uuid = $plans[0].agent_uuid; session_id = $plans[0].session_id
        pid = $PID; process_start_utc = $started
    }
    $retained = @($row)
    switch ($Case) {
        'missing-retained' { $retained = @() }
        'wrong-session' { $row.session_id = 'different-session' }
        'wrong-uuid' { $row.agent_uuid = $plans[1].agent_uuid }
        'wrong-start' { $row.process_start_utc = [datetime]::Parse($started).ToUniversalTime().AddSeconds(-1).ToString('o') }
        'missing-process' { $row.pid = [int]::MaxValue }
        'duplicate-evidence' { $retained += $row }
        'planned-with-evidence' { $plans[0].mode = 'planned'; $plans[0].session_id = $data.run }
        'shared-pid' {
            $plans[1].mode = 'retained'
            $plans[1].session_id = 'second-retained-session'
            $retained += [pscustomobject]@{
                agent = $plans[1].agent; agent_uuid = $plans[1].agent_uuid; session_id = $plans[1].session_id
                pid = $PID; process_start_utc = $started
            }
        }
    }
}
if ($Case -ceq 'duplicate-plan') { $plans[1] = $plans[0] }
if ($Case -ceq 'wrong-planned-run') { $plans[0].session_id = 'another-run' }

try {
    $records = @(Get-WdSupervisedWatcherReservations -FleetRunId $data.run -LogGeneration $data.log -InteractivePlans $plans -RetainedEvidence $retained)
    [array]::Reverse($plans)
    $retry = @(Get-WdSupervisedWatcherReservations -FleetRunId $data.run -LogGeneration $data.log -InteractivePlans $plans -RetainedEvidence $retained)
    $context = New-WdSupervisedWatcherContext -EnableIndexedWake -FleetDirectory $data.directory -FleetRunId $data.run -FleetRecordSha256 $data.fleet_hash -LogGeneration $data.log -WatcherSessions $records
    @{records=$records; retry=$retry; context=$context; checked_pid=$PID} | ConvertTo-Json -Compress -Depth 10
} catch {
    @{error=$_.Exception.Message} | ConvertTo-Json -Compress
}
"""


@pytest.fixture
def reservation_inputs(tmp_path):
    fleet = tmp_path / 'fixture parent' / 'fleet-1'
    fleet.mkdir(parents=True)
    lanes = []
    for agent in ['codex-tools-1', *AGENTS]:
        folder = fleet / agent
        folder.mkdir()
        lanes.append({'agent': agent, 'folder': str(folder)})
    data = json.dumps({
        'schema': 'wd.wake-fleet.v1', 'fleet_run_id': fleet.name, 'lanes': lanes,
    }).encode('ascii')
    (fleet / 'wake-fleet.json').write_bytes(data)
    plans = [{'agent': agent, 'agent_uuid': f'{index:08x}-1111-2222-3333-444444444444',
              'mode': 'planned', 'session_id': fleet.name} for index, agent in enumerate(AGENTS, 1)]
    options = {
        'run': fleet.name, 'log': 'e' * 32, 'plans': plans, 'directory': str(fleet),
        'fleet_hash': hashlib.sha256(data).hexdigest(),
    }
    driver = tmp_path / 'reservation-driver.ps1'
    driver.write_text(DRIVER, encoding='ascii')
    return driver, fleet, options


def invoke_reservations(ps, driver, fleet, options, case):
    (fleet / 'wake-log-generation.json').write_text(json.dumps({'generation': options['log']}), encoding='ascii')
    input_path = driver.parent / 'input.json'
    input_path.write_text(json.dumps(options), encoding='ascii')
    reboot = ROOT / 'ops/windows/reboot'
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(driver),
         str(reboot / 'WdSupervisedWatcherReservations.ps1'), str(reboot / 'WdBridgeLimitedBootstrap.ps1'),
         str(input_path), case],
        env={key: value for key, value in os.environ.items() if key.upper() != 'PSMODULEPATH'},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


@pytest.mark.skipif(os.name != 'nt', reason='Limited bootstrap runs on Windows')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case', ['planned', 'retained'])
def test_reservations_feed_the_context_producer(ps, reservation_inputs, case):
    driver, fleet, options = reservation_inputs
    reply = invoke_reservations(ps, driver, fleet, options, case)
    assert 'error' not in reply, reply
    records = reply['records']
    assert records == reply['retry']
    assert [row['agent'] for row in records] == ['codex-tools-1', *AGENTS]
    material = f"wd-watcher-codex-tools-1.v1/{options['run']}/{options['log']}".encode()
    assert records[0]['session_generation'] == f"wd-watcher-codex-tools-1-{hashlib.sha256(material).hexdigest()}"
    assert all(row['fleet_run_id'] == options['run'] and row['log_generation'] == options['log'] for row in records)
    assert records[1]['session_generation'] == ('retained-lane-session' if case == 'retained' else options['run'])
    assert all(row['session_generation'] == options['run'] for row in records[2:])

    context = json.loads((fleet / 'wake-supervised-watchers.json').read_bytes())
    assert [row['session_generation'] for row in context['lanes']] == [row['session_generation'] for row in records]


@pytest.mark.skipif(os.name != 'nt', reason='Limited bootstrap runs on Windows')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize(('case', 'expected'), [
    ('missing-retained', 'Missing or ambiguous retained launcher evidence'),
    ('duplicate-evidence', 'Missing or ambiguous retained launcher evidence'),
    ('wrong-session', 'Retained launcher evidence does not bind this watcher identity'),
    ('wrong-uuid', 'Retained launcher evidence does not bind this watcher identity'),
    ('shared-pid', 'Retained launcher evidence does not bind this watcher identity'),
    ('wrong-start', 'Retained launcher lifetime differs from attestation'),
    ('missing-process', 'Retained launcher is unavailable'),
    ('planned-with-evidence', 'Planned watcher has a cross-run or retained identity'),
    ('wrong-planned-run', 'Planned watcher has a cross-run or retained identity'),
    ('duplicate-plan', 'Missing or ambiguous watcher plan'),
])
def test_bad_identity_stops_before_context_publication(ps, reservation_inputs, case, expected):
    driver, fleet, options = reservation_inputs
    assert expected in invoke_reservations(ps, driver, fleet, options, case)['error']
    assert not (fleet / 'wake-supervised-watchers.json').exists()
