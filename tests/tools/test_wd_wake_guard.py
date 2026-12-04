# SPDX-License-Identifier: Apache-2.0
"""Wake guard (tools/wd_wake_guard.ps1): the decision table, the lock probe and the lease reader.

Every case runs on Windows PowerShell 5.1 and on PowerShell 7; a host is skipped only when it is
not installed. The lock is a Windows byte range lock, so the whole module is skipped elsewhere.
All files live under pytest's temporary directory. Nothing here reads the bridge, a lane's
worktree or a real waiter.

The last case holds the lock from an elevated process and probes it with an ordinary user token
(runas /trustlevel:0x20000); it runs only when the test run itself is elevated.
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows byte range locks')

MODULE = Path(__file__).resolve().parents[2] / 'tools' / 'wd_wake_guard.ps1'
HOSTS = {'windows-powershell': 'powershell', 'pwsh': 'pwsh'}
NOW = '2026-12-03T12:00:00Z'
RUN = 'run-1'


@pytest.fixture(params=sorted(HOSTS))
def host(request):
    found = shutil.which(HOSTS[request.param])
    if not found:
        pytest.skip(f'{request.param} is not installed')
    return found


def run_script(host: str, folder: Path, body: str, timeout: int = 120) -> dict:
    """Run one PowerShell script that dot-sources the module and prints one JSON line last."""
    script = folder / 'case.ps1'
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "Set-StrictMode -Version Latest\n"  # the monitor window runs in strict mode
        f". '{MODULE}'\n"
        "$Report = [ordered]@{}\n"
        + body +
        "\n$Report | ConvertTo-Json -Depth 8 -Compress\n",
        encoding='utf-8-sig')
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(('WD_', 'AGENT_BRIDGE_', 'GIT_AUTHOR_', 'GIT_COMMITTER_', 'GROK_'))}
    # A PowerShell 7 module path inherited by Windows PowerShell 5.1 breaks its own modules.
    env.pop('PSModulePath', None)
    done = subprocess.run([host, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(script)],
                          cwd=folder, env=env, capture_output=True, text=True, timeout=timeout)
    assert done.returncode == 0, (done.stdout[-2000:], done.stderr[-4000:])
    return json.loads(done.stdout.strip().splitlines()[-1])


# -----------------------------------------------------------------------------------------------
# The decision table. Times are seconds before NOW (None = not there).
# -----------------------------------------------------------------------------------------------

def lease(run=RUN, state='waiting', started=3000, quota=None, error=None, reason=''):
    return {'run': run, 'state': state, 'started': started, 'quota': quota, 'error': error, 'reason': reason}


def work(count=0, oldest=None, turn=None, done=None, complete=True):
    return {'count': count, 'oldest': oldest, 'turn': turn, 'done': done, 'complete': complete}


CASES = {
    'listening': dict(lock='held', lease=lease(), work=work(), want=('listening', 'ok')),
    'listening_work_unknown': dict(lock='held', lease=lease(), work=None, want=('listening', 'ok'),
                                   text='open work not known'),
    'work_without_age_is_unknown': dict(lock='held', lease=lease(), work=work(1, None), want=('listening', 'ok'),
                                        text='open work not known'),
    'waking': dict(lock='held', lease=lease(), work=work(1, 30), want=('waking', 'info')),
    'waiter_but_no_turn': dict(lock='held', lease=lease(), work=work(2, 400), want=('waiter_alive_no_turn', 'alert'),
                               text='2 waiting, oldest 6 min'),
    'ended_turn_older_than_request': dict(lock='held', lease=lease(), work=work(1, 400, 500, 450),
                                          want=('waiter_alive_no_turn', 'alert')),
    'busy_in_an_older_turn': dict(lock='held', lease=lease(), work=work(1, 100, 400), want=('working', 'info'),
                                  text='working, 1 waiting'),
    'busy_too_long_in_an_older_turn': dict(lock='held', lease=lease(), work=work(1, 950, 1200),
                                           want=('turn_begun_no_answer', 'warn')),
    'turn_just_ended': dict(lock='held', lease=lease(), work=work(1, 300, 250, 100), want=('working', 'info')),
    'turn_ended_no_answer': dict(lock='held', lease=lease(), work=work(1, 1000, 900, 500),
                                 want=('turn_begun_no_answer', 'warn'), text='turn ended 8 min ago, no answer yet'),
    'old_turn_without_end': dict(lock='held', lease=lease(), boot=6000, work=work(1, 5000, 4000),
                                 want=('turn_begun_no_answer', 'warn'), text='no end recorded'),
    # The age of a request has a limit of its own: short turns must not keep the row calm.
    'old_request_many_short_turns': dict(lock='held', lease=lease(), boot=30000, work=work(1, 25000, 60),
                                         want=('request_unanswered', 'warn'),
                                         text='a request has waited 6 h while turns run'),
    'old_request_turn_just_ended': dict(lock='held', lease=lease(), boot=30000, work=work(1, 25000, 200, 100),
                                        want=('request_unanswered', 'warn')),
    'old_request_no_waiter_in_turn': dict(lock='free', lease=lease(), boot=30000, missing=600,
                                          work=work(1, 25000, 60), want=('request_unanswered', 'warn')),
    'request_under_the_age_limit': dict(lock='held', lease=lease(), boot=30000, work=work(1, 2000, 60),
                                        want=('working', 'info')),
    # Work left open over a shutdown: the limits count from the boot start, the text shows the real age.
    'old_request_right_after_boot': dict(lock='held', lease=lease(started=50), boot=60, work=work(1, 5000),
                                         want=('waking', 'info'), text='1 waiting, oldest 83 min'),
    'old_request_taken_right_after_boot': dict(lock='held', lease=lease(started=50), boot=60,
                                               work=work(1, 5000, 20), want=('working', 'info')),
    'old_request_five_minutes_after_boot': dict(lock='held', lease=lease(started=350), boot=400,
                                                work=work(1, 5000), want=('waiter_alive_no_turn', 'alert')),
    'count_is_text': dict(lock='held', lease=lease(), work=work('2', 400), want=('listening', 'ok'),
                          text='open work not known'),
    'working': dict(lock='held', lease=lease(), work=work(1, 400, 350), want=('working', 'info')),
    'long_turn': dict(lock='held', lease=lease(), work=work(1, 2000, 1000), want=('turn_begun_no_answer', 'warn'),
                      text='turn began 16 min ago'),
    'quota_until': dict(lock='held', lease=lease(state='quota_wait', quota=-600), work=work(1, 400),
                        want=('quota_wait', 'info'), text='until 12:10Z'),
    'quota_until_next_week': dict(lock='held', lease=lease(state='quota_wait', quota=-432000), work=work(),
                                  want=('quota_wait', 'info'), text='until 12-08 12:00Z'),
    'quota_time_just_passed': dict(lock='held', lease=lease(state='quota_wait', quota=60), work=work(),
                                   want=('quota_wait', 'info')),
    'lock_with_ended_lease_first_look': dict(lock='held', lease=lease(state='ended'), work=work(),
                                             want=('between_waiters', 'info')),
    'lock_with_ended_lease': dict(lock='held', lease=lease(state='ended'), odd=40, work=work(1, 100),
                                  want=('cannot_tell', 'warn'), text='the lease says ended, 1 waiting'),
    'quota_time_passed': dict(lock='held', lease=lease(state='quota_wait', quota=600), work=work(),
                              want=('quota_wait', 'warn'), text='quota wait was to end at 11:50Z'),
    'quota_no_time': dict(lock='held', lease=lease(state='quota_wait'), work=work(), want=('quota_wait', 'warn')),
    'lock_without_lease': dict(lock='held', lease=None, work=work(), want=('cannot_tell', 'warn')),
    'lock_before_first_lease': dict(lock='held', lease=None, boot=100, work=work(), want=('starting', 'info')),
    'lock_with_old_run_lease': dict(lock='held', lease=lease(run='run-0'), work=work(), want=('cannot_tell', 'warn')),
    'lock_unknown': dict(lock='unknown', lease=lease(), work=work(1, 900), want=('cannot_tell', 'warn'),
                         text='1 waiting'),
    'lease_unreadable': dict(lock='free', lease='unreadable', work=work(), want=('cannot_tell', 'warn'),
                             text='lease file is not valid JSON'),
    'lease_but_no_lock_file': dict(lock='absent', lease=lease(), work=work(), want=('cannot_tell', 'warn')),
    'starting': dict(lock='absent', lease=None, boot=100, work=work(), want=('starting', 'info')),
    'never_came_up': dict(lock='free', lease=None, boot=400, work=work(), want=('never_came_up', 'alert'),
                          text='never came up since the fleet start 6 min ago'),
    # No waiter files at all is a first start or a wrong folder: never an alert.
    'no_waiter_files_after_the_grace': dict(lock='absent', lease=None, boot=400, work=work(1, 300),
                                            want=('cannot_tell', 'warn'),
                                            text='no waiter files in the lane folder, 1 waiting'),
    # The byte probe cannot see who has the lock: the owner record must name the process of the lease.
    'lock_owner_is_not_the_lease': dict(lock='held', lease=lease(), owner='mismatch', odd=40, work=work(),
                                        want=('cannot_tell', 'warn'),
                                        text='its owner is another process than the lease names'),
    'lock_owner_is_not_the_lease_first_look': dict(lock='held', lease=lease(), owner='mismatch', work=work(),
                                                   want=('between_waiters', 'info')),
    'lock_without_owner_record': dict(lock='held', lease=lease(), owner='unknown', odd=40, work=work(2, 100),
                                      want=('cannot_tell', 'warn'), text='the lock file names no owner, 2 waiting'),
    'old_run_lease_is_no_lease': dict(lock='free', lease=lease(run='run-0'), boot=400, work=work(1, 60),
                                      want=('never_came_up', 'alert'), text='1 waiting'),
    'between_waiters': dict(lock='free', lease=lease(), missing=30, work=work(), want=('between_waiters', 'info')),
    'between_waiters_first_look': dict(lock='free', lease=lease(), missing=None, work=work(),
                                       want=('between_waiters', 'info')),
    'no_waiter': dict(lock='free', lease=lease(), missing=300, work=work(2, 250), want=('no_waiter', 'alert'),
                      text='NO WAITER for 5 min, 2 waiting, oldest 4 min'),
    'no_waiter_without_work': dict(lock='free', lease=lease(), missing=300, work=work(),
                                   want=('no_waiter', 'alert')),
    # "No turn observed" and "turn records not available" are different: only the first can alert.
    'no_waiter_turn_records_incomplete': dict(lock='free', lease=lease(), missing=300,
                                              work=work(2, 250, complete=False), want=('no_waiter', 'warn'),
                                              text='2 waiting, oldest 4 min, turn records not complete'),
    'no_waiter_bare_open_count': dict(lock='free', lease=lease(), missing=300, work='bare',
                                      want=('no_waiter', 'warn'), text='turn records not complete'),
    'waiter_no_turn_seen_incomplete': dict(lock='held', lease=lease(), work=work(2, 400, complete=False),
                                           want=('waiter_alive_no_turn', 'warn'), text='waiter runs, no turn seen, 2 waiting'),
    'incomplete_records_still_show_a_turn': dict(lock='free', lease=lease(), missing=600,
                                                 work=work(1, 200, 150, complete=False), want=('working', 'info')),
    'no_waiter_work_unknown': dict(lock='free', lease=lease(), missing=300, work=None, want=('no_waiter', 'warn'),
                                   text='open work not known'),
    'no_waiter_after_print': dict(lock='free', lease=lease(state='printing'), missing=300, work=work(1, 280),
                                  want=('no_waiter', 'alert'), text='NO WAITER for 5 min after a wake print, 1 waiting'),
    # A waiter ends when it wakes its lane: a lane in a turn has no waiter, and that is not a fault.
    'in_a_turn_without_waiter': dict(lock='free', lease=lease(), missing=600, work=work(1, 200, 150),
                                     want=('working', 'info')),
    'own_work_without_waiter': dict(lock='free', lease=lease(), missing=600, work=work(0, None, 500),
                                    want=('working', 'info')),
    'long_turn_without_waiter': dict(lock='free', lease=lease(), missing=2000, work=work(1, 2000, 1000),
                                     want=('turn_begun_no_answer', 'warn'), text='turn began 16 min ago'),
    'turn_just_ended_no_waiter_yet': dict(lock='free', lease=lease(), missing=2000, work=work(0, None, 2000, 60),
                                          want=('between_waiters', 'info')),
    'turn_ended_no_new_waiter': dict(lock='free', lease=lease(), missing=2000, work=work(0, None, 2000, 300),
                                     want=('no_waiter', 'alert'), text='NO WAITER for 5 min'),
    'old_turn_without_end_hides_nothing': dict(lock='free', lease=lease(), boot=6000, missing=5000,
                                               work=work(0, None, 5000),
                                               want=('no_waiter', 'alert'), text='NO WAITER for 83 min'),
    # The reboot case: a turn that the shutdown cut has no recorded end and must not pass for a running turn.
    'turn_from_before_the_boot': dict(lock='free', lease=lease(started=500), boot=600, missing=300,
                                      work=work(1, 900, 800), want=('no_waiter', 'alert')),
    'turn_end_from_before_the_boot': dict(lock='held', lease=lease(started=500), boot=600,
                                          work=work(1, 900, 800, 700), want=('waiter_alive_no_turn', 'alert')),
    'turn_in_this_boot': dict(lock='free', lease=lease(started=500), boot=600, missing=300,
                              work=work(1, 900, 400), want=('working', 'info')),
    'error_then_a_new_turn': dict(lock='free', lease=lease(error=500), missing=600, work=work(0, None, 100),
                                  want=('working', 'info')),
    'turn_failed': dict(lock='free', lease=lease(error=100, reason='quota "429"\nä<x>' + 'y' * 80), missing=300,
                        work=work(), want=('turn_failed', 'alert'), text='turn failed at 11:58Z (quota "429" ?<x>'),
    'old_error_does_not_count': dict(lock='free', lease=lease(started=100, error=500, reason='old'), missing=300,
                                     work=work(), want=('no_waiter', 'alert')),
    'closed_on_purpose': dict(lock='free', lease=lease(), missing=3000, work=work(3, 2000), closed=True,
                              want=('closed_on_purpose', 'info'), text='3 waiting'),
    'no_fleet_run': dict(lock='held', lease=lease(), work=work(), run='', want=('cannot_tell', 'warn')),
    'no_boot_time': dict(lock='held', lease=lease(), work=work(), boot=None, want=('cannot_tell', 'warn')),
}

TABLE = r"""
$now = [DateTime]::Parse('%(now)s', [Globalization.CultureInfo]::InvariantCulture).ToUniversalTime()
function Ago($seconds) { if ($null -eq $seconds) { $null } else { $now.AddSeconds(-[double]$seconds) } }
$cases = [IO.File]::ReadAllText('%(cases)s', [Text.Encoding]::UTF8) | ConvertFrom-Json
foreach ($p in $cases.PSObject.Properties) {
    $c = $p.Value
    $leaseResult = [pscustomobject]@{ status = 'absent'; reason = 'no lease file'; lease = $null }
    if ($c.lease -is [string]) { $leaseResult = [pscustomobject]@{ status = 'unreadable'; reason = 'lease file is not valid JSON'; lease = $null } }
    elseif ($null -ne $c.lease) {
        $leaseResult = [pscustomobject]@{ status = 'ok'; reason = ''; lease = [pscustomobject]@{
            agent = 'lane-a'; pid = 4242; process_start_utc = (Ago 3100); fleet_run_id = $c.lease.run
            waiter_started_utc = (Ago $c.lease.started); state = $c.lease.state
            quota_hold_until_utc = (Ago $c.lease.quota); last_turn_error_utc = (Ago $c.lease.error)
            last_turn_error_reason = $c.lease.reason } }
    }
    $work = $null
    if ($c.work -is [string]) { $work = @{ open_count = 0 } }
    elseif ($null -ne $c.work) { $work = [pscustomobject]@{ open_count = $c.work.count; oldest_open_utc = (Ago $c.work.oldest); turn_begun_utc = (Ago $c.work.turn); turn_completed_utc = (Ago $c.work.done); turn_records_complete = [bool]$c.work.complete } }
    # Two cases pass the time as local time: the guard must not shift the ages by the time zone.
    $nowGiven = $now
    if ($p.Name -ceq 'never_came_up' -or $p.Name -ceq 'no_waiter') { $nowGiven = $now.ToLocalTime() }
    $row = Get-WdWakeGuardState -Agent 'lane-a' -NowUtc $nowGiven -LockOwner $c.owner -HeldWithStaleLeaseSinceUtc (Ago $c.odd) -FleetRunId $c.run -BootStartedUtc (Ago $c.boot) -Lock $c.lock `
        -LeaseResult $leaseResult -Work $work -WaiterMissingSinceUtc (Ago $c.missing) -ClosedOnPurpose:([bool]$c.closed)
    $Report[$p.Name] = $row
}
"""


def test_decision_table(host, tmp_path):
    cases = {}
    for name, case in CASES.items():
        cases[name] = {'lock': case['lock'], 'lease': case['lease'], 'work': case['work'],
                       'boot': case.get('boot', 3600), 'missing': case.get('missing'),
                       'closed': case.get('closed', False), 'run': case.get('run', RUN), 'odd': case.get('odd'),
                       'owner': case.get('owner', 'match')}
    path = tmp_path / 'cases.json'
    path.write_text(json.dumps(cases), encoding='utf-8')
    report = run_script(host, tmp_path, TABLE % {'now': NOW, 'cases': path})
    assert set(report) == set(CASES)
    for name, case in CASES.items():
        row = report[name]
        assert (row['state'], row['grade']) == case['want'], (name, row)
        assert row['agent'] == 'lane-a'
        assert row['text'].isascii() and row['text'].isprintable() and len(row['text']) <= 110, (name, row)
        if 'text' in case:
            assert case['text'] in row['text'], (name, row)
    # Outside text is cut and cleaned at render time only.
    assert report['turn_failed']['text'].count('y') < 40


# -----------------------------------------------------------------------------------------------
# The lock: a real holder in a second process.
# -----------------------------------------------------------------------------------------------

HOLDER = r"""
$ErrorActionPreference = 'Stop'
. '%(module)s'
$lock = New-WdWakeWaiterLock -LockPath '%(lock)s' -WaitMilliseconds 2000
if ($null -eq $lock) { [IO.File]::WriteAllText('%(folder)s\holder-refused.txt', 'x'); exit 3 }
$lease = [ordered]@{ schema = 'wd.wake-waiter-lease.v1'; agent = 'lane-a'; pid = $PID
    process_start_utc = (Get-Process -Id $PID).StartTime.ToUniversalTime().ToString('o'); fleet_run_id = 'run-1'
    waiter_started_utc = '2026-12-03T11:10:00Z'; state = 'waiting'; quota_hold_until_utc = $null; last_turn_error = $null }
[IO.File]::WriteAllText((Join-Path (Split-Path -Parent '%(lock)s') 'wake-waiter-lease.json'), ($lease | ConvertTo-Json), (New-Object Text.UTF8Encoding($false)))
[IO.File]::WriteAllText('%(folder)s\holder-ready.txt', [string]$PID)
$deadline = [DateTime]::UtcNow.AddSeconds(90)
$released = $false
while (-not (Test-Path -LiteralPath '%(folder)s\holder-end.txt') -and [DateTime]::UtcNow -lt $deadline) {
    if (-not $released -and (Test-Path -LiteralPath '%(folder)s\holder-release.txt')) {
        # Gives the lock away and stays alive, without touching its lease: the hand-over that goes wrong.
        $lock.Dispose(); $released = $true
        [IO.File]::WriteAllText('%(folder)s\holder-released.txt', 'x')
    }
    Start-Sleep -Milliseconds 50
}
if (-not $released) { $lock.Dispose() }
"""

LOCKS = r"""
$folder = '%(folder)s'
$lockPath = Join-Path $folder 'wake-waiter.lock'
function Wait-ForFile($path) { $end = [DateTime]::UtcNow.AddSeconds(60); while (-not (Test-Path -LiteralPath $path)) { if ([DateTime]::UtcNow -gt $end) { throw "no $path" }; Start-Sleep -Milliseconds 50 } }
function Start-Holder {
    Remove-Item -LiteralPath (Join-Path $folder 'holder-ready.txt'), (Join-Path $folder 'holder-end.txt'), (Join-Path $folder 'holder-release.txt'), (Join-Path $folder 'holder-released.txt') -ErrorAction SilentlyContinue
    $p = Start-Process -FilePath '%(host)s' -ArgumentList @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', (Join-Path $folder 'holder.ps1')) -WindowStyle Hidden -PassThru
    $null = $p.Handle
    Wait-ForFile (Join-Path $folder 'holder-ready.txt')
    $p
}
function Get-OwnerLink {
    # Does the lock's owner record name the process of the lease that lies beside it?
    $read = Read-WdWakeWaiterLease -LeasePath (Join-Path $folder 'wake-waiter-lease.json') -Agent 'lane-a'
    if ($read.status -cne 'ok') { return 'lease ' + $read.status }
    Test-WdWakeLockOwnerIsLease -Owner (Read-WdWakeWaiterLockOwner -LockPath $lockPath) -Lease $read.lease
}
function Get-Pass($tracker, $seconds) {
    $now = [DateTime]::Parse('%(now)s', [Globalization.CultureInfo]::InvariantCulture).ToUniversalTime()
    $row = (Get-WdWakeGuardSnapshot -Tracker $tracker -Lanes @([pscustomobject]@{ agent = 'lane-a'; folder = $folder }) `
        -NowUtc $now.AddSeconds($seconds) -FleetRunId 'run-1' -BootStartedUtc $now.AddSeconds(-3600))[0]
    $row.state + '/' + $row.grade
}
$Report.no_file = Test-WdWakeWaiterLock -LockPath $lockPath
$Report.no_folder = Test-WdWakeWaiterLock -LockPath (Join-Path $folder 'no-such-folder\wake-waiter.lock')
$Report.owner_no_file = (Read-WdWakeWaiterLockOwner -LockPath $lockPath).status
[IO.File]::WriteAllBytes($lockPath, (New-Object byte[] 0))
$Report.empty_file = Test-WdWakeWaiterLock -LockPath $lockPath
[IO.File]::WriteAllBytes($lockPath, [byte[]]@(87))
$Report.owner_of_a_one_byte_file = (Read-WdWakeWaiterLockOwner -LockPath $lockPath).status
[IO.File]::WriteAllBytes($lockPath, [Text.Encoding]::ASCII.GetBytes('W' + ('x' * 30)))
$Report.owner_of_a_garbled_record = (Read-WdWakeWaiterLockOwner -LockPath $lockPath).status
[IO.File]::WriteAllBytes($lockPath, (New-Object byte[] 0))

