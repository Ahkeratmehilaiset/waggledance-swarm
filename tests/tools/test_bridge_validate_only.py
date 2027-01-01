# SPDX-License-Identifier: BUSL-1.1
"""Standalone synthetic tests for Watch-Bridge.ps1 -ValidateOnly (6c0d1f41d + 96add4cbe).

Uses the existing ``isolated_session`` fixture from ``test_bridge_indexed_session``
to invoke the pinned copy of ``Watch-Bridge.ps1`` directly with ``-ValidateOnly``
(no background watcher job, no Start-AgentBridgeSession launch, no live state).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from test_bridge_indexed_session import isolated_session  # noqa: F401
from test_wd_reboot_bundle import LANE_TEST_SHELLS


VALIDATE_DRIVER = r"""
param($Watcher, $Runtime, $ReadyPath, $Fleet, $Lane, $Generation, $Case, $FleetSha256 = '')
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$options = @{
    Agent = 'codex-fixture'
    RuntimeRoot = $Runtime
    ReadyPath = $ReadyPath
    ValidateOnly = $true
}
if ($Case -cne 'legacy') {
    $options.WakeFleetDirectory = $Fleet
    $options.WakeLaneDirectory = $Lane
    $options.WakeFleetRunId = 'fleet-fixture'
    $options.WakeLogGeneration = if (
        $Case -cin @('wrong-generation', 'unpinned-startup-cursor', 'pinned-no-publication')
    ) { 'e' * 32 } else { $Generation }
    $options.WakeSessionGeneration = 'watcher-fixture'
    if ($FleetSha256) { $options.WakeFleetRecordSha256 = $FleetSha256 }
}

