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


# Draft added for the wrong-generation readiness review (not run when written).
# The refusal for a wrong log generation is made today inside the background job,
# so the case above depends on how fast that job comes up. The test below removes
# the job from the picture: the driver defines an inert Start-Job that starts
# nothing, leaves one line in a file and throws. A session helper that refuses the
# wrong generation before it starts a job never reaches it.
TRIPWIRE = r"""
function global:Start-Job {
    [IO.File]::AppendAllText($env:INDEXED_SESSION_TRIPWIRE, "called`n")
    throw 'tripwire: Start-Job reached'
}
"""
TRIPWIRE_TEXT = 'tripwire: Start-Job reached'
DRIVER_ANCHOR = "$ErrorActionPreference = 'Stop'\n"
WRONG_GENERATION_MESSAGE = 'indexed wake watcher startup failed: Indexed wake log generation mismatch'


@pytest.mark.skipif(os.name != 'nt', reason='Bridge session bootstrap requires the Windows C drive')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case', ['indexed', 'wrong-generation'])
def test_wrong_generation_is_refused_before_a_job_is_started(ps, isolated_session, case):
    """Unpaired session, no background job can start, so no clock decides the answer.

    'indexed' is the control: with the right generation the helper must reach
    Start-Job, which shows that the tripwire really stands in for the cmdlet in the
    shell under test. 'wrong-generation' is expected to fail until the helper checks
    the generation itself before it starts a job.
    """
    driver, starter, runtime, fleet, lane, generation, env = isolated_session
    assert DRIVER.count(DRIVER_ANCHOR) == 1
    tripwire_driver = driver.with_name('tripwire-driver.ps1')
    tripwire_driver.write_text(DRIVER.replace(DRIVER_ANCHOR, DRIVER_ANCHOR + TRIPWIRE), encoding='ascii')
    tripwire = driver.with_name('start-job-tripwire.txt')
    env = dict(env, INDEXED_SESSION_TRIPWIRE=str(tripwire))
    assert 'WD_PAIRED_WAKE_RUN_ID' not in {key.upper() for key in env}
    old_marker = runtime / ('wake-watcher-ready-' + '0' * 32)
    old_marker.write_text('2026-12-03T11:00:00Z', encoding='ascii')
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(tripwire_driver), str(starter), str(ROOT),
         str(runtime), str(fleet), str(lane), generation, case],
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reply = json.loads(result.stdout)
    assert 'error' in reply, reply
    # Whichever way the start was refused, nothing new is left behind.
    assert reply['jobs'] == 0
    assert not reply['exported_job']
    assert list(runtime.glob('wake-watcher-ready-*')) == [old_marker]
    assert not (lane / 'wake-waiter-lease.json').exists()
    if case == 'indexed':
        assert tripwire.read_text(encoding='ascii').splitlines() == ['called']
        assert TRIPWIRE_TEXT in reply['error']
        return
    assert not tripwire.exists(), 'Start-Job was reached before the wrong generation was refused: ' + reply['error']
    assert WRONG_GENERATION_MESSAGE in reply['error']
    assert TRIPWIRE_TEXT not in reply['error']


LEASE_PIN = 'tools-bootstrap/tools/wd_wake_waiter_lease.ps1'
PIN_MESSAGE = 'Indexed wake pin mismatch for ' + LEASE_PIN


