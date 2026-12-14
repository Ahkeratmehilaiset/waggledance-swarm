"""Awaited outcomes must survive an accidentally informational envelope."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, ROOT


def _synthetic_watcher_environment():
    # The fixture supplies its own runtime root and any indexed binding.
    return {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(('WD_BRIDGE_', 'AGENT_BRIDGE_', 'WD_PAIRED_WAKE_'))
        and key.upper() not in ('PSMODULEPATH', 'WD_REBOOT_EXPECTED_MANIFEST_HASH')
    }


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('kind,status,wakes', [
    ('message', 'full_suite_result', True),
    ('message', 'future_result_kind', True),
    ('decision', 'rco_pass', True),
    ('release', 'stale_lease', True),
    ('message', 'notice', False),
    ('message', 'received', False),
    ('heartbeat', 'active', False),
])
def test_actual_watcher_informational_result(tmp_path, ps, kind, status, wakes, monkeypatch):
    monkeypatch.setenv('WD_PAIRED_WAKE_RUN_ID', 'unrelated-launcher-run')
    # Original incident envelope: no request binding. Waking is not acceptance.
    event = dict(ts_utc='2026-09-28T22:59:32.1625339Z',
                 agent='claude-rco-2', to='codex-lead-1', type=kind,
                 status=status, task_id='package-closure-review',
                 payload={'notification': 'informational'})
    (tmp_path / 'shared').mkdir()
    (tmp_path / 'shared/events.jsonl').write_text(json.dumps(event) + '\n', encoding='utf-8')
    result = subprocess.run([
        ps, '-NoProfile', '-NonInteractive', '-File',
        str(ROOT / '.agent-bridge/bin/Watch-Bridge.ps1'),
        '-Agent', 'codex-lead-1', '-RuntimeRoot', str(tmp_path),
        '-StartLineCount', '0', '-MaxIterations', '1',
        '-PollIntervalMs', '1', '-DebounceMs', '1',
    ], capture_output=True, text=True, timeout=30,
        env=dict(_synthetic_watcher_environment(), WAGGLE_BRIDGE_WAKE_ENABLED='1'))
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'wake_codex-lead-1').exists() is wakes



@pytest.fixture
def indexed_watcher(tmp_path):
    """Private bundle, real lease, and real Python index/dispatch behind a pinned test wrapper."""
    from tools.wd_wake_first_publication import publish_first

    bundle = tmp_path / ('1' * 40)
    code = bundle / 'tools-bootstrap'
    bridge_bin = code / '.agent-bridge/bin'
    shutil.copytree(ROOT / '.agent-bridge/bin', bridge_bin)
    (code / 'tools').mkdir()
    lease = code / 'tools/wd_wake_waiter_lease.ps1'
    guard = code / 'tools/wd_wake_guard.ps1'
    for path in (lease, guard):
        shutil.copyfile(ROOT / 'tools' / path.name, path)
    wrapper = bundle / 'Invoke-WdBridgePython.ps1'
    wrapper.write_text(
        "if ($args[0] -cne 'tools/wd_wake_dispatch_read.py') { throw 'Unexpected test tool' }\n"
        "$dispatch = @($args | Select-Object -Skip 1)\n"
        "$wire = & $env:FIXTURE_PYTHON -B $env:FIXTURE_DISPATCH @dispatch\n"
        "if ($env:FIXTURE_MALFORMED_REPLY) { Write-Output '{'; return }\n"
        "if ($env:FIXTURE_STOP_AFTER_READ -and $LASTEXITCODE -eq 0) { [IO.File]::WriteAllText($env:FIXTURE_STOP_AFTER_READ, '') }\n"
        "if (($env:FIXTURE_ROW_OFFSET -or $env:FIXTURE_FALSE_CLOSURE) -and $LASTEXITCODE -eq 0) {\n"
        "    $options = @{}\n"
        "    if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) { $options.DateKind = 'String' }\n"
        "    $reply = ConvertFrom-Json -InputObject $wire @options\n"
        "    if ($env:FIXTURE_ROW_OFFSET) { $reply.result.request.offset = [long]$env:FIXTURE_ROW_OFFSET }\n"
        "    if ($env:FIXTURE_FALSE_CLOSURE) { $reply.result.closed = $true; $reply.result.request.event.request_digest = 'b' * 64 }\n"
        "    $reply | ConvertTo-Json -Depth 32 -Compress\n"
        "} else { $wire }\n",
        encoding='ascii',
    )
    watch = bridge_bin / 'Watch-Bridge.ps1'
    manifest = bundle / 'deployment-manifest.json'
    pins = {path.relative_to(bundle).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (watch, lease, guard, wrapper)}
    manifest.write_text(json.dumps({'schema_version': 1, 'files': pins}), encoding='ascii')

    runtime = tmp_path / 'runtime'
    log = runtime / 'shared/events.jsonl'
    log.parent.mkdir(parents=True)
    log.write_bytes(b'{"type":"fixture"}\n')
    fleet, lane = tmp_path / 'run-1', tmp_path / 'lane'
    fleet.mkdir()
    lane.mkdir()
    agent, generation = 'codex-lead-1', 'd' * 32
    generation_path = fleet / 'wake-log-generation.json'
    generation_path.write_text(json.dumps({'generation': generation}), encoding='ascii')
    (fleet / 'wake-fleet.json').write_text(json.dumps({
        'schema': 'wd.wake-fleet.v1', 'fleet_run_id': fleet.name,
        'lanes': [{'agent': agent, 'folder': str(lane)}],
    }), encoding='utf-8')
    ready = tmp_path / 'watch-ready.txt'
    request = {
        'agent': 'operator', 'agent_uuid': 'operator-uuid', 'session_id': 'operator-s',
        'run_id': 'operator-r', 'to': agent, 'type': 'message', 'status': 'requested',
        'task_id': 'fixture/indexed-watch', 'request_id': 'request-exact', 'request_digest': 'a' * 64,
        'payload': {'task_revision': 0, 'nonce': 'fixture'},
        'expected_responders': {agent: {'agent_uuid': 'uuid', 'session_id': 's', 'run_id': 'r'}},
        'ts_utc': '2026-12-03T11:00:00Z',
    }
    publish_first(fleet, log)
    with log.open('ab') as stream:
        stream.write(json.dumps(request).encode('ascii') + b'\n')

    environment = _synthetic_watcher_environment()
    environment.update(
        WAGGLE_BRIDGE_WAKE_ENABLED='1',
        WD_BRIDGE_BUNDLE_ROOT=str(bundle),
        WD_BRIDGE_PYTHON_WRAPPER=str(wrapper),
        WD_REBOOT_EXPECTED_MANIFEST_HASH=hashlib.sha256(manifest.read_bytes()).hexdigest(),
        FIXTURE_PYTHON=sys.executable,
        FIXTURE_DISPATCH=str(ROOT / 'tools/wd_wake_dispatch_read.py'),
    )
    options = [
        '-NoProfile', '-NonInteractive', '-File', str(watch),
        '-Agent', agent, '-RuntimeRoot', str(runtime), '-ReadyPath', str(ready),
        '-StartLineCount', '0', '-MaxIterations', '1', '-PollIntervalMs', '1', '-DebounceMs', '1',
        '-WakeFleetDirectory', str(fleet), '-WakeLaneDirectory', str(lane),
        '-WakeFleetRunId', fleet.name, '-WakeLogGeneration', generation, '-WakeSessionGeneration', 'session-1',
    ]
    return options, environment, log, fleet, lane, ready, runtime / f'wake_{agent}'


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('publication', ['malformed', 'stopped', 'missing', 'after-ready', 'oversize'])
def test_optional_index_keeps_one_watcher_and_one_delivery(ps, indexed_watcher, publication):
    from tools.wd_wake_offline_index import MAX_ROW_BYTES

    options, env, log, fleet, lane, ready, marker = indexed_watcher
    state = fleet / 'wake-index/state.json'
    record = json.loads(state.read_bytes())
    boundary = record['boundary']['log']
    fleet_file = fleet / 'wake-fleet.json'
    fleet_record = json.loads(fleet_file.read_bytes())
    fleet_record.update(index_publication='wd.wake-index-state.v1',
                        startup_cursor=dict(offset=boundary['offset'], file_identity=boundary['file_identity'],
                                            generation=None))
    fleet_file.write_text(json.dumps(fleet_record), encoding='ascii')
    del options[options.index('-StartLineCount'):options.index('-StartLineCount') + 2]
    options += ['-WakeFleetRecordSha256', hashlib.sha256(fleet_file.read_bytes()).hexdigest(),
                '-WakeReadBudgetMilliseconds', '100']
    options[options.index('-MaxIterations') + 1] = '3'
    prefix, row = log.read_bytes().splitlines(keepends=True)
    if publication == 'after-ready':
        log.write_bytes(prefix)
        options[options.index('-PollIntervalMs') + 1] = '300'
    elif publication == 'oversize':
        log.write_bytes(prefix + b' ' * MAX_ROW_BYTES + row)
    elif publication == 'missing':
        state.unlink()
    elif publication == 'stopped':
        record.update(state='stopped')
        record.pop('boundary')
        state.write_text(json.dumps(record), encoding='ascii')
    else:
        state.write_bytes(b'{"unfinished":')
    with subprocess.Popen([ps, *options], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        if publication == 'after-ready':
            deadline = time.monotonic() + 15
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists()
            state.write_bytes(b'{"unfinished":')
            with log.open('ab') as stream:
                stream.write(row)
        stdout, stderr = process.communicate(timeout=25)
    assert process.returncode == 0, stdout + stderr
    assert ready.exists() and 'canonical wake observation' in stdout + stderr
    observed = json.loads(marker.read_text(encoding='utf-8-sig'))
    assert observed['authority_effect'] == 'none'
    assert [request['request_id'] for request in observed['requests']] == ['request-exact']
    final = json.loads((lane / 'wake-waiter-lease.json').read_bytes())
    assert final['state'] == 'ended' and final['cursor']['offset'] == log.stat().st_size
    marker.unlink()
    assert subprocess.run([ps, *options], env=env, capture_output=True, timeout=25).returncode == 0
    assert not marker.exists()


def _advance_indexed_watcher(fleet, log):
    from tools.wd_wake_first_publication import _write_state
    from tools.wd_wake_offline_index import publish

    publication = publish(fleet / 'wake-index/index.sqlite', log, fleet / 'wake-log-generation.json')
    state = {
        'schema': 'wd.wake-index-state.v1', 'fleet_run_id': fleet.name,
        'generation': publication.boundary.log.generation,
        'publisher_pid': os.getpid(), 'state': 'ready', 'boundary': asdict(publication.boundary),
    }
    _write_state(fleet / 'wake-index', state)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('change_generation', [False, True])
def test_cold_watcher_retains_baseline_until_first_publication(ps, indexed_watcher, change_generation):
    from tools.wd_wake_first_publication import _write_state

    options, environment, log, fleet, lane, ready, marker = indexed_watcher
    options = list(options)
    start_arg = options.index('-StartLineCount')
    del options[start_arg:start_arg + 2]
    options[options.index('-PollIntervalMs') + 1] = '300'
    first_row, request = log.read_bytes().splitlines(keepends=True)
    log.write_bytes(first_row)
    fleet_path = fleet / 'wake-fleet.json'
    record = json.loads(fleet_path.read_bytes())
    record['index_publication'] = 'wd.wake-index-state.v1'
    fleet_path.write_text(json.dumps(record), encoding='utf-8')
    index = fleet / 'wake-index'
    state = json.loads((index / 'state.json').read_bytes())
    state.pop('boundary')
    state['state'] = 'building'
    _write_state(index, state)
    with subprocess.Popen([ps, *options], env=environment, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        try:
            lease = lane / 'wake-waiter-lease.json'
            until = time.monotonic() + 10
            while not ready.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            assert lease.exists() and ready.exists()
            baseline = json.loads(lease.read_bytes())['cursor']
            assert baseline and baseline['offset'] == len(first_row)
            with log.open('ab') as stream:
                stream.write(request)
            if change_generation:
                generation = fleet / 'wake-log-generation.json'
                generation.write_text(json.dumps({'generation': 'e' * 32}), encoding='ascii')
                state['generation'] = 'e' * 32
                _write_state(index, state)
            else:
                _advance_indexed_watcher(fleet, log)
            stdout, stderr = process.communicate(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    if change_generation:
        assert process.returncode != 0 and 'does not belong to this fleet run' in (stdout + stderr)
        assert ready.exists() and not marker.exists()
    else:
        assert process.returncode == 0, stdout + stderr
        assert ready.exists()
        observed = json.loads(marker.read_text(encoding='utf-8-sig'))
        assert observed['correlation_complete']
        assert [row['request_id'] for row in observed['requests']] == ['request-exact']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize("case", ["append", "rotation", "wrong-pin", "missing-pin", "truncated"])
def test_indexed_watcher_reads_request_between_publication_and_start(ps, indexed_watcher, case):
    options, environment, log, fleet, _, ready, marker = indexed_watcher
    start = options.index('-StartLineCount')
    del options[start:start + 2]
    first = json.loads((fleet / 'wake-index/state.json').read_bytes())['boundary']['log']
    path = fleet / 'wake-fleet.json'
    record = json.loads(path.read_bytes())
    record['index_publication'] = 'wd.wake-index-state.v1'
    record['startup_cursor'] = {'offset': first['offset'], 'file_identity': first['file_identity'], 'generation': None}
    path.write_text(json.dumps(record), encoding='ascii')
    if case != "missing-pin":
        options += ["-WakeFleetRecordSha256", hashlib.sha256(path.read_bytes()).hexdigest()]
    _advance_indexed_watcher(fleet, log)
    if case == "rotation":
        log.rename(log.with_suffix(".old"))
        log.write_bytes(log.with_suffix(".old").read_bytes())
    elif case == "truncated":
        log.write_bytes(b"")
    elif case == "wrong-pin":
        path.write_bytes(path.read_bytes() + b" ")
    proc = subprocess.run([ps, *options], env=environment, capture_output=True, text=True, timeout=20)
    if case != "append":
        error = {"wrong-pin": "SHA-256 mismatch", "missing-pin": "requires a pinned fleet record"}.get(
            case, "does not match the canonical log"
        )
        assert proc.returncode != 0 and error in proc.stderr
        assert not ready.exists() and not marker.exists()
        return
    assert proc.returncode == 0, proc.stderr
    assert ready.exists() and marker.exists()
    assert json.loads(marker.read_text(encoding='utf-8-sig'))['requests'][0]['request_id'] == 'request-exact'
    ready.unlink()
    marker.unlink()
    proc = subprocess.run([ps, *options], env=environment, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    assert ready.exists() and not marker.exists()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_pinned_watcher_starts_with_an_incomplete_first_request(ps, indexed_watcher):
    from tools.wd_wake_first_publication import publish_first

    options, environment, log, fleet, lane, ready, marker = indexed_watcher
    start = options.index('-StartLineCount')
    del options[start:start + 2]
    request = log.read_bytes().splitlines()[-1]
    (fleet / 'wake-index').rename(fleet / 'previous-fixture-index')
    log.write_bytes(b'')
    boundary = publish_first(fleet, log)['boundary']['log']
    fleet_file = fleet / 'wake-fleet.json'
    record = json.loads(fleet_file.read_bytes())
    record['index_publication'] = 'wd.wake-index-state.v1'
    record['startup_cursor'] = {'offset': 0, 'file_identity': boundary['file_identity'], 'generation': None}
    fleet_file.write_text(json.dumps(record), encoding='ascii')
    options += ['-WakeFleetRecordSha256', hashlib.sha256(fleet_file.read_bytes()).hexdigest()]
    log.write_bytes(request)
    result = subprocess.run([ps, *options], env=environment, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert ready.exists() and not marker.exists()
    assert json.loads((lane / 'wake-waiter-lease.json').read_bytes())['cursor']['offset'] == 0
    with log.open('ab') as stream:
        stream.write(b'\n')
    _advance_indexed_watcher(fleet, log)
    result = subprocess.run([ps, *options], env=environment, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert json.loads(marker.read_text(encoding='utf-8-sig'))['requests'][0]['request_id'] == 'request-exact'


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_indexed_request_compares_binding_outside_canonical_payload(ps):
    source = ROOT / '.agent-bridge/bin/BridgeRequestContract.ps1'
    script = r"""