# A probe-style handle that is open while the waiter starts must not make the waiter fail.
$probe = New-Object IO.FileStream($lockPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite, 1)
$own = New-WdWakeWaiterLock -LockPath $lockPath -WaitMilliseconds 500
$probe.Dispose()
$Report.waiter_starts_beside_a_probe = $null -ne $own
$Report.length_after_first_lock = (Get-Item -LiteralPath $lockPath).Length
$Report.held_by_this_process = Test-WdWakeWaiterLock -LockPath $lockPath
$ownRecord = Read-WdWakeWaiterLockOwner -LockPath $lockPath
$self = Get-Process -Id $PID
$Report.own_record = $ownRecord.status -ceq 'ok' -and $ownRecord.pid -eq $PID -and [Math]::Abs(($ownRecord.process_start_utc - $self.StartTime.ToUniversalTime()).TotalSeconds) -lt 1
$sameStart = [pscustomobject]@{ pid = $PID; process_start_utc = $self.StartTime.ToUniversalTime() }
$otherStart = [pscustomobject]@{ pid = $PID; process_start_utc = $self.StartTime.ToUniversalTime().AddHours(-1) }
$otherPid = [pscustomobject]@{ pid = $PID + 4; process_start_utc = $self.StartTime.ToUniversalTime() }
$Report.owner_links = @($sameStart, $otherStart, $otherPid | ForEach-Object { Test-WdWakeLockOwnerIsLease -Owner $ownRecord -Lease $_ })
$own.Dispose()
$Report.free_after_dispose = Test-WdWakeWaiterLock -LockPath $lockPath

