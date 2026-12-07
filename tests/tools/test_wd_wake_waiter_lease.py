# SPDX-License-Identifier: Apache-2.0
"""Verify the waiter publishes a complete lease that the existing guard can read."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from dataclasses import asdict

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(os.name != "nt", reason="Windows fleet waiter")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_fleet_waiter_reads_pinned_request(host, tmp_path):
    from tools.wd_wake_first_publication import publish_first
    from tools.wd_wake_offline_index import publish

    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    lane, run = tmp_path / "lane", tmp_path / "run-1"
    lane.mkdir()
    run.mkdir()
    agent = "test-lane"
    (run / "wake-fleet.json").write_text(json.dumps({
        "schema": "wd.wake-fleet.v1", "fleet_run_id": run.name,
        "lanes": [{"agent": agent, "folder": str(lane)}],
    }))
    generation = run / "wake-log-generation.json"
    generation.write_text(json.dumps({"generation": "d" * 32}))
    log, db = tmp_path / "events.jsonl", tmp_path / "capture.sqlite"
    log.write_text(json.dumps({
        "agent": "operator", "to": agent, "type": "message", "status": "requested",
        "task_id": "test/read", "request_id": "fixture", "request_digest": "a" * 64,
        "expected_responders": {agent: {"agent_uuid": "uuid", "session_id": "s", "run_id": "r"}},
        "ts_utc": "2026-12-03T11:00:00Z", "payload": {"task_revision": "1"},
    }) + "\n")
    boundary = publish(db, log, generation).boundary
    publish_first(run, log)
    wrapper = tmp_path / "wrapper.ps1"
    wrapper.write_text("""
if ($args[0] -cne 'tools/wd_wake_dispatch_read.py') { throw 'Unexpected entry point' }
& $env:WD_TEST_PYTHON @args
if ($env:WD_TEST_STOP) { Request-WdWakeWaiterStop $env:WD_RUN 'run-1' }
""")
    script = r"""