$ErrorActionPreference = 'Stop'
. $env:FIXTURE_CONTRACT
$json = '{"request_id":"r","request_digest":"abc","nonce":"01","task_revision":1,"payload":{}}'
$indexed = $json | ConvertFrom-Json
foreach ($change in @(@{nonce=1}, @{task_revision='1'}, @{request_digest='ABC'}, @{request_id='R'},
                      @{request_binding_conflict=$true}, @{payload=@{nonce='02'}})) {
    $seen = $json | ConvertFrom-Json
    foreach ($key in $change.Keys) {
        $seen | Add-Member -Force NoteProperty $key $change[$key]
    }
    if (Test-BridgeSameIndexedRequest $indexed $seen) { throw "Accepted binding change: $($change.Keys)" }
}
$retry = $json | ConvertFrom-Json
$retry | Add-Member NoteProperty pid 999
if (!(Test-BridgeSameIndexedRequest $indexed $retry)) { throw 'Transport-only retry rejected' }
"""
    proc = subprocess.run([ps, '-NoProfile', '-NonInteractive', '-Command', script],
                          env=dict(os.environ, FIXTURE_CONTRACT=str(source)), capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case', ['identical', 'repost', 'follow-nudge', 'changed-nonce', 'changed-message'])
def test_indexed_watcher_request_identity(ps, indexed_watcher, case):
    options, environment, log, fleet, _, _, marker = indexed_watcher
    original = json.loads(log.read_bytes().splitlines()[-1])
    event = {**original, 'ts_utc': '2026-12-03T11:00:01Z'}
    if case == 'identical':
        event = original
    elif case == 'follow-nudge':
        event.update(type='wake_request', task_id='bridge-follow-nudge-fixture', status='open',
                     request_id='reminder', request_digest='b' * 64)
    elif case == 'changed-nonce':
        event['payload'] = {**original['payload'], 'nonce': 'other'}
    elif case == 'changed-message':
        event['message'] = 'another instruction'
    with log.open('ab') as stream:
        stream.write(json.dumps(event).encode('ascii') + b'\n')
    _advance_indexed_watcher(fleet, log)
    observed = subprocess.run([ps, *options], env=environment, capture_output=True, text=True, timeout=35)
    assert observed.returncode == 0, observed.stderr
    observation = json.loads(marker.read_text(encoding='utf-8-sig'))
    assert observation['authority_effect'] == 'none'
    ids = [item['request_id'] for item in observation['requests']]
    if case == 'identical':
        assert ids == [original['request_id']]
    elif case == 'follow-nudge':
        assert ids == ['reminder', original['request_id']]
    else:
        # A fresh transport row, including a correction, gets its own observation.
        assert ids == [original['request_id'], original['request_id']]
    if case in {'changed-nonce', 'changed-message'}:
        assert 'canonical request ID is ambiguous' in observed.stdout + observed.stderr


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_indexed_watcher_delivers_after_covering_publication(ps, indexed_watcher):
    options, environment, log, fleet, lane, ready, marker = indexed_watcher
    process = subprocess.Popen(
        [ps, *options, '-WakeReadBudgetMilliseconds', '8000'],
        env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    with process:
        try:
            until = time.monotonic() + 10
            while not ready.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            assert ready.exists()
            assert not marker.exists()
            _advance_indexed_watcher(fleet, log)
            stdout, stderr = process.communicate(timeout=12)
            assert process.returncode == 0, stdout + stderr
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    observation = json.loads(marker.read_text(encoding='utf-8-sig'))
    assert [row['request_id'] for row in observation['requests']] == ['request-exact']
    assert json.loads((lane / 'wake-waiter-lease.json').read_text())['state'] == 'ended'


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case,error', [
    ('generation', 'log generation mismatch'),
    ('pin', 'pin mismatch'),
])
def test_indexed_watcher_holds_unverified_requests(ps, indexed_watcher, case, error):
    options, environment, log, fleet, lane, ready, marker = indexed_watcher
    if case == 'generation':
        options[options.index('-WakeLogGeneration') + 1] = 'e' * 32
    elif case == 'pin':
        with open(environment['WD_BRIDGE_PYTHON_WRAPPER'], 'a', encoding='ascii') as stream:
            stream.write('# damaged pin\n')

    canonical = log.read_bytes()
    result = subprocess.run(
        [ps, *options, '-WakeReadBudgetMilliseconds', '8000'], env=environment,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode != 0 and error in result.stderr, result.stdout + result.stderr
    assert not marker.exists()
    assert log.read_bytes() == canonical


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case,error', [
    ('past-cover', 'outside the observed log prefix'),
    ('negative-offset', 'Invalid indexed request byte span'),
    ('false-closure', 'conflicts with the canonical request'),
    ('bad-digest', 'Invalid canonical wake request binding'),
    ('malformed-reply', 'Malformed indexed reader JSON'),
])
def test_indexed_watcher_wakes_from_canonical_row_on_lookup_failure(ps, indexed_watcher, case, error):
    options, environment, log, fleet, _, _, marker = indexed_watcher
    if case == 'bad-digest':
        prefix, line = log.read_bytes().splitlines()
        request = json.loads(line)
        request['request_digest'] = 'invalid'
        log.write_bytes(prefix + b'\n' + json.dumps(request).encode('ascii') + b'\n')
    elif case == 'false-closure':
        environment['FIXTURE_FALSE_CLOSURE'] = '1'
    elif case == 'malformed-reply':
        environment['FIXTURE_MALFORMED_REPLY'] = '1'
    else:
        environment['FIXTURE_ROW_OFFSET'] = str(log.stat().st_size if case == 'past-cover' else -1)
    _advance_indexed_watcher(fleet, log)
    result = subprocess.run([ps, *options], env=environment, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert error in result.stdout + result.stderr
    observation = json.loads(marker.read_text(encoding='utf-8-sig'))
    assert observation['authority_effect'] == 'none'
    assert [row['request_id'] for row in observation['requests']] == ['request-exact']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('publisher,error', [('lagging', 'committed boundary'), ('failed', 'wake index state is failed')])
def test_indexed_watcher_delivers_canonical_request_without_index(ps, indexed_watcher, publisher, error):
    options, environment, _, fleet, _, _, marker = indexed_watcher
    if publisher == 'failed':
        path = fleet / 'wake-index/state.json'
        state = json.loads(path.read_bytes())
        state.pop('boundary')
        path.write_text(json.dumps({**state, 'state': 'failed'}), encoding='ascii')
    result = subprocess.run([ps, *options, '-WakeReadBudgetMilliseconds', '200'], env=environment,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert error in result.stdout + result.stderr
    observation = json.loads(marker.read_bytes().decode('utf-8-sig'))
    assert observation['authority_effect'] == 'none'
    assert [row['request_id'] for row in observation['requests']] == ['request-exact']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_indexed_watcher_delivers_copaged_veto_before_publication(ps, indexed_watcher):
    options, environment, log, fleet, _, ready, marker = indexed_watcher
    request = json.loads(log.read_bytes().splitlines()[-1])
    veto = {**request, 'type': 'decision', 'status': 'changes_requested_review',
            'request_id': 'review-veto', 'request_digest': 'b' * 64}
    with log.open('ab') as stream:
        stream.write(json.dumps(veto).encode('ascii') + b'\n')
    with subprocess.Popen([ps, *options, '-WakeReadBudgetMilliseconds', '10000'], env=environment,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            until = time.monotonic() + 10
            while not ready.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            assert ready.exists()
            until = time.monotonic() + 4
            while not marker.exists() and process.poll() is None and time.monotonic() < until:
                time.sleep(0.02)
            assert marker.exists(), 'veto waited for the unpublished request'
            early = json.loads(marker.read_bytes().decode('utf-8-sig'))
            assert [row['request_id'] for row in early['requests']] == ['review-veto']
            _advance_indexed_watcher(fleet, log)
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stdout + stderr
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    final = json.loads(marker.read_bytes().decode('utf-8-sig'))
    assert [row['request_id'] for row in final['requests']] == ['review-veto', 'request-exact']


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_indexed_watcher_retires_when_fleet_stops_during_read(ps, indexed_watcher):
    options, environment, log, fleet, lane, _, marker = indexed_watcher
    _advance_indexed_watcher(fleet, log)
    stop = fleet / ('wake-stop-' + hashlib.sha256(fleet.name.encode()).hexdigest().upper())
    environment['FIXTURE_STOP_AFTER_READ'] = str(stop)
    result = subprocess.run([ps, *options, '-WakeReadBudgetMilliseconds', '8000'],
                            env=environment, capture_output=True, text=True, timeout=15)
    assert stop.exists()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists()
    assert json.loads((lane / 'wake-waiter-lease.json').read_text())['state'] == 'ended'


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed wake watcher')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_indexed_watcher_skips_exact_already_answered_request(ps, indexed_watcher):
    options, environment, log, fleet, _, _, marker = indexed_watcher
    request = json.loads(log.read_bytes().splitlines()[-1])
    reply = {
        'agent': request['to'], **request['expected_responders'][request['to']], 'to': request['agent'],
        'type': 'message', 'status': 'answered', 'task_id': request['task_id'],
        'ts_utc': '2026-12-03T11:01:00Z', 'in_reply_to_request_id': request['request_id'],
        'in_reply_to_request_digest': request['request_digest'],
        'in_reply_to_requester': {key: request[key] for key in ('agent', 'agent_uuid', 'session_id', 'run_id')},
        'payload': request['payload'],
    }
    with log.open('ab') as stream:
        stream.write(json.dumps(reply).encode('ascii') + b'\n')
    _advance_indexed_watcher(fleet, log)
    canonical = log.read_bytes()
    result = subprocess.run(
        [ps, *options, '-WakeReadBudgetMilliseconds', '8000'], env=environment,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists()
    assert log.read_bytes() == canonical