$holder = Start-Holder
$Report.held_by_other_process = Test-WdWakeWaiterLock -LockPath $lockPath
$Report.owner_record_is_the_holder = (Read-WdWakeWaiterLockOwner -LockPath $lockPath).pid -eq $holder.Id
$Report.owner_link_while_held = Get-OwnerLink
$Report.row_while_held = Get-Pass (New-WdWakeGuardTracker) 0
$second = New-WdWakeWaiterLock -LockPath $lockPath -WaitMilliseconds 300
$Report.second_waiter_refused = $null -eq $second
if ($null -ne $second) { $second.Dispose() }
$Report.length_while_held = (Get-Item -LiteralPath $lockPath).Length
[IO.File]::WriteAllText((Join-Path $folder 'holder-end.txt'), 'x')
$Report.holder_ended_cleanly = $holder.WaitForExit(60000) -and $holder.ExitCode -eq 0
$Report.free_after_clean_end = Test-WdWakeWaiterLock -LockPath $lockPath

# A holder that is ended from outside: the system frees the lock, nothing else has to run.
$holder = Start-Holder
$Report.held_before_outside_end = Test-WdWakeWaiterLock -LockPath $lockPath
$holder.Kill()
[void]$holder.WaitForExit(60000)
$Report.free_after_outside_end = Test-WdWakeWaiterLock -LockPath $lockPath
$Report.length_at_end = (Get-Item -LiteralPath $lockPath).Length

