"""Exercise the actual session helper and its background watcher process."""
import hashlib
import json
import os
import shutil
import subprocess

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, ROOT


DRIVER = r"""
param($Starter, $Repo, $Runtime, $Fleet, $Lane, $Generation, $Case)
$ErrorActionPreference = 'Stop'
$options = @{
    Agent = 'codex-fixture'; RepoRoot = $Repo; RuntimeRoot = $Runtime
    RunId = 'bootstrap-fixture'; SkipLiveness = $true; SkipBridgeRead = $true
    SkipGitStatus = $true; SkipHeartbeatJob = $true
}
if ($Case -cne 'legacy') {
    $options.WakeFleetDirectory = $Fleet
    $options.WakeLaneDirectory = $Lane
    $options.WakeFleetRunId = 'fleet-fixture'
    $options.WakeLogGeneration = $Generation
    $options.WakeSessionGeneration = 'watcher-fixture'
}
if ($Case -ceq 'skip') { $options.SkipWakeWatcher = $true }
if ($Case -ceq 'wrong-generation') { $options.WakeLogGeneration = 'e' * 32 }
if ($Case -ceq 'incomplete') { $options.Remove('WakeSessionGeneration') }

try {
    $result = & $Starter @options
    $leasePath = Join-Path $Lane 'wake-waiter-lease.json'
    $lease = if (Test-Path -LiteralPath $leasePath) {
        Get-Content -LiteralPath $leasePath -Raw | ConvertFrom-Json
    }
    @{
        ready = $result.wake_ready; job = $result.wake_job_id; lease = $lease
        parent_pid = $PID; exported_job = $env:AGENT_BRIDGE_WAKE_JOB
    } | ConvertTo-Json -Compress
} catch {
    @{
        error = $_.Exception.Message; exported_job = $env:AGENT_BRIDGE_WAKE_JOB
        jobs = @(Get-Job -Name 'agent-bridge-watcher-codex-fixture' -ErrorAction SilentlyContinue).Count
    } | ConvertTo-Json -Compress
} finally {
    Get-Job -Name 'agent-bridge-watcher-codex-fixture' -ErrorAction SilentlyContinue |
        Remove-Job -Force -ErrorAction SilentlyContinue
}
"""


@pytest.fixture
def isolated_session(tmp_path):
    bundle = tmp_path / ('1' * 40)
    source = bundle / 'tools-bootstrap'
    bridge_bin = source / '.agent-bridge/bin'
    shutil.copytree(ROOT / '.agent-bridge/bin', bridge_bin)
    (source / 'tools').mkdir()
    lease = source / 'tools/wd_wake_waiter_lease.ps1'
    guard = source / 'tools/wd_wake_guard.ps1'
    for path in (lease, guard):
        shutil.copyfile(ROOT / 'tools' / path.name, path)
    wrapper = bundle / 'Invoke-WdBridgePython.ps1'
    wrapper.write_text("throw 'Session startup should not query the index'\n", encoding='ascii')
    watcher = bridge_bin / 'Watch-Bridge.ps1'
    manifest = bundle / 'deployment-manifest.json'
    pins = {path.relative_to(bundle).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (watcher, lease, guard, wrapper)}
    manifest.write_text(json.dumps({'schema_version': 1, 'files': pins}), encoding='ascii')

    runtime = tmp_path / 'runtime'
    log = runtime / 'shared/events.jsonl'
    log.parent.mkdir(parents=True)
    log.write_bytes(b'{"type":"fixture"}\n')
    fleet = tmp_path / 'fleet-fixture'
    lane = fleet / 'lane'
    lane.mkdir(parents=True)
    generation = 'd' * 32
    (fleet / 'wake-log-generation.json').write_text(json.dumps({'generation': generation}), encoding='ascii')
    (fleet / 'wake-fleet.json').write_text(json.dumps({
        'schema': 'wd.wake-fleet.v1',
        'fleet_run_id': fleet.name,
        'lanes': [{'agent': 'codex-fixture', 'folder': str(lane)}],
    }), encoding='ascii')

    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(('WD_BRIDGE_', 'AGENT_BRIDGE_'))
           and key.upper() not in ('PSMODULEPATH', 'WD_PAIRED_WAKE_RUN_ID')}
    env.update(
        WAGGLE_BRIDGE_WAKE_ENABLED='1',
        WD_BRIDGE_BUNDLE_ROOT=str(bundle),
        WD_BRIDGE_PYTHON_WRAPPER=str(wrapper),
        WD_REBOOT_EXPECTED_MANIFEST_HASH=hashlib.sha256(manifest.read_bytes()).hexdigest(),
    )
    driver = tmp_path / 'driver.ps1'
    driver.write_text(DRIVER, encoding='ascii')
    starter = bridge_bin / 'Start-AgentBridgeSession.ps1'
    return driver, starter, runtime, fleet, lane, generation, env


@pytest.mark.skipif(os.name != 'nt', reason='Bridge session bootstrap requires the Windows C drive')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case', ['indexed', 'delayed-publication', 'wrong-generation', 'incomplete', 'legacy', 'skip'])
def test_session_bootstraps_indexed_watcher_job(ps, isolated_session, case):
    driver, starter, runtime, fleet, lane, generation, env = isolated_session
    if case == 'delayed-publication':
        path = fleet / 'wake-fleet.json'
        record = json.loads(path.read_bytes())
        record['index_publication'] = 'wd.wake-index-state.v1'
        path.write_text(json.dumps(record), encoding='ascii')
    expected_markers = []
    if case in ('indexed', 'wrong-generation'):
        old_marker = runtime / ('wake-watcher-ready-' + '0' * 32)
        old_marker.write_text('2026-12-03T11:00:00Z', encoding='ascii')
        expected_markers.append(old_marker)
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(driver), str(starter), str(ROOT),
         str(runtime), str(fleet), str(lane), generation, case],
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reply = json.loads(result.stdout)
    assert list(runtime.glob('wake-watcher-ready-*')) == expected_markers
    if case in ('wrong-generation', 'incomplete'):
        message = ('indexed wake watcher startup failed: Indexed wake log generation mismatch'
                   if case == 'wrong-generation'
                   else 'Indexed wake watcher requires all five Wake parameters')
        assert message in reply['error']
        assert not reply['exported_job']
        assert reply['jobs'] == 0
        return
    assert 'error' not in reply, reply
    if case in ('indexed', 'delayed-publication'):
        assert reply['ready'] is True
        assert reply['exported_job'] == str(reply['job'])
        assert reply['lease']['state'] == 'waiting'
        assert reply['lease']['pid'] != reply['parent_pid']
        assert reply['lease']['agent'] == 'codex-fixture'
        assert reply['lease']['fleet_run_id'] == fleet.name
        assert reply['lease']['session_generation'] == 'watcher-fixture'
    else:
        assert reply['ready'] is None
        assert not (lane / 'wake-waiter-lease.json').exists()
        assert bool(reply['job']) is (case == 'legacy')
        assert bool(reply['exported_job']) is (case == 'legacy')