$ErrorActionPreference = 'Stop'
. ./tools/wd_wake_waiter_lease.ps1
$session = Open-WdWakeWaiterLease -Directory $env:WD_LANE -FleetDirectory $env:WD_RUN -FleetRunId run-1 -Agent test-lane -SessionGeneration s
try {
    $read = @{Session=$session; Boundary=($env:WD_TEST_BOUNDARY | ConvertFrom-Json); IndexPath=$env:WD_TEST_DB; LogPath=$env:WD_TEST_LOG; RequestId='fixture'}
    $implicit = Read-WdWakeWaiterRequest -Session $session -LogPath $env:WD_TEST_LOG -RequestId fixture -Revision '1' | ConvertFrom-Json
    if ($implicit.coverage -cne 'known' -or $implicit.result.request.event.request_id -cne 'fixture') {throw 'Failed fleet handoff'}
    $wire = Read-WdWakeWaiterRequest @read -Revision '1' | ConvertFrom-Json
    if ($wire.coverage -cne 'known' -or $wire.result.request.event.request_id -cne 'fixture') { throw 'Expected request' }
    $wire = Read-WdWakeWaiterRequest @read -Revision 1 | ConvertFrom-Json
    if ($wire.coverage -cne 'unknown' -or $null -ne $wire.result) { throw 'Revision type lost' }
    $read.Boundary.log.generation = 'e' * 32
    try { Read-WdWakeWaiterRequest @read -Revision '1'; throw 'Stale boundary accepted' }
    catch { if ($_.Exception.Message -notmatch 'generation mismatch') { throw } }
    $read.Boundary.log.generation = $session.LogGeneration
    $env:WD_TEST_STOP = '1'
    try { Read-WdWakeWaiterRequest @read -Revision '1'; throw 'Stop during read ignored' }
    catch [OperationCanceledException] {}
} finally { $session.Lock.Dispose() }
"""
    proc = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                          cwd=ROOT, env={**os.environ, "WD_BRIDGE_PYTHON_WRAPPER": str(wrapper),
                          "WD_REBOOT_EXPECTED_MANIFEST_HASH": "b" * 64,
                          "WD_TEST_PYTHON": sys.executable, "WD_TEST_STOP": "", "WD_LANE": str(lane),
                          "WD_RUN": str(run), "WD_TEST_BOUNDARY": json.dumps(asdict(boundary)),
                          "WD_TEST_DB": str(db), "WD_TEST_LOG": str(log)}, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr


WAIT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. ./tools/wd_wake_waiter_lease.ps1
function Deadline([double]$seconds) {
    [Diagnostics.Stopwatch]::GetTimestamp() + [long]($seconds * [Diagnostics.Stopwatch]::Frequency)
}
function Expect($got, [string]$name, [string]$status, [bool]$expired, [int]$reads, [string]$reason) {
    $line = "$name -> $($got.Status) expired=$($got.Expired) reads=$($got.Reads) ms=$($got.WaitedMilliseconds) offset=$($got.BoundaryOffset) reason=$($got.Reason)"
    [Console]::Out.WriteLine($line)
    if ($got.Status -cne $status -or $got.Expired -ne $expired -or $got.Reads -ne $reads -or $got.Reason -notmatch $reason) { throw "unexpected: $line" }
}
$statePath = Join-Path $env:WD_RUN 'wake-index\state.json'
$session = Open-WdWakeWaiterLease -Directory $env:WD_LANE -FleetDirectory $env:WD_RUN -FleetRunId run-1 -Agent test-lane -SessionGeneration s
try {
    $wait = @{Session=$session; LogPath=$env:WD_TEST_LOG}
    $first = (Get-Item -LiteralPath $env:WD_TEST_LOG).Length

    $initialState = [IO.File]::ReadAllText($statePath)
    [IO.File]::Delete($statePath)
    $got = Wait-WdWakeWaiterRequest @wait -RequestId fixture -Revision '1' -CoverOffset $first -DeadlineTimestamp (Deadline 1)
    Expect $got 'declared publisher starting' unavailable $true 0 'deadline reached: waiting for the first index publication'
    [IO.File]::WriteAllText($statePath, $initialState)

    # A row the first publication already covers: one read, no waiting on the state record.
    $got = Wait-WdWakeWaiterRequest @wait -RequestId fixture -Revision '1' -CoverOffset $first -DeadlineTimestamp (Deadline 30)
    Expect $got 'covered at once' known $false 1 '\A\z'
    if (($got.Wire | ConvertFrom-Json).result.request.event.request_id -cne 'fixture') { throw 'wrong request' }

    # A row appended now: the following publisher commits a later boundary, then one read.
    $bytes = [Text.Encoding]::UTF8.GetBytes($env:WD_TEST_ROW + "`n")
    $stream = [IO.File]::Open($env:WD_TEST_LOG, 'Append', 'Write', ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
    $second = $first + $bytes.Length
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)
    Expect $got 'appended, then covered' known $false 1 '\A\z'
    if ($got.BoundaryOffset -ne $second -or ($got.Wire | ConvertFrom-Json).result.request.event.request_id -cne 'later') { throw 'wrong boundary or request' }
    # The publisher can be ahead of the watcher's cursor. Even the final LF of
    # the request must have passed the cursor before it can produce a wake hint.
    foreach ($cursor in $first, ($second - 1)) {
        $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $cursor -DeadlineTimestamp (Deadline 30)
        Expect $got 'request past cursor' unavailable $false 1 'outside the observed log prefix'
        if ($null -ne $got.Wire) { throw 'request beyond the cursor escaped as evidence' }
    }
    $got = Wait-WdWakeWaiterRequest @wait -RequestId fixture -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)
    Expect $got 'earlier request within cursor' known $false 1 '\A\z'
    # The single read is as it was.
    if ((Read-WdWakeWaiterRequest -Session $session -LogPath $env:WD_TEST_LOG -RequestId later -Revision '1' | ConvertFrom-Json).coverage -cne 'known') { throw 'single read changed' }

    # A row no boundary reaches: unavailable when the deadline comes, and no read was made.
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset ($second + 1) -DeadlineTimestamp (Deadline 1)
    Expect $got 'never covered' unavailable $true 0 'deadline reached: the committed boundary at \d+ has not reached the row at \d+'
    if ($got.WaitedMilliseconds -lt 900 -or $got.WaitedMilliseconds -gt 2500) { throw 'deadline not kept' }
    # A deadline that has already passed starts no read.
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline -1)
    Expect $got 'deadline already passed' unavailable $true 0 'no time left to start the read'

    # A covered row that does not bind (the revision as a number): the reader's answer, at once, not tried again.
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision 1 -CoverOffset $second -DeadlineTimestamp (Deadline 30)
    Expect $got 'does not bind' unavailable $false 1 'absent'
    if (($got.Wire | ConvertFrom-Json).coverage -cne 'unknown' -or $got.WaitedMilliseconds -gt 15000) { throw 'bind failure waited or lost its answer' }

    # A slow wrapper call: the deadline ends the wait, the read is left to finish, and no second read starts beside it.
    $env:WD_TEST_DELAY_MS = '4000'
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 1)
    Expect $got 'slow wrapper' unavailable $true 1 'the read at the committed boundary has not returned'
    if ($got.WaitedMilliseconds -gt 2500) { throw 'slow wrapper call outlived the deadline' }
    $env:WD_TEST_DELAY_MS = ''
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 0.5)
    Expect $got 'earlier read still out' unavailable $true 0 'an earlier read has not returned'
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)
    Expect $got 'after the slow read returned' known $false 1 '\A\z'

    # State records. The publisher writes only when the log changes, so these stay as written.
    $ready = [IO.File]::ReadAllText($statePath)
    $record = $ready | ConvertFrom-Json
    function Put($value) { [IO.File]::WriteAllText($statePath, $(if ($value -is [string]) { $value } else { $value | ConvertTo-Json -Compress -Depth 8 })) }
    function Variant([hashtable]$change) {
        $copy = $ready | ConvertFrom-Json
        foreach ($key in $change.Keys) { $copy.$key = $change[$key] }
        Put $copy
    }
    # A boundary the index no longer has: the answer stands while the record still names it,
    # and when the record has moved on the read is made once more, at the boundary it names now.
    $copy = $ready | ConvertFrom-Json; $copy.boundary.snapshot_id = 999; Put $copy
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)
    Expect $got 'boundary gone, record unchanged' unavailable $false 1 'pinned index boundary is unavailable'
    $spare = Join-Path $env:WD_RUN 'ready-copy.json'
    [IO.File]::WriteAllText($spare, $ready)
    $env:WD_TEST_STATE = $statePath; $env:WD_TEST_RESTORE = $spare
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)
    Expect $got 'boundary gone, record moved on' known $false 2 '\A\z'
    $building = [ordered]@{schema=$record.schema; fleet_run_id=$record.fleet_run_id; generation=$record.generation; publisher_pid=$record.publisher_pid; state='building'}
    Put $building
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 1)
    Expect $got 'publication running' unavailable $true 0 'deadline reached: an index publication is running'
    $building.state = 'awaiting_append'; Put $building
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 1)
    Expect $got 'incomplete final row' unavailable $true 0 'deadline reached: waiting for the end of the last log row'
    foreach ($word in 'failed', 'stopped', 'Other Word') {
        $building.state = $word; Put $building
        $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)
        Expect $got "state $word" unavailable $false 0 $(if ($word -ceq 'Other Word') { 'wake index state is not recognized' } else { "wake index state is $word" })
    }
    $refusals = [ordered]@{
        'other run' = { Variant @{fleet_run_id='run-0'} }
        'other generation' = { Variant @{generation=('e' * 32)} }
        'other schema' = { Variant @{schema='wd.wake-index-state.v2'} }
        'a list' = { Put '[1]' }
        'too large' = { Put ('{"pad":"' + ('a' * 5000) + '"}') }
        'boundary of another generation' = { $copy = $ready | ConvertFrom-Json; $copy.boundary.log.generation = 'e' * 32; Put $copy }
    }
    foreach ($name in $refusals.Keys) {
        & $refusals[$name]
        $thrown = ''
        try { [void](Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)) } catch { $thrown = $_.Exception.Message }
        [Console]::Out.WriteLine("$name -> threw: $thrown")
        if ($thrown -notmatch 'does not belong to this fleet run|Unreadable wake index state|generation mismatch') { throw "accepted: $name" }
    }
    $malformed = [ordered]@{
        'not JSON' = { Put '{' }
        'state as a number' = { Variant @{state=7} }
        'no boundary' = { Variant @{boundary=$null} }
        'partial row with a boundary' = { Variant @{state='awaiting_append'} }
        'offset as text' = { $copy = $ready | ConvertFrom-Json; $copy.boundary.log.offset = 'x'; Put $copy }
    }
    foreach ($name in $malformed.Keys) {
        & $malformed[$name]
        $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)
        Expect $got $name unavailable $false 0 'Unreadable wake index state'
        if ($null -ne $got.Wire) { throw 'malformed publication produced index evidence' }
    }
    [IO.File]::Delete($statePath)
    $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)
    Expect $got 'no record' unavailable $false 0 'no wake index state record'
    # A record held open without sharing, as during its replacement: waited for, then read.
    Put $ready
    $held = [IO.File]::Open($statePath, 'Open', 'Read', 'None')
    try {
        $got = Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 1)
        Expect $got 'record being replaced' unavailable $true 0 'deadline reached: the index state record is being replaced'
    } finally { $held.Dispose() }

    # The fleet stop: raised while the read is out, and before any wait.
    $env:WD_TEST_STOP_PATH = $session.StopPath
    try { [void](Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset $second -DeadlineTimestamp (Deadline 30)); throw 'stop during the read ignored' }
    catch [OperationCanceledException] { [Console]::Out.WriteLine('stop during the read -> cancelled') }
    try { [void](Wait-WdWakeWaiterRequest @wait -RequestId later -Revision '1' -CoverOffset ($second + 1) -DeadlineTimestamp (Deadline 30)); throw 'stop before the wait ignored' }
    catch [OperationCanceledException] { [Console]::Out.WriteLine('stop before the wait -> cancelled') }
} finally { $session.Lock.Dispose() }
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows fleet waiter")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_fleet_waiter_waits_for_an_appended_request_inside_one_deadline(host, tmp_path):
    from tools.wd_wake_first_publication import publish_first

    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    lane, run = tmp_path / "lane", tmp_path / "run-1"
    lane.mkdir()
    run.mkdir()
    agent = "test-lane"
    (run / "wake-fleet.json").write_text(json.dumps({
        "schema": "wd.wake-fleet.v1", "fleet_run_id": run.name,
        "index_publication": "wd.wake-index-state.v1",
        "lanes": [{"agent": agent, "folder": str(lane)}],
    }))
    (run / "wake-log-generation.json").write_text(json.dumps({"generation": "d" * 32}))

    def row(request_id):
        return json.dumps({
            "agent": "operator", "to": agent, "type": "message", "status": "requested",
            "task_id": "test/read", "request_id": request_id, "request_digest": "a" * 64,
            "expected_responders": {agent: {"agent_uuid": "uuid", "session_id": "s", "run_id": "r"}},
            "ts_utc": "2026-12-03T11:00:00Z", "payload": {"task_revision": "1"},
        })

    log = tmp_path / "events.jsonl"
    log.write_bytes((row("fixture") + "\n").encode())
    wrapper = tmp_path / "wrapper.ps1"
    wrapper.write_text("""