# The hand-over that goes wrong: the old waiter gives the lock away and stays alive with its lease
# untouched, and a new waiter takes the lock and writes no lease. Both processes are alive. The lock
# is taken, the lease beside it is a live process's, and still it is not the lock owner's lease.
$holder = Start-Holder
[IO.File]::WriteAllText((Join-Path $folder 'holder-release.txt'), 'x')
Wait-ForFile (Join-Path $folder 'holder-released.txt')
$newWaiter = New-WdWakeWaiterLock -LockPath $lockPath -WaitMilliseconds 2000
$Report.new_waiter_took_the_lock = $null -ne $newWaiter
$Report.old_waiter_still_alive = -not $holder.HasExited
$Report.owner_link_at_handover = Get-OwnerLink
$tracker = New-WdWakeGuardTracker
$Report.rows_at_handover = @((Get-Pass $tracker 0), (Get-Pass $tracker 40))
$newWaiter.Dispose()
[IO.File]::WriteAllText((Join-Path $folder 'holder-end.txt'), 'x')
[void]$holder.WaitForExit(60000)

# The guard may not read the lock: that is "cannot tell", not "no waiter". Only reading the
# data is denied, so the entry can be taken away again and the temporary folder can be deleted.
$denied = Join-Path $folder 'denied.lock'
[IO.File]::WriteAllBytes($denied, [byte[]]@(87))
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$null = & icacls.exe $denied /deny ('*' + $me + ':(RD)')
try { $Report.access_denied = Test-WdWakeWaiterLock -LockPath $denied }
finally { $null = & icacls.exe $denied /remove:d ('*' + $me) }
$Report.readable_again = Test-WdWakeWaiterLock -LockPath $denied
"""


def test_lock_probe_with_a_real_holder(host, tmp_path):
    values = {'module': MODULE, 'folder': tmp_path, 'lock': tmp_path / 'wake-waiter.lock', 'host': host, 'now': NOW}
    (tmp_path / 'holder.ps1').write_text(HOLDER % values, encoding='utf-8-sig')
    report = run_script(host, tmp_path, LOCKS % values, timeout=300)
    assert report == {
        'no_file': 'absent',
        'no_folder': 'unknown',
        'owner_no_file': 'unreadable',
        'owner_of_a_one_byte_file': 'none',
        'owner_of_a_garbled_record': 'unreadable',
        'empty_file': 'unknown',
        'waiter_starts_beside_a_probe': True,
        'length_after_first_lock': 31,
        'own_record': True,
        'owner_links': ['match', 'mismatch', 'mismatch'],  # same process, a reused pid, another pid
        'held_by_this_process': 'held',
        'free_after_dispose': 'free',
        'held_by_other_process': 'held',
        'owner_record_is_the_holder': True,
        'owner_link_while_held': 'match',
        'row_while_held': 'listening/ok',
        'second_waiter_refused': True,
        'length_while_held': 31,
        'holder_ended_cleanly': True,
        'free_after_clean_end': 'free',
        'held_before_outside_end': 'held',
        'free_after_outside_end': 'free',
        'length_at_end': 31,
        'new_waiter_took_the_lock': True,
        'old_waiter_still_alive': True,
        'owner_link_at_handover': 'mismatch',
        'rows_at_handover': ['between_waiters/info', 'cannot_tell/warn'],
        'access_denied': 'unknown',
        'readable_again': 'free',
    }
    assert not (tmp_path / 'holder-refused.txt').exists()


# -----------------------------------------------------------------------------------------------
# The lease reader.
# -----------------------------------------------------------------------------------------------

GOOD_LEASE = {
    'schema': 'wd.wake-waiter-lease.v1', 'agent': 'lane-a', 'pid': 4242,
    'process_start_utc': '2026-12-03T11:00:00.1234567Z', 'fleet_run_id': RUN,
    'waiter_started_utc': '2026-12-03T11:10:00Z', 'state': 'waiting', 'quota_hold_until_utc': None,
    'last_turn_error': None, 'cursor': {'offset': 12, 'opaque': [1, 2]}, 'printed': ['a', 'b'],
}


def changed(**fields):
    return dict(GOOD_LEASE, **fields)


LEASES = {
    'good': (json.dumps(GOOD_LEASE).encode(), 'ok'),
    'good_with_mark': (b'\xef\xbb\xbf' + json.dumps(GOOD_LEASE).encode(), 'ok'),
    'quota_and_error': (json.dumps(changed(
        state='quota_wait', quota_hold_until_utc='2026-12-03T15:16:24Z',
        last_turn_error={'utc': '2026-12-03T11:20:00Z', 'reason': 'kiintiö "429" <x>'})).encode('utf-8'), 'ok'),
    'too_large': (json.dumps(changed(printed=['x' * 70000])).encode(), 'unreadable'),
    'not_json': (b'{"schema": "wd.wake-waiter-lease.v1", ', 'unreadable'),
    'not_utf8': (b'{"schema": "\xff\xfe"}', 'unreadable'),
    'a_list': (json.dumps([GOOD_LEASE]).encode(), 'unreadable'),
    'empty': (b'', 'unreadable'),
    'other_schema': (json.dumps(changed(schema='wd.wake-waiter-lease.v2')).encode(), 'unreadable'),
    'other_lane': (json.dumps(changed(agent='lane-b')).encode(), 'unreadable'),
    'bad_agent': (json.dumps(changed(agent='Lane A')).encode(), 'unreadable'),
    'pid_zero': (json.dumps(changed(pid=0)).encode(), 'unreadable'),
    'pid_text': (json.dumps(changed(pid='4242')).encode(), 'unreadable'),
    'bad_process_start': (json.dumps(changed(process_start_utc='yesterday')).encode(), 'unreadable'),
    'no_waiter_start': (json.dumps({k: v for k, v in GOOD_LEASE.items() if k != 'waiter_started_utc'}).encode(),
                        'unreadable'),
    'no_fleet_run': (json.dumps(changed(fleet_run_id='')).encode(), 'unreadable'),
    'unknown_state': (json.dumps(changed(state='sleeping')).encode(), 'unreadable'),
    'bad_quota_time': (json.dumps(changed(quota_hold_until_utc='soon')).encode(), 'unreadable'),
    'error_not_object': (json.dumps(changed(last_turn_error='boom')).encode(), 'unreadable'),
    'error_without_time': (json.dumps(changed(last_turn_error={'reason': 'boom'})).encode(), 'unreadable'),
}

READ_LEASES = r"""
foreach ($file in Get-ChildItem -LiteralPath '%(folder)s' -Filter '*.lease.json') {
    $name = $file.Name.Substring(0, $file.Name.Length - '.lease.json'.Length)
    $result = Read-WdWakeWaiterLease -LeasePath $file.FullName -Agent 'lane-a'
    $entry = [ordered]@{ status = $result.status; reason = $result.reason }
    if ($null -ne $result.lease) {
        $entry.state = $result.lease.state
        $entry.pid = $result.lease.pid
        $entry.process_start = $result.lease.process_start_utc.ToString('o')
        $entry.waiter_started = $result.lease.waiter_started_utc.ToString('o')
        $entry.kind = [string]$result.lease.waiter_started_utc.Kind
        $entry.quota = if ($null -eq $result.lease.quota_hold_until_utc) { $null } else { $result.lease.quota_hold_until_utc.ToString('o') }
        $entry.error = if ($null -eq $result.lease.last_turn_error_utc) { $null } else { $result.lease.last_turn_error_utc.ToString('o') }
        $entry.reason_codes = @([int[]][char[]]$result.lease.last_turn_error_reason)
    }
    $Report[$name] = $entry
}
$missing = Read-WdWakeWaiterLease -LeasePath '%(folder)s\nothing-here.json' -Agent 'lane-a'
$Report['missing'] = [ordered]@{ status = $missing.status; reason = $missing.reason }
"""


def test_lease_reader(host, tmp_path):
    for name, (content, _) in LEASES.items():
        (tmp_path / f'{name}.lease.json').write_bytes(content)
    report = run_script(host, tmp_path, READ_LEASES % {'folder': tmp_path})
    assert report.pop('missing') == {'status': 'absent', 'reason': 'no lease file'}
    assert set(report) == set(LEASES)
    for name, (_, status) in LEASES.items():
        assert report[name]['status'] == status, (name, report[name])
        assert (report[name]['reason'] == '') == (status == 'ok'), (name, report[name])
    good = report['good']
    assert (good['state'], good['pid'], good['kind']) == ('waiting', 4242, 'Utc')
    assert good['process_start'] == '2026-12-03T11:00:00.1234567Z'
    assert good['waiter_started'] == '2026-12-03T11:10:00.0000000Z'
    assert (good['quota'], good['error']) == (None, None)
    assert report['good_with_mark'] == good
    both = report['quota_and_error']
    assert (both['state'], both['quota'], both['error']) == (
        'quota_wait', '2026-12-03T15:16:24.0000000Z', '2026-12-03T11:20:00.0000000Z')
    # The stored reason is the raw text; only the row text is cleaned.
    assert ''.join(map(chr, both['reason_codes'])) == 'kiintiö "429" <x>'


# -----------------------------------------------------------------------------------------------
# One pass over several lanes, the change marks and the one row.
# -----------------------------------------------------------------------------------------------

SNAPSHOT = r"""
$now = [DateTime]::Parse('%(now)s', [Globalization.CultureInfo]::InvariantCulture).ToUniversalTime()
$root = '%(folder)s'
$lanes = @('lane-a', 'lane-b', 'lane-c', 'lane-x', 'Bad Name') | ForEach-Object { [pscustomobject]@{ agent = $_; folder = (Join-Path $root $_) } }
function Write-OwnLease($agent, $state, $quota) {
    # The lease of a lock this process has: its own pid and start time, as a real waiter writes it.
    $lease = [ordered]@{ schema = 'wd.wake-waiter-lease.v1'; agent = $agent; pid = $PID
        process_start_utc = (Get-Process -Id $PID).StartTime.ToUniversalTime().ToString('o'); fleet_run_id = '%(run)s'
        waiter_started_utc = '2026-12-03T11:10:00Z'; state = $state; quota_hold_until_utc = $quota; last_turn_error = $null }
    [IO.File]::WriteAllText((Join-Path $root "$agent\wake-waiter-lease.json"), ($lease | ConvertTo-Json), (New-Object Text.UTF8Encoding($false)))
}
$held = New-WdWakeWaiterLock -LockPath (Join-Path $root 'lane-a\wake-waiter.lock')
Write-OwnLease 'lane-a' 'waiting' $null
$tracker = New-WdWakeGuardTracker
$work = @{ 'lane-a' = [pscustomobject]@{ open_count = 0; oldest_open_utc = $null; turn_begun_utc = $null; turn_records_complete = $true }
           'lane-c' = [pscustomobject]@{ open_count = 2; oldest_open_utc = $now.AddSeconds(-250); turn_begun_utc = $null; turn_records_complete = $true } }
