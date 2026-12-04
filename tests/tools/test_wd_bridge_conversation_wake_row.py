# SPDX-License-Identifier: Apache-2.0
"""The WAKE row of the conversation window: shown only on request, computed by the wake guard, never fatal.

The window gets the row only when the coordinating launcher passes -WakeFleetPath. These cases use
real waiter files (a byte range lock taken by the test's own PowerShell process and a lease that names
it) under pytest's temporary directory. Nothing here reads the bridge, a lane's worktree or a real
waiter, and no case starts a lane. Every case runs on Windows PowerShell 5.1 and on PowerShell 7.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows byte range locks')

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'ops' / 'windows' / 'reboot' / 'Show-WdBridgeConversation.ps1'
GUARD = ROOT / 'tools' / 'wd_wake_guard.ps1'
READER = ROOT / '.agent-bridge' / 'bin' / 'BridgeIncrementalReader.ps1'
HOSTS = {'windows-powershell': 'powershell', 'pwsh': 'pwsh'}
RUN = 'fleet-run-1'


@pytest.fixture(params=sorted(HOSTS))
def host(request):
    found = shutil.which(HOSTS[request.param])
    if not found:
        pytest.skip(f'{request.param} is not installed')
    return found


def runtime(tmp_path: Path) -> Path:
    root = tmp_path / 'runtime'
    (root / 'shared').mkdir(parents=True, exist_ok=True)
    row = dict(ts_utc='2026-12-04T12:00:00Z', agent='codex-lead-1', type='message', status='progress',
               message='ordinary discussion')
    (root / 'shared' / 'events.jsonl').write_text(json.dumps(row) + '\n', encoding='utf-8')
    return root


def fleet(tmp_path: Path, lanes, **fields) -> Path:
    record = dict(schema='wd.wake-fleet.v1', fleet_run_id=RUN, boot_started_utc='BOOT',
                  lanes=[dict(agent=name, folder=str(tmp_path / name)) for name in lanes]) | fields
    path = tmp_path / 'fleet.json'
    path.write_text(json.dumps(record), encoding='utf-8')
    return path


def run_ps(host: str, tmp_path: Path, text: str, timeout: int = 120):
    script = tmp_path / 'case.ps1'
    script.write_text(text, encoding='utf-8-sig')
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(('WD_', 'AGENT_BRIDGE_', 'GIT_AUTHOR_', 'GIT_COMMITTER_', 'GROK_'))}
    env.pop('PSModulePath', None)  # a PowerShell 7 module path breaks Windows PowerShell 5.1 modules
    done = subprocess.run([host, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(script)],
                          cwd=tmp_path, env=env, capture_output=True, text=True, encoding='utf-8', timeout=timeout)
    assert done.returncode == 0, (done.stdout[-2000:], done.stderr[-4000:])
    return done.stdout


def functions(host: str, tmp_path: Path, body: str, *, fleet_path='', work_path='', guard=True) -> dict:
    """Load the window's functions (and the guard), run the body, return its $Report."""
    load = f". '{SCRIPT}' -RuntimeRoot '{runtime(tmp_path)}' -PlainText"
    if fleet_path:
        load += f" -WakeFleetPath '{fleet_path}'"
    if work_path:
        load += f" -WakeWorkPath '{work_path}'"
    text = ("$ErrorActionPreference = 'Stop'\n" + load + "\n" + (f". '{GUARD}'\n" if guard else '')
            + "$Report = [ordered]@{}\n$root = '" + str(tmp_path) + "'\n"
            + "$now = [DateTime]::UtcNow\n"
            + "function Set-Boot($path, $secondsAgo) { $t = [IO.File]::ReadAllText($path).Replace('BOOT', $now.AddSeconds(-$secondsAgo).ToString('o'))\n"
            + "    [IO.File]::WriteAllText($path, $t, (New-Object Text.UTF8Encoding($false))) }\n"
            + "function Write-OwnLease($agent, $state) {\n"
            + "    $lease = [ordered]@{ schema = 'wd.wake-waiter-lease.v1'; agent = $agent; pid = $PID\n"
            + "        process_start_utc = (Get-Process -Id $PID).StartTime.ToUniversalTime().ToString('o'); fleet_run_id = '" + RUN + "'\n"
            + "        waiter_started_utc = $now.AddSeconds(-300).ToString('o'); state = $state; quota_hold_until_utc = $null; last_turn_error = $null }\n"
            + "    [IO.File]::WriteAllText((Join-Path $root \"$agent\\wake-waiter-lease.json\"), ($lease | ConvertTo-Json), (New-Object Text.UTF8Encoding($false))) }\n"
            + body + "\n$Report | ConvertTo-Json -Depth 6 -Compress\n")
    return json.loads(run_ps(host, tmp_path, text).strip().splitlines()[-1])