if ($args[0] -cne 'tools/wd_wake_dispatch_read.py') { throw 'Unexpected entry point' }
if ($env:WD_TEST_DELAY_MS) { Start-Sleep -Milliseconds ([int]$env:WD_TEST_DELAY_MS) }
& $env:WD_TEST_PYTHON @args
if ($env:WD_TEST_STOP_PATH) { [IO.File]::WriteAllBytes($env:WD_TEST_STOP_PATH, [byte[]]@()) }
if ($env:WD_TEST_RESTORE) { [IO.File]::Copy($env:WD_TEST_RESTORE, $env:WD_TEST_STATE, $true); $env:WD_TEST_RESTORE = '' }
""")
    # The run's own publisher, following the log as the offline follow mode does.
    outcome = {}
    publisher = threading.Thread(
        target=lambda: outcome.update(state=publish_first(run, log, follow=True)), daemon=True)
    publisher.start()
    stop = run / ("wake-stop-" + hashlib.sha256(run.name.encode()).hexdigest().upper())
    try:
        state = run / "wake-index" / "state.json"
        for _ in range(400):
            if state.exists() and json.loads(state.read_text()).get("state") == "ready":
                break
            threading.Event().wait(0.05)
        else:
            pytest.fail("first publication did not become ready")
        proc = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-Command", WAIT_SCRIPT], cwd=ROOT,
            env={**os.environ, "WD_BRIDGE_PYTHON_WRAPPER": str(wrapper),
                 "WD_REBOOT_EXPECTED_MANIFEST_HASH": "b" * 64, "WD_TEST_PYTHON": sys.executable,
                 "WD_TEST_DELAY_MS": "", "WD_TEST_STOP_PATH": "", "WD_TEST_RESTORE": "", "WD_TEST_STATE": "", "WD_LANE": str(lane), "WD_RUN": str(run),
                 "WD_TEST_LOG": str(log), "WD_TEST_ROW": row("later")},
            capture_output=True, text=True, timeout=240)
    finally:
        stop.touch()
        publisher.join(30)
    print(proc.stdout)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not publisher.is_alive() and outcome["state"]["state"] == "stopped"


@pytest.mark.skipif(os.name != "nt", reason="Windows waiter lock")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_fleet_waiter_opens_only_for_its_recorded_directory(host, tmp_path):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    lane, run = tmp_path / "lane", tmp_path / "run-1"
    lane.mkdir()
    run.mkdir()
    (run / "wake-fleet.json").write_text(json.dumps({
        "schema": "wd.wake-fleet.v1", "fleet_run_id": run.name,
        "lanes": [{"agent": "test-lane", "folder": str(lane)}],
    }))
    (run / "wake-log-generation.json").write_text(json.dumps({"generation": "d" * 32}))
    script = r"""