$common = @{ Tracker = $tracker; Lanes = $lanes; FleetRunId = '%(run)s'; BootStartedUtc = $now.AddSeconds(-3600); WorkByAgent = $work }
$first = Get-WdWakeGuardSnapshot @common -NowUtc $now
$second = Get-WdWakeGuardSnapshot @common -NowUtc $now.AddSeconds(60)
$third = Get-WdWakeGuardSnapshot @common -NowUtc $now.AddSeconds(300)
$held.Dispose()
$fourth = Get-WdWakeGuardSnapshot @common -NowUtc $now.AddSeconds(310)
$Report.first = $first; $Report.second = $second; $Report.third = $third; $Report.fourth = $fourth
$Report.line = Get-WdWakeGuardLine -Rows $third -Width 300
$Report.narrow = Get-WdWakeGuardLine -Rows $third -Width 60
$Report.nothing = Get-WdWakeGuardLine -Rows @()
# Same state, new grade: a quota wait that outlives its end time goes from info to warn and must be marked.
$quotaLock = New-WdWakeWaiterLock -LockPath (Join-Path $root 'lane-q\wake-waiter.lock')
Write-OwnLease 'lane-q' 'quota_wait' '2026-12-03T12:00:05Z'
# A lock that is taken while the lease beside it names another process than the owner record: never "listening".
$staleLock = New-WdWakeWaiterLock -LockPath (Join-Path $root 'lane-s\wake-waiter.lock')
$staleArgs = @{ Tracker = (New-WdWakeGuardTracker); Lanes = @([pscustomobject]@{ agent = 'lane-s'; folder = (Join-Path $root 'lane-s') })
                FleetRunId = '%(run)s'; BootStartedUtc = $now.AddSeconds(-3600) }