@pytest.mark.skipif(os.name != 'nt', reason='Bridge session bootstrap requires the Windows C drive')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_invalid_manifest_pin_is_reported_before_wrong_generation(ps, isolated_session):
    """Both faults at once and no background job: the pin fault is the one that is named.

    The watcher checks its pinned files before it opens the lane lease and compares the
    generation, so with a real job the pin text comes first today. A helper that refuses
    before it starts a job has to keep that order. Expected to fail until it does.
    """
    driver, starter, runtime, fleet, lane, generation, env = isolated_session
    bundle = starter.parents[3]
    lease = bundle / LEASE_PIN
    manifest = bundle / 'deployment-manifest.json'
    pins = json.loads(manifest.read_bytes())['files']
    assert pins[LEASE_PIN] == hashlib.sha256(lease.read_bytes()).hexdigest()
    lease.write_bytes(lease.read_bytes() + b'# changed after the manifest was written\n')
    # Only this one pin is invalid: the manifest still matches its anchor and the other pins match.
    assert env['WD_REBOOT_EXPECTED_MANIFEST_HASH'] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert [name for name, value in pins.items()
            if hashlib.sha256((bundle / name).read_bytes()).hexdigest() != value] == [LEASE_PIN]
    assert DRIVER.count(DRIVER_ANCHOR) == 1
    tripwire_driver = driver.with_name('tripwire-driver.ps1')
    tripwire_driver.write_text(DRIVER.replace(DRIVER_ANCHOR, DRIVER_ANCHOR + TRIPWIRE), encoding='ascii')
    tripwire = driver.with_name('start-job-tripwire.txt')
    env = dict(env, INDEXED_SESSION_TRIPWIRE=str(tripwire))
    assert 'WD_PAIRED_WAKE_RUN_ID' not in {key.upper() for key in env}
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(tripwire_driver), str(starter), str(ROOT),
         str(runtime), str(fleet), str(lane), generation, 'wrong-generation'],
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reply = json.loads(result.stdout)
    assert 'error' in reply, reply
    assert reply['jobs'] == 0
    assert not reply['exported_job']
    assert list(runtime.glob('wake-watcher-ready-*')) == []
    assert not (lane / 'wake-waiter-lease.json').exists()
    assert not tripwire.exists(), 'Start-Job was reached before the invalid pin was refused: ' + reply['error']
    assert PIN_MESSAGE in reply['error']
    assert 'generation mismatch' not in reply['error']
    assert TRIPWIRE_TEXT not in reply['error']


@pytest.mark.skipif(os.name != 'nt', reason='Bridge session bootstrap requires the Windows C drive')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_paired_route_still_reaches_the_job_with_wrong_generation(ps, isolated_session):
    """Guard for the paired route: the helper leaves the verdict to the watcher.

    With the paired run variable set, the watcher decides from its own pinned paired
    control (stop state, input conflicts, whether the generation record is available)
    before a generation is compared. A refusal added to the helper for the unpaired
    route must not take that over, so here Start-Job has to be reached. Expected to
    pass today; the watcher itself is not started and nothing about it is shown.
    """
    driver, starter, runtime, fleet, lane, generation, env = isolated_session
    assert DRIVER.count(DRIVER_ANCHOR) == 1
    tripwire_driver = driver.with_name('tripwire-driver.ps1')
    tripwire_driver.write_text(DRIVER.replace(DRIVER_ANCHOR, DRIVER_ANCHOR + TRIPWIRE), encoding='ascii')
    tripwire = driver.with_name('start-job-tripwire.txt')
    assert 'WD_PAIRED_WAKE_RUN_ID' not in {key.upper() for key in env}
    env = dict(env, INDEXED_SESSION_TRIPWIRE=str(tripwire), WD_PAIRED_WAKE_RUN_ID='paired-fixture')
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(tripwire_driver), str(starter), str(ROOT),
         str(runtime), str(fleet), str(lane), generation, 'wrong-generation'],
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reply = json.loads(result.stdout)
    assert 'error' in reply, reply
    assert tripwire.read_text(encoding='ascii').splitlines() == ['called']
    assert TRIPWIRE_TEXT in reply['error']
    assert 'generation mismatch' not in reply['error']
    assert reply['jobs'] == 0
    assert not reply['exported_job']
    assert list(runtime.glob('wake-watcher-ready-*')) == []
    assert not (lane / 'wake-waiter-lease.json').exists()


WATCHER_PIN = 'tools-bootstrap/.agent-bridge/bin/Watch-Bridge.ps1'
WATCHER_PIN_MESSAGE = 'Indexed wake pin mismatch for ' + WATCHER_PIN
# Stands in for a watcher file that was changed after pinning. It does nothing but
# leave one line in a file, however it is run: as a job, called, or dot-sourced.
MOCK_WATCHER = '[IO.File]::AppendAllText($env:INDEXED_SESSION_WATCHER_RAN, "ran`n")\n'