$ErrorActionPreference = 'Stop'
. ./tools/wd_wake_waiter_lease.ps1
$open = @{Directory=$env:WD_LANE; FleetDirectory=$env:WD_RUN; FleetRunId='run-1'; Agent='test-lane'; SessionGeneration='s1'}
foreach ($change in @{Agent='other-lane'}, @{FleetRunId='old-run'}, @{Directory=$env:WD_RUN}) {
    $argsForOpen = $open.Clone()
    foreach ($key in $change.Keys) { $argsForOpen[$key] = $change[$key] }
    $failed = $false
    try { $bad = Open-WdWakeWaiterLease @argsForOpen } catch { $failed = $true }
    if (!$failed) { throw 'unmatched fleet waiter accepted' }
}
$token = Join-Path $env:WD_RUN 'wake-log-generation.json'
$original = [IO.File]::ReadAllText($token)
foreach ($invalid in '{}', '{"generation":["bad"]}', ('a' * 4097)) {
    [IO.File]::WriteAllText($token, $invalid)
    $failed = $false
    try { $bad = Open-WdWakeWaiterLease @open } catch { $failed = $true }
    if (!$failed) {throw 'bad private token accepted'}
}
[IO.File]::WriteAllText($token, $original)
if (Test-Path (Join-Path $env:WD_LANE 'wake-waiter.lock')) {throw 'invalid input created a lane lock'}
$session = Open-WdWakeWaiterLease @open
try {
    if ($session.GenerationPath -ne (Join-Path $env:WD_RUN 'wake-log-generation.json') -or
        $session.LogGeneration -cne ('d' * 32)) {throw 'private generation missing'}
    if ((Get-WdWakeIndexView $session).Kind -cne 'final') {throw 'waited for an undeclared publisher'}
    Request-WdWakeWaiterStop -Directory $env:WD_RUN -FleetRunId 'run-1'
    if (!(Test-WdWakeWaiterStop $session)) {throw 'fleet stop not shared'}
} finally { $session.Lock.Dispose() }
"""
    proc = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                          cwd=ROOT, env={**os.environ, "WD_LANE": str(lane), "WD_RUN": str(run)},
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_private_generation_is_stable_and_preserves_mind_source(host, tmp_path):
    from tools.bridge_compact_view import event_id
    from tools.wd_mind_absent_generation_prefix_readonly import read_complete_generationless_prefix_rows
    from waggledance.core.bridge_log_reader import read_bridge_log

    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    control = tmp_path / "control"
    log_dir = tmp_path / "log"
    control.mkdir()
    log_dir.mkdir()
    log = log_dir / "events.jsonl"
    raw = b'{"type":"message","message":"fixture"}\n'
    log.write_bytes(raw)
    script = r"""
