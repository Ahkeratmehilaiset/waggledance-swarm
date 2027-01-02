# SPDX-License-Identifier: Apache-2.0
"""The interactive lane monitor with the opt-in indexed route, in a private rig.

The monitor is the installed copy inside a temporary bundle with its own manifest and anchor.
The lease, the index, its publication and the dispatch reader are the real ones behind a test
wrapper. The log is a temporary file; no live bridge row is read or written.
"""
import hashlib
import json
import re
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, ROOT

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows indexed lane monitor')

AGENT = 'fable-5'
FALLBACK = 'indexed route fallback, ordinary delivery'
GENERATION = 'd' * 32
PINNED = ('tools-bootstrap/.agent-bridge/bin/Monitor-AgentBridge.ps1',
          'tools-bootstrap/.agent-bridge/bin/BridgeIncrementalReader.ps1',
          'tools-bootstrap/.agent-bridge/bin/BridgeEventClassifier.ps1',
          'tools-bootstrap/.agent-bridge/bin/BridgeRequestContract.ps1',
          'tools-bootstrap/tools/wd_wake_waiter_lease.ps1',
          'tools-bootstrap/tools/wd_wake_guard.ps1',
          'Invoke-WdBridgePython.ps1')
REQUEST = {
    'agent': 'operator', 'agent_uuid': 'operator-uuid', 'session_id': 'operator-s',
    'run_id': 'operator-r', 'to': AGENT, 'type': 'message', 'status': 'requested',
    'task_id': 'fixture/indexed-monitor', 'request_id': 'request-exact', 'request_digest': 'a' * 64,
    'payload': {'task_revision': 0, 'nonce': 'fixture'},
    'expected_responders': {AGENT: {'agent_uuid': 'uuid', 'session_id': 's', 'run_id': 'r'}},
    'ts_utc': '2026-12-04T11:00:00Z',
}
# A control row: addressed to the lane, not a request, and never suppressed as a notice.
CONTROL = {
    'agent': 'operator', 'to': AGENT, 'type': 'decision', 'status': 'veto',
    'task_id': 'fixture/indexed-monitor', 'message': '', 'ts_utc': '2026-12-04T11:00:01Z',
    'payload': {'notification': 'informational'},
}



def said(errors, text):
    """The host wraps and colours long error lines; compare without white space and colour codes."""
    plain = re.sub(r'\x1b\[[0-9;]*m', '', errors)
    plain = re.sub(r'\|', '', plain)
    return re.sub(r'\s+', '', text) in re.sub(r'\s+', '', plain)