@pytest.mark.skipif(os.name != 'nt', reason='Bridge session bootstrap requires the Windows C drive')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_changed_watcher_file_is_refused_before_it_is_run_or_a_job_is_started(ps, isolated_session):
    """The watcher's own pin is the only fault; the generation is right.

    The watcher file checks its own pin from the inside, so a changed watcher file is the
    one fault the watcher cannot be trusted to report. The helper has to refuse it before
    it runs that file in any way and before it starts a job. Expected to fail until it does.
    """
    driver, starter, runtime, fleet, lane, generation, env = isolated_session
    bundle = starter.parents[3]
    watcher = bundle / WATCHER_PIN
    manifest = bundle / 'deployment-manifest.json'
    pins = json.loads(manifest.read_bytes())['files']
    assert pins[WATCHER_PIN] == hashlib.sha256(watcher.read_bytes()).hexdigest()
    watcher.write_text(MOCK_WATCHER, encoding='ascii')
    # Only this one pin is invalid: the manifest still matches its anchor and the other pins match.
    assert env['WD_REBOOT_EXPECTED_MANIFEST_HASH'] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert [name for name, value in pins.items()
            if hashlib.sha256((bundle / name).read_bytes()).hexdigest() != value] == [WATCHER_PIN]
    assert DRIVER.count(DRIVER_ANCHOR) == 1
    tripwire_driver = driver.with_name('tripwire-driver.ps1')
    tripwire_driver.write_text(DRIVER.replace(DRIVER_ANCHOR, DRIVER_ANCHOR + TRIPWIRE), encoding='ascii')
    tripwire = driver.with_name('start-job-tripwire.txt')
    watcher_ran = driver.with_name('watcher-ran.txt')
    env = dict(env, INDEXED_SESSION_TRIPWIRE=str(tripwire), INDEXED_SESSION_WATCHER_RAN=str(watcher_ran))
    assert 'WD_PAIRED_WAKE_RUN_ID' not in {key.upper() for key in env}
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(tripwire_driver), str(starter), str(ROOT),
         str(runtime), str(fleet), str(lane), generation, 'indexed'],
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reply = json.loads(result.stdout)
    assert not watcher_ran.exists(), 'the changed watcher file was run before its pin was checked'
    assert 'error' in reply, reply
    assert not tripwire.exists(), 'Start-Job was reached with a changed watcher file: ' + reply['error']
    assert WATCHER_PIN_MESSAGE in reply['error']
    assert TRIPWIRE_TEXT not in reply['error']
    assert reply['jobs'] == 0
    assert not reply['exported_job']
    assert list(runtime.glob('wake-watcher-ready-*')) == []
    assert not (lane / 'wake-waiter-lease.json').exists()


STARTUP_FAILED = 'Start-AgentBridgeSession: indexed wake watcher startup failed: '
# Fault -> the exact text the helper is expected to put after its startup-failed words.
MANIFEST_FAULTS = {
    'none': 'Indexed wake validation sentinel mismatch',
    'anchor-mismatch': 'Indexed wake manifest anchor mismatch',
    'anchor-malformed': 'Indexed wake requires a launcher bundle and external manifest anchor',
    'watcher-pin-missing': WATCHER_PIN_MESSAGE,
}


@pytest.mark.skipif(os.name != 'nt', reason='Bridge session bootstrap requires the Windows C drive')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('fault', sorted(MANIFEST_FAULTS))
def test_anchor_and_missing_watcher_pin_are_refused_without_running_the_watcher(ps, isolated_session, fault):
    """Manifest faults that the helper has to refuse before it runs the watcher file.

    The watcher is the inert mock in every case and the manifest is rewritten to pin it, so
    the anchor is recalculated first and then spoiled where the case says so. 'none' is the
    control: with nothing wrong the helper runs the mock once to validate, gets no sentinel
    from it and refuses with the sentinel text. That shows the mock's line appears when the
    watcher file is run, which gives the three fault cases their meaning. No job starts.
    """
    driver, starter, runtime, fleet, lane, generation, env = isolated_session
    bundle = starter.parents[3]
    watcher = bundle / WATCHER_PIN
    manifest = bundle / 'deployment-manifest.json'
    record = json.loads(manifest.read_bytes())
    watcher.write_text(MOCK_WATCHER, encoding='ascii')
    record['files'][WATCHER_PIN] = hashlib.sha256(watcher.read_bytes()).hexdigest()
    if fault == 'watcher-pin-missing':
        del record['files'][WATCHER_PIN]
    manifest.write_text(json.dumps(record), encoding='ascii')
    anchor = hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert anchor != env['WD_REBOOT_EXPECTED_MANIFEST_HASH']
    if fault == 'anchor-mismatch':
        assert anchor != 'f' * 64
        anchor = 'f' * 64
    elif fault == 'anchor-malformed':
        anchor = anchor[:63]
    assert DRIVER.count(DRIVER_ANCHOR) == 1
    tripwire_driver = driver.with_name('tripwire-driver.ps1')
    tripwire_driver.write_text(DRIVER.replace(DRIVER_ANCHOR, DRIVER_ANCHOR + TRIPWIRE), encoding='ascii')
    tripwire = driver.with_name('start-job-tripwire.txt')
    watcher_ran = driver.with_name('watcher-ran.txt')
    env = dict(env, WD_REBOOT_EXPECTED_MANIFEST_HASH=anchor,
               INDEXED_SESSION_TRIPWIRE=str(tripwire), INDEXED_SESSION_WATCHER_RAN=str(watcher_ran))
    assert 'WD_PAIRED_WAKE_RUN_ID' not in {key.upper() for key in env}
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(tripwire_driver), str(starter), str(ROOT),
         str(runtime), str(fleet), str(lane), generation, 'indexed'],
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reply = json.loads(result.stdout)
    assert reply.get('error') == STARTUP_FAILED + MANIFEST_FAULTS[fault], reply
    if fault == 'none':
        assert watcher_ran.read_text(encoding='ascii').splitlines() == ['ran']
    else:
        assert not watcher_ran.exists(), 'the watcher file was run although the manifest check had to refuse first'
    assert not tripwire.exists(), 'Start-Job was reached: ' + reply['error']
    assert reply['jobs'] == 0
    assert not reply['exported_job']
    assert list(runtime.glob('wake-watcher-ready-*')) == []
    assert not (lane / 'wake-waiter-lease.json').exists()