$ErrorActionPreference = 'Stop'
. ./tools/wd_wake_waiter_lease.ps1
$argsForWrite = @{Directory=$env:WD_TEST_CONTROL; LogDirectory=$env:WD_TEST_LOG; Generation='epoch-1'}
$p = Initialize-WdWakeLogGeneration @argsForWrite
$firstWrite = [IO.File]::GetLastWriteTimeUtc($p)
if ((Initialize-WdWakeLogGeneration @argsForWrite) -cne $p -or
    [IO.File]::GetLastWriteTimeUtc($p) -ne $firstWrite) { throw 'retry changed published file' }
$argsForWrite.Generation = 'epoch-2'
$rejected = $false
try { Initialize-WdWakeLogGeneration @argsForWrite } catch { $rejected = $true }
if (!$rejected) { throw 'conflicting token replaced' }
$argsForWrite.Directory = $env:WD_TEST_LOG
$rejected = $false
try { Initialize-WdWakeLogGeneration @argsForWrite } catch { $rejected = $true }
if (!$rejected) { throw 'published inside Mind log directory' }
"""
    proc = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=ROOT, env={**os.environ, "WD_TEST_CONTROL": str(control), "WD_TEST_LOG": str(log_dir)},
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    wake = read_bridge_log(log, generation_path=control / "wake-log-generation.json")
    assert wake.candidate_cursor.generation == "epoch-1"
    row, = wake.rows
    mind_cursor = read_bridge_log(log).candidate_cursor
    rows = read_complete_generationless_prefix_rows(
        str(log), str(log_dir / "events.generation.json"), mind_cursor, hashlib.sha256(raw).hexdigest(),
    )
    assert rows == {event_id(row): row}
    assert list(log_dir.iterdir()) == [log]


@pytest.mark.skipif(os.name != "nt", reason="Windows waiter lock")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_owned_atomic_lease(host, tmp_path):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    script = r"""
$ErrorActionPreference = 'Stop'
. ./tools/wd_wake_waiter_lease.ps1
$refused = $false
try {
    $wrong = Open-WdWakeWaiterLease -Directory $env:WD_TEST_LEASE -Agent 'Test-Lane' -FleetRunId 'run-1' -SessionGeneration 'session-1'
    if ($null -ne $wrong) { $wrong.Lock.Dispose() }
} catch { $refused = $true }
if (!$refused) {throw 'accepted a lane name the guard refuses'}
$session = Open-WdWakeWaiterLease -Directory $env:WD_TEST_LEASE -Agent 'test-lane' -FleetRunId 'run-1' -SessionGeneration 'session-1'
try {
    $argsForWrite = @{Session=$session; Cursor=@{offset=17}; PrintedIds=@('request-one')}
    Write-WdWakeWaiterLease @argsForWrite -State waiting
    $path = Join-Path $env:WD_TEST_LEASE 'wake-waiter-lease.json'
    $guard = Read-WdWakeWaiterLease -LeasePath $path -Agent 'test-lane'
    $owner = Read-WdWakeWaiterLockOwner -LockPath $session.Lock.Name
    if ($guard.status -ne 'ok' -or (Test-WdWakeLockOwnerIsLease $owner $guard.lease) -ne 'match') {throw 'guard owner'}
    $startArgs = @{Directory=$env:WD_TEST_LEASE; Agent='test-lane'; FleetRunId='run-1'; SessionGeneration='session-2'}
    $second = Open-WdWakeWaiterLease @startArgs
    if ($null -ne $second) { $second.Lock.Dispose(); throw 'two simultaneous owners' }
    $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
    $old = [IO.File]::Open($path, 'Open', 'Read', $share)
    try {
        Write-WdWakeWaiterLease @argsForWrite -State printing
        $reader = [IO.StreamReader]::new($old)
        try { $first = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        if ($first.state -cne 'waiting') {throw 'previous lease changed in place'}
    } finally { $old.Dispose() }
    $current = [IO.File]::ReadAllText($path) | ConvertFrom-Json
    if ($current.state -cne 'printing' -or $current.cursor.offset -ne 17 -or $current.printed_ids[0] -cne 'request-one' -or $current.session_generation -cne 'session-1') {throw 'lost progress'}
    Write-WdWakeWaiterLease @argsForWrite -State quota_wait -QuotaHoldUntilUtc '2026-12-05T05:30:00Z' -LastTurnErrorUtc '2026-12-04T15:00:00Z' -LastTurnErrorReason 'quota'
    $guard = Read-WdWakeWaiterLease -LeasePath $path -Agent 'test-lane'
    if ($guard.status -ne 'ok' -or $guard.lease.state -cne 'quota_wait' -or $guard.lease.last_turn_error_reason -cne 'quota') {throw 'quota state'}
    $prior = [Convert]::ToBase64String([IO.File]::ReadAllBytes($path))
    $refused = $false
    try { Write-WdWakeWaiterLease -Session $session -State printing -Cursor $null -PrintedIds @(('a' * 65536)) } catch { $refused = $true }
    if (!$refused -or $prior -cne [Convert]::ToBase64String([IO.File]::ReadAllBytes($path))) {throw 'oversize write'}
} finally { $session.Lock.Dispose() }
$refused = $false
try { Write-WdWakeWaiterLease @argsForWrite -State ended } catch { $refused = $true }
if (!$refused -or $prior -cne [Convert]::ToBase64String([IO.File]::ReadAllBytes($path))) {throw 'write after release'}
$next = Open-WdWakeWaiterLease @startArgs
try {
    if ($null -eq $next -or $prior -cne [Convert]::ToBase64String([IO.File]::ReadAllBytes($path))) {throw 'lost lease during restart'}
} finally { if ($null -ne $next) { $next.Lock.Dispose() } }
"""
    proc = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=ROOT, env={**os.environ, "WD_TEST_LEASE": str(tmp_path)},
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows waiter lock")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
def test_fleet_stop_applies_to_running_and_restarting_waiters(host, tmp_path):
    executable = shutil.which(host)
    if not executable:
        pytest.skip(f"{host} unavailable")
    lane = tmp_path / "lane"
    control = tmp_path / "control"
    lane.mkdir()
    control.mkdir()
    script = r"""
$ErrorActionPreference = 'Stop'
. ./tools/wd_wake_waiter_lease.ps1
$open = @{Directory=$env:WD_TEST_LANE; StopDirectory=$env:WD_TEST_CONTROL; Agent='test-lane'; FleetRunId='run-1'; SessionGeneration='s1'}
$writer = Open-WdWakeWaiterLease @open
try {
    Write-WdWakeWaiterLease -Session $writer -State waiting -Cursor @{offset=10} -PrintedIds @()
    Request-WdWakeWaiterStop -Directory $open.StopDirectory -FleetRunId 'run-1'
    Request-WdWakeWaiterStop -Directory $open.StopDirectory -FleetRunId 'run-1'
    if (!(Test-WdWakeWaiterStop -Session $writer)) {throw 'running waiter missed stop'}
    try {
        Write-WdWakeWaiterLease -Session $writer -State printing -Cursor @{offset=90} -PrintedIds @('pending')
        throw 'printed after stop'
    } catch [OperationCanceledException] {}
    $current = [IO.File]::ReadAllText((Join-Path $open.Directory 'wake-waiter-lease.json')) | ConvertFrom-Json
    if ($current.cursor.offset -ne 10 -or $current.printed_ids.Count -ne 0) {throw 'consumed undelivered work'}
    Write-WdWakeWaiterLease -Session $writer -State ended -Cursor @{offset=10} -PrintedIds @()
} finally { $writer.Lock.Dispose() }
try { $again = Open-WdWakeWaiterLease @open; throw 'reopened stopped run' } catch [OperationCanceledException] {}
$open.FleetRunId = 'run-2'
$next = Open-WdWakeWaiterLease @open
try { if (Test-WdWakeWaiterStop -Session $next) {throw 'stale stop applied to new run'} }
finally { $next.Lock.Dispose() }
"""
    proc = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=ROOT, env={**os.environ, "WD_TEST_LANE": str(lane), "WD_TEST_CONTROL": str(control)},
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