class Rig:
    def __init__(self, tmp_path):
        from tools.wd_wake_first_publication import publish_first

        self.bundle = tmp_path / ('1' * 40)
        code = self.bundle / 'tools-bootstrap'
        shutil.copytree(ROOT / '.agent-bridge/bin', code / '.agent-bridge/bin')
        (code / 'tools').mkdir()
        for name in ('wd_wake_waiter_lease.ps1', 'wd_wake_guard.ps1'):
            shutil.copyfile(ROOT / 'tools' / name, code / 'tools' / name)
        self.wrapper = self.bundle / 'Invoke-WdBridgePython.ps1'
        self.wrapper.write_text(
            "if ($args[0] -cne 'tools/wd_wake_dispatch_read.py') { throw 'Unexpected test tool' }\n"
            "$dispatch = @($args | Select-Object -Skip 1)\n"
            "[IO.File]::AppendAllText($env:FIXTURE_READS, \"read`n\")\n"
            "$wire = & $env:FIXTURE_PYTHON -B $env:FIXTURE_DISPATCH @dispatch\n"
            "if ($env:FIXTURE_ROW_OFFSET -and $LASTEXITCODE -eq 0) {\n"
            "    $options = @{}\n"
            "    if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) { $options.DateKind = 'String' }\n"
            "    $reply = ConvertFrom-Json -InputObject $wire @options\n"
            "    $reply.result.request.offset = [long]$env:FIXTURE_ROW_OFFSET\n"
            "    $reply | ConvertTo-Json -Depth 32 -Compress\n"
            "} elseif ($env:FIXTURE_OTHER_NONCE -and $LASTEXITCODE -eq 0) {\n"
            "    $wire.Replace('fixture', 'another')\n"
            "} else { $wire }\n",
            encoding='ascii',
        )
        self.monitor = self.bundle / PINNED[0]
        self.manifest = self.bundle / 'deployment-manifest.json'
        pins = {name: hashlib.sha256((self.bundle / name).read_bytes()).hexdigest() for name in PINNED}
        self.manifest.write_text(json.dumps({'schema_version': 1, 'files': pins}), encoding='ascii')

        self.runtime = tmp_path / 'runtime'
        self.log = self.runtime / 'shared/events.jsonl'
        self.log.parent.mkdir(parents=True)
        self.log.write_bytes(b'{"type":"fixture"}\n')
        self.fleet, self.lane = tmp_path / 'run-1', tmp_path / 'lane'
        self.fleet.mkdir()
        self.lane.mkdir()
        (self.fleet / 'wake-log-generation.json').write_text(json.dumps({'generation': GENERATION}), encoding='ascii')
        (self.fleet / 'wake-fleet.json').write_text(json.dumps({
            'schema': 'wd.wake-fleet.v1', 'fleet_run_id': self.fleet.name,
            'lanes': [{'agent': AGENT, 'folder': str(self.lane)}],
        }), encoding='utf-8')
        # The first publication covers the log as it is now; rows appended later are not covered.
        publish_first(self.fleet, self.log)
        self.cursor = tmp_path / 'monitor-cursor.json'
        self.reads = tmp_path / 'reads.txt'
        self.environment = {key: value for key, value in os.environ.items()
                            if not key.upper().startswith(('WD_BRIDGE_', 'AGENT_BRIDGE_', 'CLAUDE_CODE_'))
                            and key.upper() not in ('PSMODULEPATH', 'WD_PAIRED_WAKE_RUN_ID')}
        self.environment.update(
            WD_BRIDGE_BUNDLE_ROOT=str(self.bundle),
            WD_BRIDGE_PYTHON_WRAPPER=str(self.wrapper),
            WD_REBOOT_EXPECTED_MANIFEST_HASH=hashlib.sha256(self.manifest.read_bytes()).hexdigest(),
            FIXTURE_PYTHON=sys.executable,
            FIXTURE_DISPATCH=str(ROOT / 'tools/wd_wake_dispatch_read.py'),
            FIXTURE_READS=str(self.reads),
        )
        self.inbox = ['-NoProfile', '-NonInteractive', '-File', str(self.monitor), '-Agent', AGENT,
                      '-RuntimeRoot', str(self.runtime), '-TargetedOnly', '-IncludeWakeRequests', '-Json',
                      '-ReplayExisting', '-PollIntervalMs', '50', '-StatePath', str(self.cursor)]
        self.indexed = ['-WakeFleetDirectory', str(self.fleet), '-WakeLaneDirectory', str(self.lane),
                        '-WakeFleetRunId', self.fleet.name, '-WakeLogGeneration', GENERATION,
                        '-WakeSessionGeneration', 'session-1']

    def append(self, *events):
        with self.log.open('ab') as stream:
            for event in events:
                stream.write(json.dumps(event).encode('ascii') + b'\n')

    def cover(self):
        """Publish the index over the whole log, as the following publisher does."""
        from tools.wd_wake_first_publication import _write_state
        from tools.wd_wake_offline_index import publish

        publication = publish(self.fleet / 'wake-index/index.sqlite', self.log, self.fleet / 'wake-log-generation.json')
        state = {
            'schema': 'wd.wake-index-state.v1', 'fleet_run_id': self.fleet.name,
            'generation': publication.boundary.log.generation,
            'publisher_pid': os.getpid(), 'state': 'ready', 'boundary': asdict(publication.boundary),
        }
        _write_state(self.fleet / 'wake-index', state)

    def add_to_contract(self, text):
        """Append to the bundle's request contract and pin the bundle again."""
        with (self.bundle / PINNED[3]).open('a', encoding='ascii') as stream:
            stream.write(text)
        pins = {name: hashlib.sha256((self.bundle / name).read_bytes()).hexdigest() for name in PINNED}
        self.manifest.write_text(json.dumps({'schema_version': 1, 'files': pins}), encoding='ascii')
        self.environment['WD_REBOOT_EXPECTED_MANIFEST_HASH'] = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

    def pin_startup(self, ps, change=None):
        """Write a fleet record with the startup cursor at the log's current end; return its SHA-256."""
        reader = self.bundle / 'tools-bootstrap/.agent-bridge/bin/BridgeIncrementalReader.ps1'
        script = (f". '{reader}'; (Read-BridgeEventTail -Path '{self.log}' -MaxLines 1).candidate_cursor"
                  " | ConvertTo-Json -Compress")
        done = subprocess.run([ps, '-NoProfile', '-NonInteractive', '-Command', script],
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        cursor = json.loads(done.stdout)
        if change:
            change(cursor)
        data = json.dumps({
            'schema': 'wd.wake-fleet.v1', 'fleet_run_id': self.fleet.name,
            'index_publication': 'wd.wake-index-state.v1', 'startup_cursor': cursor,
            'lanes': [{'agent': AGENT, 'folder': str(self.lane)}],
        }).encode('utf-8')
        (self.fleet / 'wake-fleet.json').write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def end_run(self):
        (self.fleet / ('wake-stop-' + hashlib.sha256(self.fleet.name.encode()).hexdigest().upper())).touch()

    def lease(self):
        path = self.lane / 'wake-waiter-lease.json'
        try:
            return json.loads(path.read_text(encoding='utf-8'))['state']
        except (OSError, ValueError):
            return None

    def read_count(self):
        return len(self.reads.read_text().split()) if self.reads.exists() else 0

    def run(self, ps, *extra, indexed=True, timeout=40):
        options = [ps, *self.inbox, *(self.indexed if indexed else []), *extra]
        result = subprocess.run(options, env=self.environment, capture_output=True, text=True, timeout=timeout)
        return result.returncode, [json.loads(line) for line in result.stdout.splitlines() if line.strip()], result.stderr


class Running:
    """A monitor that stays up, with its printed rows collected as they come."""

    def __init__(self, rig, ps, *extra):
        self.rig = rig
        self.process = subprocess.Popen(
            [ps, *rig.inbox, *rig.indexed, *extra], env=rig.environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.rows, self.errors = [], []
        self.threads = [threading.Thread(target=self._rows, daemon=True),
                        threading.Thread(target=lambda: self.errors.append(self.process.stderr.read()), daemon=True)]
        for thread in self.threads:
            thread.start()

    def _rows(self):
        for line in self.process.stdout:
            if line.strip():
                self.rows.append((time.monotonic(), json.loads(line)))

    def wait(self, condition, seconds=20):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if condition():
                return True
            if self.process.poll() is not None:
                return condition()
            time.sleep(0.02)
        return False

    def end(self):
        try:
            self.rig.end_run()
            code = self.process.wait(timeout=20)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=5)
        for thread in self.threads:
            thread.join(timeout=5)
        return code, [row for _, row in self.rows], ''.join(self.errors)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def paired_rig(rig):
    root = rig.lane
    rig.lane = root / '.codex-audit'
    rig.lane.mkdir()
    (rig.lane / 'wake-waiter.lock').touch()
    rig.indexed[3] = str(rig.lane)
    rig.indexed[-1] = rig.fleet.name
    rig.cursor = rig.log.parent / f'monitor_{AGENT}.cursor.json'
    rig.inbox[-1] = str(rig.cursor)
    roster = rig.bundle / 'wd-fleet.json'
    roster.write_text(json.dumps({
        'schema_version': 2, 'runtime_root': str(rig.runtime), 'handshake_root': str(rig.fleet.parent),
        'lanes': [{'agent': AGENT, 'agent_uuid': 'fixture-uuid', 'worktree': str(root)}],
    }))
    manifest = json.loads(rig.manifest.read_bytes())
    relative = 'tools-bootstrap/.agent-bridge/bin/BridgeLogReader.ps1'
    manifest['files'][relative] = hashlib.sha256((rig.bundle / relative).read_bytes()).hexdigest()
    manifest['files']['wd-fleet.json'] = hashlib.sha256(roster.read_bytes()).hexdigest()
    rig.manifest.write_text(json.dumps(manifest))
    rig.environment.update(
        WD_REBOOT_EXPECTED_MANIFEST_HASH=hashlib.sha256(rig.manifest.read_bytes()).hexdigest(),
        WD_PAIRED_WAKE_RUN_ID=rig.fleet.name, AGENT_BRIDGE_RUN_ID=rig.fleet.name,
        AGENT_BRIDGE_SESSION_ID=rig.fleet.name, AGENT_BRIDGE_AGENT=AGENT,
        AGENT_BRIDGE_AGENT_UUID='fixture-uuid', AGENT_BRIDGE_RUNTIME_ROOT=str(rig.runtime),
        WD_AGENT_CURRENT_STATE=str(rig.lane / 'wd-current-state.json'),
    )
    (rig.fleet / 'wake-fleet.json').unlink()


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('fault', ['missing', 'malformed', 'wrapper-unavailable'])
def test_paired_missing_optional_record_reads_canonical_once(ps, rig, fault):
    paired_rig(rig)
    if fault == 'malformed':
        body = b'{'
        (rig.fleet / 'wake-fleet.json').write_bytes(body)
        rig.indexed += ['-WakeFleetRecordSha256', hashlib.sha256(body).hexdigest()]
    elif fault == 'wrapper-unavailable':
        (rig.fleet / 'wake-fleet.json').write_text(json.dumps({
            'schema': 'wd.wake-fleet.v1', 'fleet_run_id': rig.fleet.name,
            'lanes': [{'agent': AGENT, 'folder': str(rig.lane)}],
        }))
        rig.wrapper.unlink()
    rig.append(REQUEST)
    code, rows, errors = rig.run(ps, '-MaxIterations', '2')
    assert code == 0, errors
    assert rows == [REQUEST]
    assert 'indexed_start_unavailable' in errors and rig.read_count() == 0
    assert json.loads(rig.cursor.read_bytes())['metadata']['wake_route_reason'] == 'indexed_start_unavailable'
    assert rig.run(ps, '-MaxIterations', '1')[1] == []


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case', ['stopped', 'missing-lock', 'wrong-run', 'wrong-anchor', 'wrong-fleet-pin',
                                  'missing-fleet-wrong-generation', 'missing-generation-wrong-lane',
                                  'unknown-owner', 'indexed-owner'])