$Report.stale = @(0, 40 | ForEach-Object { (Get-WdWakeGuardSnapshot @staleArgs -NowUtc $now.AddSeconds($_))[0] })
$staleLock.Dispose()
$quotaArgs = @{ Tracker = (New-WdWakeGuardTracker); Lanes = @([pscustomobject]@{ agent = 'lane-q'; folder = (Join-Path $root 'lane-q') })
                FleetRunId = '%(run)s'; BootStartedUtc = $now.AddSeconds(-3600) }
$Report.quota = @(0, 180, 240 | ForEach-Object { (Get-WdWakeGuardSnapshot @quotaArgs -NowUtc $now.AddSeconds($_))[0] })
$quotaLock.Dispose()
$Report.no_identity = @(Get-WdWakeGuardSnapshot -Tracker (New-WdWakeGuardTracker) -Lanes $lanes -NowUtc $now | ForEach-Object { $_.state })
"""


def test_snapshot_marks_changes_and_builds_one_row(host, tmp_path):
    for lane in ('lane-a', 'lane-b', 'lane-c', 'lane-q', 'lane-s'):
        (tmp_path / lane).mkdir()
    # lane-s: a same-run lease of pid 4242, while the owner record will name the test's own process.
    (tmp_path / 'lane-s' / 'wake-waiter-lease.json').write_text(json.dumps(changed(agent='lane-s')), encoding='utf-8')
    # lane-b has a lock file from an earlier run and nothing of this run; lane-x has no folder at all;
    # lane-c ran a waiter in this fleet run and lost it.
    (tmp_path / 'lane-b' / 'wake-waiter.lock').write_bytes(b'W')
    (tmp_path / 'lane-c' / 'wake-waiter.lock').write_bytes(b'W')
    (tmp_path / 'lane-c' / 'wake-waiter-lease.json').write_text(
        json.dumps(changed(agent='lane-c', state='ended')), encoding='utf-8')
    report = run_script(host, tmp_path, SNAPSHOT % {'now': NOW, 'folder': tmp_path, 'run': RUN})

    def states(rows):
        return [(row['agent'], row['state'], row['changed']) for row in rows]

    # A roster entry with a name the guard cannot use keeps a row of its own; so does a lane with no folder.
    def rest(first_pass):
        return [('lane-x', 'cannot_tell', first_pass), ('Bad Name', 'cannot_tell', first_pass)]

    assert states(report['first']) == [('lane-a', 'listening', True), ('lane-b', 'never_came_up', True),
                                       ('lane-c', 'between_waiters', True)] + rest(True)
    assert states(report['second']) == [('lane-a', 'listening', False), ('lane-b', 'never_came_up', False),
                                        ('lane-c', 'between_waiters', False)] + rest(False)
    assert states(report['third']) == [('lane-a', 'listening', False), ('lane-b', 'never_came_up', False),
                                       ('lane-c', 'no_waiter', True)] + rest(False)
    assert states(report['fourth'])[0] == ('lane-a', 'between_waiters', True)
    assert [(row['state'], row['grade'], row['changed']) for row in report['quota']] == [
        ('quota_wait', 'info', True), ('quota_wait', 'warn', True), ('quota_wait', 'warn', False)]
    line = report['line']
    assert line.startswith('WAKE 1/5 listening, 4 need attention | ')
    assert 'lane-x: cannot tell if a waiter runs' in line
    assert 'lane-b: never came up since the fleet start 65 min ago' in line
    assert 'lane-c: NO WAITER for 5 min, 2 waiting, oldest 9 min' in line
    assert 'lane-a' not in line and line.isascii() and line.isprintable() and len(line) <= 300
    assert 'Bad Name: cannot tell, lane name or folder not valid' in line
    assert len(report['narrow']) == 60 and report['narrow'].endswith('...')
    assert report['narrow'].startswith('WAKE 1/5 listening, 4 need attention | ')
    assert report['nothing'] == 'WAKE cannot tell, no lanes given'
    assert report['no_identity'] == ['cannot_tell'] * 5
    assert [(row['state'], row['grade']) for row in report['stale']] == [
        ('between_waiters', 'info'), ('cannot_tell', 'warn')]
    assert 'its owner is another process than the lease names' in report['stale'][1]['text']


# -----------------------------------------------------------------------------------------------
# An elevated waiter seen by a guard with an ordinary token.
# -----------------------------------------------------------------------------------------------

ORDINARY_GUARD = r"""
$ErrorActionPreference = 'Stop'
. '%(module)s'
$report = [ordered]@{}
try {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $report.administrator = (New-Object Security.Principal.WindowsPrincipal($identity)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    $report.lock = Test-WdWakeWaiterLock -LockPath '%(folder)s\lane-a\wake-waiter.lock'
    $lease = Read-WdWakeWaiterLease -LeasePath '%(folder)s\lane-a\wake-waiter-lease.json' -Agent 'lane-a'
    $report.lease = $lease.status
    $report.owner = Test-WdWakeLockOwnerIsLease -Owner (Read-WdWakeWaiterLockOwner -LockPath '%(folder)s\lane-a\wake-waiter.lock') -Lease $lease.lease
    $now = [DateTime]::Parse('%(now)s', [Globalization.CultureInfo]::InvariantCulture).ToUniversalTime()
    $lanes = @([pscustomobject]@{ agent = 'lane-a'; folder = '%(folder)s\lane-a' })
    $rows = Get-WdWakeGuardSnapshot -Tracker (New-WdWakeGuardTracker) -Lanes $lanes -NowUtc $now -FleetRunId '%(run)s' -BootStartedUtc $now.AddSeconds(-3600)
    $report.state = $rows[0].state
} catch { $report.error = [string]$_ }
[IO.File]::WriteAllText($args[0], ($report | ConvertTo-Json -Compress))
"""


def run_with_ordinary_token(host: str, folder: Path, name: str) -> dict:
    """Run the guard script with an ordinary user token; it reports through a file."""
    out = folder / f'{name}.json'
    script = folder / f'{name}.cmd'
    script.write_bytes((f'@echo off\r\n"{host}" -NoProfile -NonInteractive -ExecutionPolicy Bypass '
                        f'-File "{folder / "ordinary.ps1"}" "{out}"\r\n').encode('ascii'))
    started = subprocess.run(['runas', '/trustlevel:0x20000', str(script)], capture_output=True, text=True,
                             timeout=60, check=False)
    assert started.returncode == 0, started.stdout + started.stderr
    deadline = time.monotonic() + 90
    while not (out.is_file() and out.read_text(encoding='utf-8-sig').strip()):
        assert time.monotonic() < deadline, 'the ordinary-token run wrote no report'
        time.sleep(0.25)
    time.sleep(0.25)
    return json.loads(out.read_text(encoding='utf-8-sig'))


def test_ordinary_guard_sees_an_elevated_waiter(host, tmp_path):
    if not ctypes.windll.shell32.IsUserAnAdmin():
        pytest.skip('needs an elevated test run to hold the lock from an elevated process')
    user = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True, text=True,
                          timeout=60, check=True).stdout.strip().split(',')[-1].strip('"')
    assert user.startswith('S-1-5-21-'), user
    # The ordinary token must reach this case's own folder (and nothing above or beside it).
    grant = subprocess.run(['icacls', str(tmp_path), '/grant', f'*{user}:(OI)(CI)M', '/T', '/Q'],
                           capture_output=True, text=True, timeout=60, check=False)
    assert grant.returncode == 0, grant.stdout + grant.stderr
    lane = tmp_path / 'lane-a'
    lane.mkdir()
    # The elevated lock owner writes its own lease (its real pid and start time) beside the lock.
    values = {'module': MODULE, 'folder': tmp_path, 'lock': lane / 'wake-waiter.lock', 'now': NOW, 'run': RUN}
    (tmp_path / 'holder.ps1').write_text(HOLDER % values, encoding='utf-8-sig')
    (tmp_path / 'ordinary.ps1').write_text(ORDINARY_GUARD % values, encoding='utf-8-sig')
    holder = subprocess.Popen([host, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File',
                               str(tmp_path / 'holder.ps1')], cwd=tmp_path,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 60
        while not (tmp_path / 'holder-ready.txt').is_file():
            assert holder.poll() is None and time.monotonic() < deadline, 'the elevated holder did not start'
            time.sleep(0.1)
        while_held = run_with_ordinary_token(host, tmp_path, 'while-held')
    finally:
        (tmp_path / 'holder-end.txt').write_text('x', encoding='ascii')
        holder.wait(timeout=60)
    after = run_with_ordinary_token(host, tmp_path, 'after')
    assert while_held == {'administrator': False, 'lock': 'held', 'lease': 'ok', 'owner': 'match',
                          'state': 'listening'}
    assert after == {'administrator': False, 'lock': 'free', 'lease': 'ok', 'owner': 'match',
                     'state': 'between_waiters'}