def whole(host: str, tmp_path: Path, extra: str, iterations: int = 3):
    """Run the whole window as a plain stream with writes and process starts turned into errors."""
    text = ("function Write-Host { param($Object, $ForegroundColor, [switch]$NoNewline)\n"
            "    [Console]::WriteLine((@{text=[string]$Object; color=[string]$ForegroundColor} | ConvertTo-Json -Compress)) }\n"
            "function Start-Sleep { param($Milliseconds) }\n"
            "function Start-Process { throw 'viewer attempted process start' }\n"
            "function Set-Content { throw 'viewer attempted write' }\n"
            "function Out-File { throw 'viewer attempted write' }\n"
            f"& '{SCRIPT}' -RuntimeRoot '{runtime(tmp_path)}' -ReaderPath '{READER}' -MaxIterations {iterations}"
            f" -PollIntervalMs 100 -PlainText {extra}\n")
    return [json.loads(line) for line in run_ps(host, tmp_path, text).splitlines() if line.strip().startswith('{')]


def snapshot(folder: Path) -> dict:
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.rglob('*') if p.is_file()}


def test_without_a_fleet_path_there_is_no_row_and_no_guard_is_loaded(host, tmp_path):
    lines = whole(host, tmp_path, '')
    assert any('ordinary discussion' in line['text'] for line in lines)
    assert not any(line['text'].startswith('WAKE') for line in lines)
    report = functions(host, tmp_path, r"""
$view = New-WdConversationView
Update-WdConversationWake $view.Wake $now
$Report.enabled = $view.Wake.Enabled; $Report.text = $view.Wake.Text
$Report.guard_loaded = $null -ne (Get-Command Get-WdWakeGuardSnapshot -CommandType Function -ErrorAction SilentlyContinue)
""", guard=False)
    assert report == {'enabled': False, 'text': '', 'guard_loaded': False}


def test_the_row_is_the_guards_reading_of_real_waiter_files(host, tmp_path):
    for lane in ('lane-a', 'lane-b', 'lane-c', 'lane-d'):
        (tmp_path / lane).mkdir()
    (tmp_path / 'lane-d' / 'wake-waiter.lock').write_bytes(b'W' + b' ' * 30)  # there and free, no lease
    path = fleet(tmp_path, ['lane-a', 'lane-b', 'lane-c', 'lane-d'], closed_on_purpose=['lane-b'])
    report = functions(host, tmp_path, r"""
Set-Boot '%s' 600
$held = New-WdWakeWaiterLock -LockPath (Join-Path $root 'lane-a\wake-waiter.lock')
Write-OwnLease 'lane-a' 'waiting'
$view = New-WdConversationView
$wake = $view.Wake
Update-WdConversationWake $wake $now
$Report.first = @{ text = $wake.Text; color = $wake.Color; mark = $wake.Mark }
# Within the interval nothing is read again, even though the lock is gone by then.
$held.Dispose()
Update-WdConversationWake $wake $now.AddSeconds(4)
$Report.within = $wake.Mark
Update-WdConversationWake $wake $now.AddSeconds(6)
$Report.after = @{ text = $wake.Text; mark = $wake.Mark }
""" % path, fleet_path=str(path))
    first = report['first']
    assert first['text'].startswith('WAKE 1/4 listening, 2 need attention | lane-d: ')
    assert first['color'] == 'Red'
    assert first['mark'] == ('lane-a:listening/ok,lane-b:closed_on_purpose/info,'
                             'lane-c:cannot_tell/warn,lane-d:never_came_up/alert')
    assert first['text'].index('lane-d:') < first['text'].index('lane-c:') < first['text'].index('lane-b:')
    assert 'lane-a:' not in first['text']  # a lane that is fine is only counted
    assert report['within'] == first['mark']
    assert report['after']['text'].startswith('WAKE 0/4 listening')
    assert 'lane-a:listening' not in report['after']['mark']