WRAPPER_MESSAGE = 'Indexed wake requires the installed watcher and bridge wrapper'


@pytest.mark.skipif(os.name != 'nt', reason='Bridge session bootstrap requires the Windows C drive')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('anchor_state', ['valid', 'mismatched'])
def test_wrong_wrapper_path_is_reported_first_and_before_a_job_is_started(ps, isolated_session, anchor_state):
    """A wrapper variable that names another path is refused with the wrapper text.

    The bundle is the fixture's own, real watcher included, and nothing in it is changed.
    Only the wrapper variable points elsewhere: at a byte-identical copy of the pinned
    wrapper in another folder, so the content matches its pin and the path alone is wrong.
    'valid' keeps the right anchor. 'mismatched' also gives a well formed anchor that is not
    the manifest's; the wrapper text must still come first, as it did when the watcher made
    both checks itself, folder and wrapper before the manifest was read. No job starts.
    """
    driver, starter, runtime, fleet, lane, generation, env = isolated_session
    bundle = starter.parents[3]
    wrapper = bundle / 'Invoke-WdBridgePython.ps1'
    assert env['WD_BRIDGE_PYTHON_WRAPPER'] == str(wrapper)
    other = driver.with_name(wrapper.name)
    assert other.parent != wrapper.parent and not other.exists()
    shutil.copyfile(wrapper, other)
    manifest = bundle / 'deployment-manifest.json'
    record = json.loads(manifest.read_bytes())
    assert record['files'][wrapper.name] == hashlib.sha256(other.read_bytes()).hexdigest()
    anchor = env['WD_REBOOT_EXPECTED_MANIFEST_HASH']
    assert anchor == hashlib.sha256(manifest.read_bytes()).hexdigest()
    if anchor_state == 'mismatched':
        assert anchor != 'f' * 64
        anchor = 'f' * 64
    assert DRIVER.count(DRIVER_ANCHOR) == 1
    tripwire_driver = driver.with_name('tripwire-driver.ps1')
    tripwire_driver.write_text(DRIVER.replace(DRIVER_ANCHOR, DRIVER_ANCHOR + TRIPWIRE), encoding='ascii')
    tripwire = driver.with_name('start-job-tripwire.txt')
    env = dict(env, WD_BRIDGE_PYTHON_WRAPPER=str(other), WD_REBOOT_EXPECTED_MANIFEST_HASH=anchor,
               INDEXED_SESSION_TRIPWIRE=str(tripwire))
    assert 'WD_PAIRED_WAKE_RUN_ID' not in {key.upper() for key in env}
    result = subprocess.run(
        [ps, '-NoProfile', '-NonInteractive', '-File', str(tripwire_driver), str(starter), str(ROOT),
         str(runtime), str(fleet), str(lane), generation, 'indexed'],
        env=env, capture_output=True, text=True, timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reply = json.loads(result.stdout)
    assert reply.get('error') == STARTUP_FAILED + WRAPPER_MESSAGE, reply
    assert not tripwire.exists(), 'Start-Job was reached: ' + reply['error']
    assert reply['jobs'] == 0
    assert not reply['exported_job']
    assert list(runtime.glob('wake-watcher-ready-*')) == []
    assert not (lane / 'wake-waiter-lease.json').exists()