try {
    $items = @(& $Watcher @options)
    [ordered]@{
        count = $items.Count
        sentinel = if ($items.Count -eq 1) { $items[0] } else { $items }
        jobs = @(Get-Job -Name 'agent-bridge-watcher-codex-fixture' -ErrorAction SilentlyContinue).Count
    } | ConvertTo-Json -Depth 6 -Compress
} catch {
    [ordered]@{
        count = 0
        error = $_.Exception.Message
        jobs = @(Get-Job -Name 'agent-bridge-watcher-codex-fixture' -ErrorAction SilentlyContinue).Count
    } | ConvertTo-Json -Depth 6 -Compress
}
"""


_EXPECTED_ERRORS = {
    'disabled': 'Indexed wake ValidateOnly is unavailable when WAGGLE_BRIDGE_WAKE_ENABLED=0',
    'paired': 'Indexed wake ValidateOnly is not supported for paired wake',
    'paired-whitespace': 'Indexed wake ValidateOnly is not supported for paired wake',
    'legacy': 'Indexed wake ValidateOnly requires unpaired indexed wake parameters',
    'wrong-generation': 'Indexed wake log generation mismatch',
    'unpinned-startup-cursor': 'The startup cursor requires a pinned fleet record',
    'pinned-no-publication': 'Pinned startup cursor requires the index publication contract',
}


def _snapshot_tree(root: Path) -> dict[str, bytes | None]:
    snap: dict[str, bytes | None] = {}
    for entry in sorted(root.rglob('*')):
        rel = entry.relative_to(root).as_posix()
        snap[rel] = None if entry.is_dir() else entry.read_bytes()
    return snap


@pytest.mark.skipif(os.name != 'nt', reason='Watch-Bridge ValidateOnly requires Windows')
@pytest.mark.parametrize('ps', LANE_TEST_SHELLS)
@pytest.mark.parametrize(
    'case',
    [
        'valid',
        'valid-pinned-metadata-only',
        'disabled',
        'paired',
        'paired-whitespace',
        'legacy',
        'wrong-generation',
        'unpinned-startup-cursor',
        'pinned-no-publication',
    ],
)
def test_watch_bridge_validate_only_contract(ps, isolated_session, case):
    driver_path, starter, runtime, fleet, lane, generation, base_env = isolated_session
    watcher = starter.with_name('Watch-Bridge.ps1')
    validate_driver = driver_path.with_name('validate_only_driver.ps1')
    validate_driver.write_text(VALIDATE_DRIVER, encoding='ascii')

    env = dict(base_env)
    if case == 'disabled':
        env['WAGGLE_BRIDGE_WAKE_ENABLED'] = '0'
    elif case == 'paired':
        env['WD_PAIRED_WAKE_RUN_ID'] = 'paired-fixture'
    elif case == 'paired-whitespace':
        env['WD_PAIRED_WAKE_RUN_ID'] = '   '

    fleet_sha256 = ''
    if case in ('valid-pinned-metadata-only', 'unpinned-startup-cursor', 'pinned-no-publication'):
        fleet_path = fleet / 'wake-fleet.json'
        fleet_record = json.loads(fleet_path.read_bytes())
        # Synthetic metadata-only cursor matching consumer shape (actual synthetic
        # fixture tail byte count, well-formed 8:16 placeholder identity, null
        # canonical reader generation). -ValidateOnly checks Tier-1 metadata only;
        # no real filesystem handle identity claim or live log is asserted here.
        fixture_tail_bytes = len((runtime / 'shared' / 'events.jsonl').read_bytes())
        fleet_record['startup_cursor'] = {
            'offset': fixture_tail_bytes,
            'file_identity': 'windows-v1:00000001:0000000000000001',
            'generation': None,
        }
        if case == 'valid-pinned-metadata-only':
            fleet_record['index_publication'] = 'wd.wake-index-state.v1'
        elif case == 'unpinned-startup-cursor':
            # Inject downstream schema + generation faults to prove 96add4cbe rejects
            # unpinned startup_cursor BEFORE schema validation and generation check.
            fleet_record['schema'] = 'wrong-schema'
        elif case == 'pinned-no-publication':
            # Inject downstream lane + generation faults to prove 96add4cbe rejects
            # missing publication contract BEFORE lane match and generation check.
            fleet_record['lanes'][0]['folder'] = str(fleet / 'wrong-lane')
        fleet_bytes = json.dumps(fleet_record).encode('ascii')
        fleet_path.write_bytes(fleet_bytes)
        if case in ('valid-pinned-metadata-only', 'pinned-no-publication'):
            fleet_sha256 = hashlib.sha256(fleet_bytes).hexdigest()

    # Non-existent RuntimeRoot and explicit ReadyPath prove ValidateOnly returns
    # before bridgeRoot mkdir, ReadyPath creation, lock/lease writes, or runtime I/O.
    unused_runtime = runtime / 'validate-only-must-not-create'
    ready_path = runtime / ('wake-watcher-ready-' + 'a' * 32)

    runtime_before = _snapshot_tree(runtime)
    fleet_before = _snapshot_tree(fleet)
    lane_before = _snapshot_tree(lane)

    cmd = [
        ps, '-NoProfile', '-NonInteractive', '-File', str(validate_driver),
        str(watcher), str(unused_runtime), str(ready_path),
        str(fleet), str(lane), generation, case,
    ]
    if fleet_sha256:
        cmd.append(fleet_sha256)

    result = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reply = json.loads(result.stdout.lstrip('\ufeff'))
    assert reply['jobs'] == 0

    if case in ('valid', 'valid-pinned-metadata-only'):
        assert 'error' not in reply, reply
        assert reply['count'] == 1, reply
        assert reply['sentinel'] == {
            'schema': 'wd.watch-bridge-validate.v1',
            'status': 'validated',
            'agent': 'codex-fixture',
            'fleet_run_id': fleet.name,
            'log_generation': generation,
        }
    else:
        assert reply['count'] == 0, reply
        assert _EXPECTED_ERRORS[case] in reply['error'], reply

    # Zero runtime, ready-marker, lock, or lease side effects in every case.
    assert not unused_runtime.exists()
    assert not ready_path.exists()
    assert list(runtime.glob('wake-watcher-ready-*')) == []
    assert not (lane / 'wake-waiter.lock').exists()
    assert not (lane / 'wake-waiter-lease.json').exists()
    assert _snapshot_tree(runtime) == runtime_before
    assert _snapshot_tree(fleet) == fleet_before
    assert _snapshot_tree(lane) == lane_before