FLEET_FAILURES = {
    'missing': (None, 'fleet record not readable'),
    'empty': (b'', 'fleet record not readable'),
    'not_json': (b'{"schema": ', 'fleet record not readable'),
    'a_list': (b'[1, 2]', 'fleet record not readable'),
    'too_large': (b'{"schema":"wd.wake-fleet.v1","pad":"' + b'x' * 70000 + b'"}', 'fleet record not readable'),
    'other_schema': (dict(schema='wd.wake-fleet.v2'), 'fleet record schema not known'),
    'no_run': (dict(fleet_run_id=''), 'fleet run id not valid'),
    'run_with_blank': (dict(fleet_run_id='run 1'), 'fleet run id not valid'),
    'run_is_number': (dict(fleet_run_id=7), 'fleet run id not valid'),
    'bad_boot': (dict(boot_started_utc='yesterday'), 'boot start time not valid'),
    'no_lanes': (dict(lanes=[]), 'lane list not valid'),
    'lanes_is_text': (dict(lanes='lane-a'), 'lane list not valid'),
    'too_many_lanes': (dict(lanes=[dict(agent=f'lane-{n}', folder='x') for n in range(33)]), 'lane list not valid'),
    'closed_is_text': (dict(closed_on_purpose='lane-a'), 'closed lane list not valid'),
    'closed_has_number': (dict(closed_on_purpose=['lane-a', 3]), 'closed lane list not valid'),
}


def test_a_fleet_record_that_cannot_be_used_is_a_visible_cannot_tell(host, tmp_path):
    (tmp_path / 'lane-a').mkdir()
    good = dict(schema='wd.wake-fleet.v1', fleet_run_id=RUN, boot_started_utc='2026-12-04T10:00:00Z',
                lanes=[dict(agent='lane-a', folder=str(tmp_path / 'lane-a'))])
    for name, (content, _) in FLEET_FAILURES.items():
        if content is None:
            continue
        raw = content if isinstance(content, bytes) else json.dumps(good | content).encode()
        (tmp_path / f'{name}.json').write_bytes(raw)
    # One lane and one closed entry: a list of one stays a list.
    (tmp_path / 'one.json').write_text(json.dumps(good | dict(closed_on_purpose=['lane-a'])), encoding='utf-8')
    report = functions(host, tmp_path, r"""
foreach ($name in @(%s, 'one')) {
    $wake = New-WdConversationWake (Join-Path $root "$name.json") ''
    Update-WdConversationWake $wake $now
    $Report[$name] = @{ text = $wake.Text; color = $wake.Color }
}
""" % ', '.join(f"'{name}'" for name in FLEET_FAILURES))
    for name, (_, reason) in FLEET_FAILURES.items():
        assert report[name] == {'text': 'WAKE cannot tell, ' + reason, 'color': 'Yellow'}, name
    assert report['one'] == {'text': 'WAKE 0/1 listening | lane-a: closed on purpose, open work not known', 'color': 'Gray'}