def test_paired_canonical_reader_requires_stop_and_exclusive_owner(ps, rig, case):
    paired_rig(rig)
    rig.append(REQUEST)
    lock = rig.lane / 'wake-waiter.lock'
    holder = None
    if case == 'stopped':
        rig.end_run()
    elif case == 'missing-lock':
        lock.unlink()
    elif case == 'wrong-run':
        rig.environment['AGENT_BRIDGE_RUN_ID'] = 'another-run'
    elif case == 'wrong-anchor':
        rig.environment['WD_REBOOT_EXPECTED_MANIFEST_HASH'] = '0' * 64
    elif case == 'wrong-fleet-pin':
        (rig.fleet / 'wake-fleet.json').write_text('{}')
        rig.indexed += ['-WakeFleetRecordSha256', 'f' * 64]
    elif case == 'missing-fleet-wrong-generation':
        (rig.fleet / 'wake-log-generation.json').write_text(json.dumps({'generation': '1' * 32}))
    elif case == 'missing-generation-wrong-lane':
        (rig.fleet / 'wake-log-generation.json').unlink()
        (rig.fleet / 'wake-fleet.json').write_text(json.dumps({
            'schema': 'wd.wake-fleet.v1', 'fleet_run_id': rig.fleet.name,
            'lanes': [{'agent': AGENT, 'folder': str(rig.fleet)}],
        }))
    else:
        script = rig.lane / 'owner.ps1'
        guard = rig.bundle / 'tools-bootstrap/tools/wd_wake_guard.ps1'
        script.write_text(
            "param($Guard,$Lock,$Kind)\n. $Guard\n"
            "$handle = if ($Kind -eq 'indexed-owner') { New-WdWakeWaiterLock $Lock } "
            "else { [IO.File]::Open($Lock,'Open','Read','None') }\n"
            "try { [Console]::WriteLine('ready'); [void][Console]::ReadLine() } finally { $handle.Dispose() }"
        )
        holder = subprocess.Popen([ps, '-NoProfile', '-File', str(script), str(guard), str(lock), case],
                                  text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert holder.stdout.readline().strip() == 'ready'
    try:
        code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    finally:
        if holder:
            holder.communicate('\n', timeout=20)
    assert rows == [] and not rig.cursor.exists()
    assert (code == 0) == (case == 'stopped'), errors
    if case in ('indexed-owner', 'unknown-owner'):
        assert said(errors, 'live waiter lock' if case == 'indexed-owner' else 'lock ownership unknown')


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_without_the_wake_names_the_monitor_is_the_ordinary_one(ps, rig):
    rig.append(REQUEST, CONTROL)
    code, rows, errors = rig.run(ps, '-MaxIterations', '1', indexed=False)
    assert code == 0, errors
    # Log order, at once, with an index that does not cover either row, and no lease.
    assert rows == [REQUEST, CONTROL]
    assert rig.cursor.exists() and rig.read_count() == 0
    assert not list(rig.lane.iterdir())


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_a_bound_request_is_printed_once_the_index_covers_it(ps, rig):
    rig.append(REQUEST)
    canonical = rig.log.read_bytes()
    running = Running(rig, ps)
    try:
        assert running.wait(lambda: rig.lease() == 'waiting')
        time.sleep(1.0)
        # Not covered yet: nothing printed, nothing consumed, and no reader call was made.
        assert running.rows == [] and not rig.cursor.exists() and rig.read_count() == 0
        covered_at = time.monotonic()
        rig.cover()
        assert running.wait(lambda: running.rows and rig.cursor.exists())
        printed_at = running.rows[0][0]
    finally:
        code, rows, errors = running.end()
    assert code == 0, errors
    assert rows == [REQUEST]
    assert rig.read_count() == 1
    assert rig.lease() == 'ended'
    assert rig.log.read_bytes() == canonical
    print(f'covered to printed: {printed_at - covered_at:.2f} s')


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('padding_mb', [4, 8])
def test_pinned_monitor_handles_a_row_beyond_the_index_bound(ps, rig, padding_mb):
    sha = rig.pin_startup(ps)
    options = ['-WakeFleetRecordSha256', sha]
    code, rows, errors = rig.run(ps, *options, '-MaxIterations', '1')
    assert code == 0 and not rows, errors
    before = rig.cursor.read_bytes()
    with rig.log.open('ab') as stream:
        stream.write(b' ' * (padding_mb * 1024 * 1024))
        stream.write(json.dumps(REQUEST).encode('ascii') + b'\n')
    if padding_mb == 8:
        # A permanently out-of-bounds row terminates the invocation at once,
        # without consuming it. A later invocation sees the same checkpoint.
        code, rows, errors = rig.run(ps, *options)
        assert code != 0 and not rows and said(errors, 'record_exceeds_max_bytes'), errors
        assert rig.cursor.read_bytes() == before
    else:
        (rig.fleet / 'wake-index/state.json').write_bytes(b'{"unfinished":')
        code, rows, errors = rig.run(ps, *options, '-MaxIterations', '1')
        assert code == 0 and rows == [REQUEST] and FALLBACK in errors, errors
        assert rig.cursor.read_bytes() != before
        code, rows, errors = rig.run(ps, *options, '-MaxIterations', '1')
        assert code == 0 and not rows, errors


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_a_request_the_index_reports_closed_is_not_printed(ps, rig):
    reply = {
        'agent': AGENT, **REQUEST['expected_responders'][AGENT], 'to': REQUEST['agent'],
        'type': 'message', 'status': 'answered', 'task_id': REQUEST['task_id'],
        'ts_utc': '2026-12-04T11:01:00Z', 'in_reply_to_request_id': REQUEST['request_id'],
        'in_reply_to_request_digest': REQUEST['request_digest'],
        'in_reply_to_requester': {key: REQUEST[key] for key in ('agent', 'agent_uuid', 'session_id', 'run_id')},
        'payload': REQUEST['payload'],
    }
    rig.append(REQUEST, reply, CONTROL)
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code == 0, errors
    # The answered request is settled and consumed; the control row beside it is still printed.
    assert rows == [CONTROL]
    assert rig.cursor.exists() and rig.read_count() == 1


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_a_control_row_never_waits_for_the_index(ps, rig):
    rig.append(REQUEST, CONTROL)
    running = Running(rig, ps)
    try:
        started = time.monotonic()
        assert running.wait(lambda: running.rows, seconds=10)
        control_at = running.rows[0][0]
        time.sleep(0.6)
        # The control came alone; the request of the same page is still held and unconsumed.
        assert [row for _, row in running.rows] == [CONTROL] and not rig.cursor.exists()
        rig.cover()
        assert running.wait(lambda: len(running.rows) == 2 and rig.cursor.exists())
        time.sleep(0.4)
    finally:
        code, rows, errors = running.end()
    assert code == 0, errors
    # Each row once: the control is not printed again when its page is read again.
    assert rows == [CONTROL, REQUEST]
    print(f'monitor start to control: {control_at - started:.2f} s')


# Controls that carry their own request ID, as reviewers and requesters write them.
BOUND_CONTROLS = {
    'changes-requested': {'type': 'decision', 'status': 'changes_requested_review'},
    'veto': {'type': 'decision', 'status': 'veto'},
    'blocked': {'type': 'decision', 'status': 'blocked'},
    'finding': {'type': 'finding', 'status': 'open'},
    'hold': {'type': 'hold', 'status': 'active'},
    'superseded': {'type': 'message', 'status': 'superseded'},
    'replaces': {'type': 'message', 'status': 'requested', 'replaces': 'request-older'},
}


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('shape', sorted(BOUND_CONTROLS))
def test_a_control_with_its_own_request_id_never_waits_for_the_index(ps, rig, shape):
    control = dict(REQUEST, request_id='request-control', request_digest='c' * 64, ts_utc='2026-12-04T11:00:02Z',
                   **BOUND_CONTROLS[shape])
    rig.append(REQUEST, control)
    running = Running(rig, ps, '-WakeHoldLimitMilliseconds', '600000')
    try:
        assert running.wait(lambda: running.rows, seconds=10)
        time.sleep(0.6)
        # The control came alone and at once; the request of the same page still waits.
        assert [row for _, row in running.rows] == [control] and not rig.cursor.exists()
        rig.cover()
        assert running.wait(lambda: len(running.rows) == 2 and rig.cursor.exists())
    finally:
        code, rows, errors = running.end()
    assert code == 0, errors
    assert rows == [control, REQUEST] and FALLBACK not in errors


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_an_uncovered_page_stays_unconsumed_and_is_delivered_by_the_next_monitor(ps, rig):
    rig.append(REQUEST, CONTROL)
    canonical = rig.log.read_bytes()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1', '-WakeReadBudgetMilliseconds', '200',
                                 '-WakeHoldLimitMilliseconds', '60000')
    assert code == 0, errors
    assert rows == [CONTROL] and FALLBACK not in errors
    assert not rig.cursor.exists() and rig.lease() == 'ended' and rig.log.read_bytes() == canonical

    # The next monitor starts from the same saved position: nothing was lost with the page.
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code == 0, errors
    assert rows == [CONTROL, REQUEST] and rig.cursor.exists()
    assert rig.read_count() == 1


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_a_request_the_index_does_not_cover_in_time_is_printed_the_ordinary_way(ps, rig):
    rig.append(REQUEST, CONTROL)
    running = Running(rig, ps, '-WakeReadBudgetMilliseconds', '200', '-WakeHoldLimitMilliseconds', '900')
    try:
        assert running.wait(lambda: len(running.rows) >= 2)
        waited = running.rows[1][0] - running.rows[0][0]
    finally:
        code, rows, errors = running.end()
    assert code == 0, errors
    assert rows == [CONTROL, REQUEST] and rig.cursor.exists()
    assert waited >= 0.5, waited
    assert FALLBACK + ': request request-exact: the index did not cover it within 900 ms' in errors, errors


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case,error', [
    ('past-cover', 'indexed request is outside the observed log prefix'),
    ('other-event', 'referenced canonical row changed'),
    ('other-evidence', 'evidence conflicts with the canonical request observation'),
])
def test_what_the_index_cannot_stand_behind_is_printed_the_ordinary_way(ps, rig, case, error):
    rig.append(REQUEST)
    expected = REQUEST
    options = ['-MaxIterations', '1']
    if case == 'past-cover':
        rig.cover()
        rig.environment['FIXTURE_ROW_OFFSET'] = str(rig.log.stat().st_size)
    elif case == 'other-event':
        # The index knows a request with this id and revision, but the log row is another event.
        rig.cover()
        changed = dict(REQUEST, payload=dict(REQUEST['payload'], nonce='another'))
        rig.log.write_bytes(b'{"type":"fixture"}\n' + json.dumps(changed).encode('ascii') + b'\n')
        expected = changed
    elif case == 'other-evidence':
        # A reader answer about the same id whose event is not the row this monitor read.
        rig.cover()
        rig.environment['FIXTURE_OTHER_NONCE'] = '1'
    canonical = rig.log.read_bytes()
    code, rows, errors = rig.run(ps, *options)
    assert code == 0, errors
    assert FALLBACK in errors and error in errors, errors
    assert rows == [expected] and rig.cursor.exists()
    assert rig.log.read_bytes() == canonical
    assert rig.lease() in (None, 'ended')


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case,error', [
    ('generation', 'indexed log generation mismatch'),
    ('wrapper-pin', 'pin mismatch for Invoke-WdBridgePython.ps1'),
    ('contract-pin', 'pin mismatch for tools-bootstrap/.agent-bridge/bin/BridgeRequestContract.ps1'),
    ('anchor', 'manifest anchor mismatch'),
    ('unpinned-startup', 'The startup cursor requires a pinned fleet record'),
])
def test_inputs_that_cannot_be_trusted_keep_the_route_from_starting(ps, rig, case, error):
    rig.append(REQUEST)
    if case == 'generation':
        rig.indexed[rig.indexed.index('-WakeLogGeneration') + 1] = 'e' * 32
    elif case == 'wrapper-pin':
        with rig.wrapper.open('a', encoding='ascii') as stream:
            stream.write('# changed\n')
    elif case == 'contract-pin':
        with (rig.bundle / PINNED[3]).open('a', encoding='ascii') as stream:
            stream.write('# changed\n')
    elif case == 'anchor':
        rig.environment['WD_REBOOT_EXPECTED_MANIFEST_HASH'] = '0' * 64
    elif case == 'unpinned-startup':
        # A fleet record with a startup cursor, but no hash passed to bind it.
        rig.pin_startup(ps)
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code != 0 and said(errors, 'indexed route cannot start') and said(errors, error), errors
    assert rows == [] and not rig.cursor.exists() and FALLBACK not in errors
    assert rig.lease() in (None, 'ended')


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_three_uncovered_requests_in_a_row_set_the_index_aside(ps, rig):
    first, second, third, fourth = (dict(REQUEST, request_id=f'request-{n}', request_digest=str(n) * 64)
                                    for n in range(1, 5))
    rig.append(first)
    running = Running(rig, ps, '-WakeReadBudgetMilliseconds', '100', '-WakeHoldLimitMilliseconds', '300')
    try:
        for count, event in ((1, second), (2, third), (3, fourth)):
            assert running.wait(lambda: len(running.rows) >= count)
            rig.append(event)
        assert running.wait(lambda: len(running.rows) >= 4)
    finally:
        code, rows, errors = running.end()
    assert code == 0, errors
    assert rows == [first, second, third, fourth]
    assert errors.count('the index did not cover it within 300 ms') == 3, errors
    assert 'index set aside for this monitor after 3 requests in a row' in errors


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_the_indexed_route_needs_the_agent_inbox(ps, rig):
    rig.append(REQUEST)
    rig.inbox.remove('-TargetedOnly')
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code != 0 and 'needs the agent inbox' in errors, errors
    assert rows == [] and not rig.cursor.exists()


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_a_pinned_startup_cursor_delivers_what_came_before_the_monitor(ps, rig):
    early = dict(CONTROL, message='before the fleet start')
    rig.append(early)
    sha = rig.pin_startup(ps)
    second = dict(REQUEST, request_id='request-second', request_digest='b' * 64)
    rig.append(REQUEST, second)
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1', '-WakeFleetRecordSha256', sha)
    assert code == 0, errors
    assert rows == [REQUEST, second] and FALLBACK not in errors
    # Saved progress on the same log after the startup cursor is kept.
    third = dict(REQUEST, request_id='request-third', request_digest='c' * 64)
    rig.append(third)
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1', '-WakeFleetRecordSha256', sha)
    assert code == 0, errors
    assert rows == [third]


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_progress_saved_before_the_fleet_start_gives_way_to_the_startup_cursor(ps, rig):
    early = dict(CONTROL, message='seen by an earlier monitor')
    rig.append(early)
    code, rows, errors = rig.run(ps, '-MaxIterations', '1', indexed=False)
    assert code == 0 and rows == [early] and rig.cursor.exists(), errors
    rig.append(dict(CONTROL, message='before the fleet start'))
    sha = rig.pin_startup(ps)
    rig.append(REQUEST)
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1', '-WakeFleetRecordSha256', sha)
    assert code == 0, errors
    assert rows == [REQUEST] and FALLBACK not in errors


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('case,error', [
    ('hash', 'Fleet record SHA-256 mismatch'),
    ('past-end', 'pinned startup cursor does not match the canonical log'),
    ('inside-row', 'pinned startup cursor does not match the canonical log: cursor_not_lf_boundary'),
])
def test_a_startup_cursor_that_cannot_be_bound_keeps_the_route_from_starting(ps, rig, case, error):
    moves = {'past-end': 10 ** 6, 'inside-row': 5}
    change = (lambda cursor: cursor.update(offset=cursor['offset'] + moves[case])) if case in moves else None
    sha = rig.pin_startup(ps, change)
    rig.append(REQUEST)
    rig.cover()
    if case == 'hash':
        sha = '0' * 64
    code, rows, errors = rig.run(ps, '-MaxIterations', '1', '-WakeFleetRecordSha256', sha)
    assert code != 0 and said(errors, 'indexed route cannot start') and said(errors, error), errors
    assert rows == [] and not rig.cursor.exists() and rig.lease() in (None, 'ended')


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_one_waiter_per_lane_and_a_fleet_end_ends_a_waiting_monitor(ps, rig):
    rig.append(REQUEST)
    running = Running(rig, ps, '-WakeHoldLimitMilliseconds', '600000')
    try:
        assert running.wait(lambda: rig.lease() == 'waiting')
        # A second monitor of the lane is no second owner: it does not start.
        code, rows, errors = rig.run(ps, '-MaxIterations', '1')
        assert code != 0 and 'already has a waiter' in errors and FALLBACK not in errors, errors
        assert rows == [] and rig.lease() == 'waiting'
    finally:
        # The run ends while the first monitor waits inside a read for coverage.
        code, rows, errors = running.end()
    assert code == 0, errors
    assert rows == [] and not rig.cursor.exists() and rig.lease() == 'ended'
    # A monitor of an ended run ends quietly at once.
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code == 0 and rows == [] and FALLBACK not in errors, errors


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_an_exiting_monitor_ends_after_its_first_delivery(ps, rig):
    rig.append(REQUEST)
    rig.cover()
    code, rows, errors = rig.run(ps, '-ExitAfterDelivery')
    assert code == 0, errors
    assert rows == [REQUEST] and rig.cursor.exists() and rig.lease() == 'ended'
    # The next exiting run starts after the consumed page and delivers only what is new.
    rig.inbox.remove('-ReplayExisting')
    rig.append(CONTROL)
    code, rows, errors = rig.run(ps, '-ExitAfterDelivery')
    assert code == 0, errors
    assert rows == [CONTROL] and rig.read_count() == 1


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_an_exiting_monitor_wakes_on_a_control_and_then_waits_for_the_request(ps, rig):
    rig.append(REQUEST, CONTROL)
    # The control wakes at once, while the request of the same page is not covered yet.
    code, rows, errors = rig.run(ps, '-ExitAfterDelivery')
    assert code == 0, errors
    assert rows == [CONTROL] and not rig.cursor.exists()
    printed = json.loads(Path(str(rig.cursor) + '.printed.json').read_text(encoding='utf-8'))
    assert len(printed) == 1
    # The next run does not print the control again and does not end on it: it waits for the
    # index, then delivers the request and ends.
    running = Running(rig, ps, '-ExitAfterDelivery')
    try:
        time.sleep(1.5)
        assert running.process.poll() is None and running.rows == []
        rig.cover()
        assert running.wait(lambda: running.process.poll() is not None, seconds=20)
    finally:
        code, rows, errors = running.end()
    assert code == 0, errors
    assert rows == [REQUEST] and rig.cursor.exists()


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize('content,error', [
    ('{"keys": []}', 'not a list'),
    ('["not a key"]', 'invalid key'),
    ('[1]', 'invalid key'),
    ('', 'invalid size'),
])
def test_an_exiting_monitor_refuses_a_printed_record_it_cannot_trust(ps, rig, content, error):
    rig.append(CONTROL)
    Path(str(rig.cursor) + '.printed.json').write_text(content, encoding='ascii')
    code, rows, errors = rig.run(ps, '-ExitAfterDelivery', indexed=False)
    assert code != 0 and error in errors, errors
    assert rows == [] and not rig.cursor.exists()


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_exit_after_delivery_needs_the_agent_inbox(ps, rig):
    rig.append(CONTROL)
    rig.inbox.remove('-IncludeWakeRequests')
    code, rows, errors = rig.run(ps, '-ExitAfterDelivery', indexed=False)
    assert code != 0 and 'needs the agent inbox' in errors, errors
    assert rows == []



@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_a_repost_with_a_new_timestamp_is_the_same_request(ps, rig):
    rig.append(REQUEST)
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code == 0 and rows == [REQUEST], errors
    # The index answers with the first copy; the monitor reads the second. The shared rule in the
    # pinned request contract (Test-BridgeSameIndexedRequest) knows them as one request.
    repost = dict(REQUEST, ts_utc='2026-12-04T11:05:00Z')
    rig.append(repost)
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code == 0 and rows == [repost], errors
    assert FALLBACK not in errors and rig.read_count() == 2, errors


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
def test_without_the_shared_rule_a_repost_is_printed_the_ordinary_way(ps, rig):
    # A bundle whose request contract has no shared rule: the whole event must match.
    contract = rig.bundle / PINNED[3]
    text = contract.read_text(encoding='ascii').replace('function Test-BridgeSameIndexedRequest', 'function Test-RemovedRule')
    contract.write_text(text, encoding='ascii')
    rig.add_to_contract('')
    rig.append(REQUEST)
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code == 0 and rows == [REQUEST], errors
    repost = dict(REQUEST, ts_utc='2026-12-04T11:05:00Z')
    rig.append(repost)
    rig.cover()
    code, rows, errors = rig.run(ps, '-MaxIterations', '1')
    assert code == 0 and rows == [repost], errors
    assert said(errors, FALLBACK + ': request request-exact: Indexed monitor evidence conflicts'), errors