def test_open_work_comes_only_from_a_fresh_work_record(host, tmp_path):
    (tmp_path / 'lane-a').mkdir()
    path = fleet(tmp_path, ['lane-a'], closed_on_purpose=['lane-a'])
    report = functions(host, tmp_path, r"""
Set-Boot '%s' 600
function Write-Work($name, $ageSeconds, $schema, $byAgent) {
    $record = [ordered]@{ schema = $schema; written_utc = $now.AddSeconds(-$ageSeconds).ToString('o'); by_agent = $byAgent }
    [IO.File]::WriteAllText((Join-Path $root $name), ($record | ConvertTo-Json -Depth 5), (New-Object Text.UTF8Encoding($false)))
}
$open = @{ 'lane-a' = @{ open_count = 2; oldest_open_utc = $now.AddSeconds(-180).ToString('o'); turn_begun_utc = $null
                         turn_completed_utc = $null; turn_records_complete = $true } }
Write-Work 'fresh.json' 10 'wd.wake-work.v1' $open
Write-Work 'stale.json' 600 'wd.wake-work.v1' $open
Write-Work 'future.json' -600 'wd.wake-work.v1' $open
Write-Work 'schema.json' 10 'wd.wake-work.v0' $open
Write-Work 'other_lane.json' 10 'wd.wake-work.v1' @{ 'lane-z' = $open['lane-a'] }
Write-Work 'bad_name.json' 10 'wd.wake-work.v1' @{ 'Lane A' = $open['lane-a'] }
[IO.File]::WriteAllText((Join-Path $root 'broken.json'), '{"schema":', (New-Object Text.UTF8Encoding($false)))
foreach ($name in @('fresh', 'stale', 'future', 'schema', 'other_lane', 'bad_name', 'broken', 'absent', '')) {
    $workPath = ''
    if ($name) { $workPath = Join-Path $root "$name.json" }
    $wake = New-WdConversationWake '%s' $workPath
    Update-WdConversationWake $wake $now
    $key = $name
    if (-not $key) { $key = 'no_path' }
    $Report[$key] = $wake.Text
}
""" % (path, path))
    assert report.pop('fresh') == 'WAKE 0/1 listening | lane-a: closed on purpose, 2 waiting, oldest 3 min'
    assert set(report) == {'stale', 'future', 'schema', 'other_lane', 'bad_name', 'broken', 'absent', 'no_path'}
    for name, text in report.items():
        assert text == 'WAKE 0/1 listening | lane-a: closed on purpose, open work not known', name


def test_a_missing_or_failing_guard_and_outside_text_never_reach_the_loop(host, tmp_path):
    (tmp_path / 'lane-a').mkdir()
    escape = '\x1b[31mlane'
    path = fleet(tmp_path, ['lane-a'], closed_on_purpose=['lane-a'])
    hostile = tmp_path / 'hostile.json'
    hostile.write_text(json.dumps(dict(schema='wd.wake-fleet.v1', fleet_run_id=RUN, boot_started_utc='2026-12-04T10:00:00Z',
                                       lanes=[dict(agent=escape, folder=str(tmp_path / 'lane-a')),
                                              dict(agent='lane-a', folder=7), 'text', None])), encoding='utf-8')
    report = functions(host, tmp_path, r"""
Set-Boot '%s' 600
$wake = New-WdConversationWake '%s' ''
Update-WdConversationWake $wake $now
$Report.not_loaded = @{ text = $wake.Text; color = $wake.Color }
$Report.default_guard = Resolve-WdConversationWakeGuard ''
$Report.missing_guard = Resolve-WdConversationWakeGuard (Join-Path $root 'no-such-guard.ps1')
. '%s'
$wake = New-WdConversationWake '%s' ''
Update-WdConversationWake $wake $now
$Report.hostile = $wake.Text
$Report.hostile_codes_ok = @($wake.Text.ToCharArray() | Where-Object { [int]$_ -lt 32 -or [int]$_ -gt 126 }).Count -eq 0
function Get-WdWakeGuardSnapshot { throw 'guard broke' }
$wake = New-WdConversationWake '%s' ''
Update-WdConversationWake $wake $now
$Report.failed = @{ text = $wake.Text; color = $wake.Color }
""" % (path, path, GUARD, hostile, path), guard=False)
    assert report['not_loaded'] == {'text': 'WAKE cannot tell, wake guard not loaded', 'color': 'Yellow'}
    assert Path(report['default_guard']).resolve() == GUARD.resolve()
    assert report['missing_guard'] == ''
    assert report['hostile'].startswith('WAKE 0/4 listening, 4 need attention | ')
    assert report['hostile'].count('cannot tell, lane name or folder not valid') == 4
    assert report['hostile_codes_ok'] is True
    assert report['failed'] == {'text': 'WAKE cannot tell, wake guard failed', 'color': 'Yellow'}


def test_the_whole_window_prints_the_row_once_and_writes_nothing(host, tmp_path):
    for lane in ('lane-a', 'lane-b'):
        (tmp_path / lane).mkdir()
    (tmp_path / 'lane-b' / 'wake-waiter.lock').write_bytes(b'W' + b' ' * 30)
    path = fleet(tmp_path, ['lane-a', 'lane-b'], closed_on_purpose=['lane-a'],
                 boot_started_utc='2026-12-04T10:00:00Z')
    before = snapshot(tmp_path / 'lane-a') | snapshot(tmp_path / 'lane-b') | {str(path): (path.read_bytes(), path.stat().st_mtime_ns)}
    lines = whole(host, tmp_path, f"-WakeFleetPath '{path}'", iterations=4)
    wake = [line for line in lines if line['text'].startswith('WAKE')]
    assert len(wake) == 1, wake  # the ages move on, the states do not: one print
    assert wake[0]['text'].startswith('WAKE 0/2 listening, 1 need attention | lane-b: ')
    assert wake[0]['color'] == 'Red'
    assert any('ordinary discussion' in line['text'] for line in lines)
    assert before == snapshot(tmp_path / 'lane-a') | snapshot(tmp_path / 'lane-b') | {str(path): (path.read_bytes(), path.stat().st_mtime_ns)}
    # A guard that is not there leaves a window that still shows the conversation.
    lines = whole(host, tmp_path, f"-WakeFleetPath '{path}' -WakeGuardPath '{tmp_path / 'no-such-guard.ps1'}'")
    assert [line['text'] for line in lines if line['text'].startswith('WAKE')] == ['WAKE cannot tell, wake guard not loaded']
    assert any('ordinary discussion' in line['text'] for line in lines)


def test_the_frame_shows_the_row_below_the_strip_and_drops_it_on_a_short_window(host, tmp_path):
    report = functions(host, tmp_path, r"""
function Show-Frame($height, $enabled) {
    $global:writes = [Collections.Generic.List[object]]::new()
    $global:frameHeight = $height
    $view = New-WdConversationView
    $view.Interactive = $true
    $view.ShowActions = $false
    $view.Wake.Enabled = $enabled
    $view.Wake.Text = 'WAKE 5/6 listening, 1 need attention | lane-c: NO WAITER for 5 min'
    $view.Wake.Color = 'Red'
    Add-WdConversationLine $view 'ordinary visible discussion' 'Green'
    Show-WdConversationFrame $view
    return , @($global:writes | Sort-Object { $_.y } | ForEach-Object { $_.text })
}
function Get-WdConversationGeometry { [pscustomobject]@{ Width = 100; Height = $global:frameHeight; Left = 0; Top = 0 } }
function Write-WdConversationScreenLine { param($X, $Y, $Text, $Color, $Width) $global:writes.Add(@{ y = $Y; text = $Text; color = $Color }) }
$Report.tall = Show-Frame 12 $true
$Report.off = Show-Frame 12 $false
$Report.short = Show-Frame 6 $true
""", guard=False)
    tall = report['tall']
    assert tall[4].startswith('FOR YOU ') and tall[5].startswith('WAKE 5/6 listening, 1 need attention')
    assert tall.index('ordinary visible discussion') == 6
    assert not any(text.startswith('WAKE') for text in report['off'])
    assert report['off'].index('ordinary visible discussion') == 5
    # Six rows: four head rows, the strip and one row for the conversation; the WAKE row gives way.
    assert not any(text.startswith('WAKE') for text in report['short'])
    assert 'ordinary visible discussion' in report['short']
