# SPDX-License-Identifier: Apache-2.0
"""The WAKE row of the conversation window: shown only on request, computed by the wake guard, never fatal.

The window gets the row only when the coordinating launcher passes -WakeFleetPath. These cases use
real waiter files (a byte range lock taken by the test's own PowerShell process and a lease that names
it) under pytest's temporary directory. Nothing here reads the bridge, a lane's worktree or a real
waiter, and no case starts a lane. Every case runs on Windows PowerShell 5.1 and on PowerShell 7.
"""
from __future__ import annotations

import hashlib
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


ANCHOR = 'WD_REBOOT_EXPECTED_MANIFEST_HASH'


def anchored(anchor) -> str:
    """The launcher's manifest anchor as the window's process would inherit it (run_ps strips WD_ names)."""
    return f"$env:{ANCHOR} = '{anchor}'\n" if anchor is not None else ''


def functions(host: str, tmp_path: Path, body: str, *, fleet_path='', work_path='', guard=True, script=SCRIPT,
              anchor=None) -> dict:
    """Load the window's functions (and the guard), run the body, return its $Report."""
    load = anchored(anchor) + f". '{script}' -RuntimeRoot '{runtime(tmp_path)}' -PlainText"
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


def whole(host: str, tmp_path: Path, extra: str, iterations: int = 3, script=SCRIPT, anchor=None):
    """Run the whole window as a plain stream with writes and process starts turned into errors."""
    text = (anchored(anchor) + "function Write-Host { param($Object, $ForegroundColor, [switch]$NoNewline)\n"
            "    [Console]::WriteLine((@{text=[string]$Object; color=[string]$ForegroundColor} | ConvertTo-Json -Compress)) }\n"
            "function Start-Sleep { param($Milliseconds) }\n"
            "function Start-Process { throw 'viewer attempted process start' }\n"
            "function Set-Content { throw 'viewer attempted write' }\n"
            "function Out-File { throw 'viewer attempted write' }\n"
            f"& '{script}' -RuntimeRoot '{runtime(tmp_path)}' -ReaderPath '{READER}' -MaxIterations {iterations}"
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
    assert report['missing_guard'] is None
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
    lines = whole(host, tmp_path, f"-WakeFleetPath '{path}' -WakeGuardPath '{ROOT / 'tools' / 'no-such-guard.ps1'}'")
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


DECOY = "[Console]::WriteLine('DECOY RAN')\nfunction Get-WdWakeGuardSnapshot { throw 'decoy' }\n"
BUNDLED = 'tools-bootstrap/tools/wd_wake_guard.ps1'


def bundle(tmp_path: Path, *, guard: bytes | None, listed: str | None, manifest: bool = True) -> Path:
    """An installed layout three folders below tmp_path, with decoys where a walk above the bundle would look."""
    folder = tmp_path / 'store' / 'bundles' / 'commit'
    (folder / 'tools-bootstrap' / 'tools').mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SCRIPT, folder / SCRIPT.name)
    for decoy in (tmp_path / 'tools' / 'wd_wake_guard.ps1', tmp_path / '.agent-bridge' / 'bin' / 'BridgeIncrementalReader.ps1'):
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_text(DECOY, encoding='utf-8')
    target = folder / 'tools-bootstrap' / 'tools' / 'wd_wake_guard.ps1'
    if guard is None:
        target.unlink(missing_ok=True)
    else:
        target.write_bytes(guard)
    files = {SCRIPT.name: hashlib.sha256((folder / SCRIPT.name).read_bytes()).hexdigest().upper()}
    if listed is not None:
        files[BUNDLED] = listed
    if manifest:
        (folder / 'deployment-manifest.json').write_text(json.dumps(dict(schema_version='1', files=files), indent=1), encoding='utf-8')
    else:
        (folder / 'deployment-manifest.json').unlink(missing_ok=True)
    return folder


def anchor_of(folder: Path) -> str:
    return hashlib.sha256((folder / 'deployment-manifest.json').read_bytes()).hexdigest().upper()


def test_guard_role_requires_its_expected_manifest_path(host, tmp_path):
    guard = GUARD.read_bytes()
    digest = hashlib.sha256(guard).hexdigest()
    folder = bundle(tmp_path, guard=guard, listed=digest)
    alias = folder / 'other_helper.ps1'
    alias.write_bytes(guard)
    path = folder / 'deployment-manifest.json'
    manifest = json.loads(path.read_text(encoding='utf-8'))
    manifest['files'][alias.name] = digest
    path.write_text(json.dumps(manifest), encoding='utf-8')
    body = f"$Report.default = $null -ne (Resolve-WdConversationWakeGuard '')\n" \
           f"$Report.other = $null -ne (Resolve-WdConversationWakeGuard '{alias}')"
    assert functions(host, tmp_path, body, guard=False, script=folder / SCRIPT.name,
                     anchor=anchor_of(folder)) == {'default': True, 'other': False}


RESOLVE = r"""
function Resolve-Kind($requested) {
    $found = Resolve-WdConversationWakeGuard $requested
    if ($null -eq $found) { return 'none' }
    if ($found -is [scriptblock]) {
        . $found
        if ($null -ne (Get-Command New-WdWakeGuardTracker -CommandType Function -ErrorAction SilentlyContinue)) { return 'verified bytes' }
        return 'script block without the guard'
    }
    return 'path ' + [string]$found
}
$Report.default = Resolve-Kind ''
foreach ($entry in $paths.GetEnumerator()) { $Report[$entry.Key] = Resolve-Kind $entry.Value }
$Report.reader = try { [string](Resolve-WdConversationReader '') } catch { 'refused: ' + $_.Exception.Message }
"""


def test_an_installed_window_loads_only_the_guard_bytes_its_manifest_lists(host, tmp_path):
    real = GUARD.read_bytes()
    digest = hashlib.sha256(real).hexdigest()
    cases = {
        'listed_upper': (real, digest.upper(), True),
        'listed_lower': (real, digest, True),
        'not_bundled': (None, digest.upper(), True),
        'one_byte_changed': (real + b' ', digest.upper(), True),
        'decoy_bundled': (DECOY.encode(), digest.upper(), True),
        'not_listed': (real, None, True),
        'listed_is_not_a_hash': (real, 'yes', True),
        'no_manifest': (real, digest.upper(), False),
    }
    seen = {}
    for name, (guard, listed, manifest) in cases.items():
        folder = bundle(tmp_path / name, guard=guard, listed=listed, manifest=manifest)
        (folder / 'other.ps1').write_text(DECOY, encoding='utf-8')
        paths = {
            'explicit_bundled': folder / 'tools-bootstrap' / 'tools' / 'wd_wake_guard.ps1',
            'explicit_unlisted_inside': folder / 'other.ps1',
            'explicit_outside': tmp_path / name / 'tools' / 'wd_wake_guard.ps1',
            'explicit_walk_up': folder / '..' / '..' / '..' / 'tools' / 'wd_wake_guard.ps1',
            'explicit_real_source': GUARD,
        }
        table = '$paths = [ordered]@{ ' + '; '.join(f"{key} = '{value}'" for key, value in paths.items()) + ' }\n'
        seen[name] = functions(host, tmp_path / name, table + RESOLVE, guard=False, script=folder / SCRIPT.name,
                               anchor=anchor_of(folder) if manifest else 'A' * 64)
    for name in ('listed_upper', 'listed_lower'):
        assert seen[name] == {'default': 'verified bytes', 'explicit_bundled': 'verified bytes', 'explicit_unlisted_inside': 'none',
                              'explicit_outside': 'none', 'explicit_walk_up': 'none', 'explicit_real_source': 'none',
                              'reader': 'refused: conversation reader is unavailable; supply -ReaderPath'}, name
    for name in set(cases) - {'listed_upper', 'listed_lower'}:
        assert set(seen[name].values()) == {'none', 'refused: conversation reader is unavailable; supply -ReaderPath'}, (name, seen[name])


def test_an_installed_window_never_runs_a_file_from_above_its_bundle(host, tmp_path):
    real = GUARD.read_bytes()
    (tmp_path / 'lane-a').mkdir()
    path = fleet(tmp_path, ['lane-a'], closed_on_purpose=['lane-a'], boot_started_utc='2026-12-04T10:00:00Z')
    good = bundle(tmp_path / 'good', guard=real, listed=hashlib.sha256(real).hexdigest().upper())
    lines = whole(host, tmp_path, f"-WakeFleetPath '{path}'", script=good / SCRIPT.name, anchor=anchor_of(good))
    assert [line['text'] for line in lines if line['text'].startswith('WAKE')] == [
        'WAKE 0/1 listening | lane-a: closed on purpose, open work not known']
    for name, guard in (('missing', None), ('changed', DECOY.encode())):
        bad = bundle(tmp_path / name, guard=guard, listed=hashlib.sha256(real).hexdigest().upper())
        for extra in ('', f" -WakeGuardPath '{tmp_path / name / 'tools' / 'wd_wake_guard.ps1'}'"):
            lines = whole(host, tmp_path, f"-WakeFleetPath '{path}'" + extra, script=bad / SCRIPT.name, anchor=anchor_of(bad))
            texts = [line['text'] for line in lines]
            assert [text for text in texts if text.startswith('WAKE')] == ['WAKE cannot tell, wake guard not loaded'], (name, extra)
            assert not any('DECOY' in text for text in texts)
            assert any('ordinary discussion' in text for text in texts)
    # The same good bundle, opened by hand: no anchor from a launcher, so no guard.
    lines = whole(host, tmp_path, f"-WakeFleetPath '{path}'", script=good / SCRIPT.name)
    assert [line['text'] for line in lines if line['text'].startswith('WAKE')] == ['WAKE cannot tell, wake guard not loaded']


def test_an_installed_window_trusts_only_the_manifest_its_launcher_vouched_for(host, tmp_path):
    real = GUARD.read_bytes()
    digest = hashlib.sha256(real).hexdigest().upper()
    body = "$paths = [ordered]@{ explicit_bundled = '%s' }\n" + RESOLVE
    seen = {}

    def resolve(name, folder, anchor):
        seen[name] = functions(host, tmp_path / name, body % (folder / 'tools-bootstrap' / 'tools' / 'wd_wake_guard.ps1'),
                               guard=False, script=folder / SCRIPT.name, anchor=anchor)

    for name, change in (('upper', str.upper), ('lower', str.lower)):
        folder = bundle(tmp_path / name, guard=real, listed=digest)
        resolve(name, folder, change(anchor_of(folder)))
    for name, anchor in (('absent', None), ('empty', ''), ('not_hex', 'Z' * 64), ('short', 'A' * 63),
                         ('other_manifest', hashlib.sha256(b'another manifest').hexdigest().upper())):
        resolve(name, bundle(tmp_path / name, guard=real, listed=digest), anchor)
    # A manifest rewritten after the launcher took its anchor, to vouch for a replaced guard.
    folder = bundle(tmp_path / 'rewritten', guard=real, listed=digest)
    before = anchor_of(folder)
    bundle(tmp_path / 'rewritten', guard=DECOY.encode(), listed=hashlib.sha256(DECOY.encode()).hexdigest().upper())
    assert anchor_of(folder) != before
    resolve('rewritten', folder, before)
    # Size caps hold even when every hash agrees.
    large = real + b'#' * (1048577 - len(real))
    folder = bundle(tmp_path / 'large_guard', guard=large, listed=hashlib.sha256(large).hexdigest().upper())
    resolve('large_guard', folder, anchor_of(folder))
    folder = bundle(tmp_path / 'large_manifest', guard=real, listed=digest)
    manifest = folder / 'deployment-manifest.json'
    record = json.loads(manifest.read_text(encoding='utf-8'))
    record['pad'] = 'x' * 4194304
    manifest.write_text(json.dumps(record), encoding='utf-8')
    resolve('large_manifest', folder, anchor_of(folder))

    refused = 'refused: conversation reader is unavailable; supply -ReaderPath'
    for name in ('upper', 'lower'):
        assert seen[name] == {'default': 'verified bytes', 'explicit_bundled': 'verified bytes', 'reader': refused}, name
    for name in set(seen) - {'upper', 'lower'}:
        assert seen[name] == {'default': 'none', 'explicit_bundled': 'none', 'reader': refused}, (name, seen[name])


def test_a_source_tree_window_takes_the_guard_only_from_its_own_git_checkout(host, tmp_path):
    source = tmp_path / 'src'
    (source / 'ops' / 'windows' / 'reboot').mkdir(parents=True)
    (source / 'tools').mkdir()
    script = source / 'ops' / 'windows' / 'reboot' / SCRIPT.name
    shutil.copyfile(SCRIPT, script)
    shutil.copyfile(GUARD, source / 'tools' / 'wd_wake_guard.ps1')
    (tmp_path / 'elsewhere.ps1').write_text(DECOY, encoding='utf-8')
    table = "$paths = [ordered]@{ inside = '%s'; outside = '%s'; missing = '%s' }\n" % (
        source / 'tools' / 'wd_wake_guard.ps1', tmp_path / 'elsewhere.ps1', source / 'tools' / 'none.ps1')
    plain = functions(host, tmp_path, table + RESOLVE, guard=False, script=script)
    assert {plain['default'], plain['inside'], plain['outside'], plain['missing']} == {'none'}  # no .git: not a checkout
    (source / '.git').write_text('gitdir: elsewhere\n', encoding='utf-8')
    checkout = functions(host, tmp_path, table + RESOLVE, guard=False, script=script)
    assert Path(checkout['default'].removeprefix('path ')).resolve() == (source / 'tools' / 'wd_wake_guard.ps1').resolve()
    assert checkout['inside'] == checkout['default']
    assert checkout['outside'] == 'none' and checkout['missing'] == 'none'
    # A script that is three folders deep but not at ops/windows/reboot has no source root at all.
    odd = tmp_path / 'x' / 'y' / 'z'
    odd.mkdir(parents=True)
    shutil.copyfile(SCRIPT, odd / SCRIPT.name)
    (tmp_path / '.git').write_text('gitdir: elsewhere\n', encoding='utf-8')
    (tmp_path / 'tools').mkdir()
    (tmp_path / 'tools' / 'wd_wake_guard.ps1').write_text(DECOY, encoding='utf-8')
    (tmp_path / '.agent-bridge' / 'bin').mkdir(parents=True)
    (tmp_path / '.agent-bridge' / 'bin' / 'BridgeIncrementalReader.ps1').write_text(DECOY, encoding='utf-8')
    stray = functions(host, tmp_path, "$paths = [ordered]@{}\n" + RESOLVE, guard=False, script=odd / SCRIPT.name)
    assert stray == {'default': 'none', 'reader': 'refused: conversation reader is unavailable; supply -ReaderPath'}


INDEX = 'wd.wake-index-state.v1'
GENERATION = '0123456789abcdef0123456789abcdef'
LANE_PART = '0/1 listening | lane-a: closed on purpose, open work not known'

INDEX_BODY = r"""
$fleetPath = '%(fleet)s'
$statePath = Join-Path $root 'wake-index\state.json'
$generationPath = Join-Path $root 'wake-log-generation.json'
$utf8 = New-Object Text.UTF8Encoding($false)
[void][IO.Directory]::CreateDirectory((Join-Path $root 'wake-index'))
function Set-Generation($value) { [IO.File]::WriteAllText($generationPath, ('{"generation":"' + $value + '"}'), $utf8) }
function Set-State($changes, $writtenUtc) {
    $record = [ordered]@{ schema = '%(index)s'; fleet_run_id = '%(run)s'; generation = '%(generation)s'; publisher_pid = $PID; state = 'ready'
        boundary = @{ snapshot_id = 3; log = @{ file_identity = 'x'; generation = '%(generation)s'; offset = 10; prefix_sha256 = 'y' } } }
    foreach ($name in $changes.Keys) { if ($null -eq $changes[$name]) { $record.Remove($name) } else { $record[$name] = $changes[$name] } }
    [IO.File]::WriteAllText($statePath, ($record | ConvertTo-Json -Depth 6), $utf8)
    if ($null -ne $writtenUtc) { [IO.File]::SetLastWriteTimeUtc($statePath, $writtenUtc) }
}
function Set-Awaiting($changes, $writtenUtc) {
    $fields = @{ state = 'awaiting_append'; boundary = $null; error = 'partial canonical row at frozen EOF' }
    foreach ($name in $changes.Keys) { $fields[$name] = $changes[$name] }
    Set-State $fields $writtenUtc
}
function Add-Row($name, $path) {
    if (-not $path) { $path = $fleetPath }
    $wake = New-WdConversationWake $path ''
    Update-WdConversationWake $wake $now
    $Report[$name] = @{ text = $wake.Text; color = $wake.Color; mark = $wake.Mark }
}
$ended = [Diagnostics.Process]::Start((New-Object Diagnostics.ProcessStartInfo -Property @{ FileName = 'cmd.exe'; Arguments = '/c exit 0'; UseShellExecute = $false; CreateNoWindow = $true }))
$ended.WaitForExit()
Set-Generation '%(generation)s'
Set-State @{} $null;                                                  Add-Row 'ready'
Set-State @{ publisher_pid = 2147483644 } $null;                      Add-Row 'ready_needs_no_publisher'
Set-State @{ boundary = @{ log = @{ generation = 'f' * 32 } } } $null; Add-Row 'ready_boundary_of_other_generation'
Set-State @{ boundary = $null } $null;                                Add-Row 'ready_without_boundary'
Set-State @{ state = 'building'; boundary = $null } $null;            Add-Row 'building'
Set-State @{ state = 'building'; publisher_pid = 2147483644 } $null;  Add-Row 'building_no_such_process'
Set-State @{ state = 'building'; publisher_pid = $ended.Id } $ended.StartTime.ToUniversalTime().AddSeconds(-10); Add-Row 'building_publisher_ended'
Set-State @{ state = 'building' } ([DateTime]::UtcNow.AddDays(-2));   Add-Row 'building_number_given_to_a_later_process'
Set-State @{ state = 'building'; publisher_pid = "$PID" } $null;      Add-Row 'building_pid_as_text'
Set-State @{ state = 'building'; publisher_pid = $null } $null;       Add-Row 'building_without_pid'
Set-Awaiting @{} $null;                                              Add-Row 'awaiting_append'
$older = (Get-Process -Id $PID).StartTime.ToUniversalTime().AddMilliseconds(-500)
Set-State @{ state = 'building'; boundary = $null } $older;           Add-Row 'building_with_clock_slack'
Set-Awaiting @{} $older;                                             Add-Row 'awaiting_recently_reused_pid'
Set-Awaiting @{} $null
$writer = [IO.File]::Open($statePath, 'Open', 'Write', [IO.FileShare]::ReadWrite)
try { Add-Row 'awaiting_open_for_write' } finally { $writer.Dispose() }
Set-Awaiting @{ publisher_pid = $ended.Id } $null;                   Add-Row 'awaiting_publisher_ended'
Set-Awaiting @{} ([DateTime]::UtcNow.AddDays(-2));                    Add-Row 'awaiting_pid_reused'
Set-Awaiting @{ publisher_pid = "$PID" } $null;                      Add-Row 'awaiting_pid_as_text'
Set-Awaiting @{ fleet_run_id = 'earlier-run' } $null;                 Add-Row 'awaiting_other_run'
Set-Awaiting @{ generation = 'f' * 32 } $null;                        Add-Row 'awaiting_other_generation'
Set-Awaiting @{ schema = @('%(index)s') } $null;                      Add-Row 'awaiting_schema_is_list'
Set-Awaiting @{ state = @('awaiting_append') } $null;                 Add-Row 'awaiting_state_is_list'
Set-Awaiting @{ boundary = @{ log = @{ generation = '%(generation)s' } } } $null; Add-Row 'awaiting_with_boundary'
Set-State @{ state = 'failed'; boundary = $null } $null;              Add-Row 'failed'
Set-State @{ state = 'resting' } $null;                               Add-Row 'state_word_not_known'
Set-State @{ state = $null } $null;                                   Add-Row 'no_state'
Set-State @{ fleet_run_id = 'earlier-run' } $null;                    Add-Row 'other_run'
Set-State @{ generation = 'f' * 32 } $null;                           Add-Row 'other_generation'
Set-State @{ schema = 'wd.wake-index-state.v2' } $null;               Add-Row 'other_schema'
[IO.File]::WriteAllText($statePath, '{"schema":', $utf8);             Add-Row 'state_not_json'
[IO.File]::WriteAllText($statePath, '[1]', $utf8);                    Add-Row 'state_is_a_list'
[IO.File]::WriteAllText($statePath, ('{"schema":"%(index)s","pad":"' + ('x' * 70000) + '"}'), $utf8); Add-Row 'state_too_large'
[IO.File]::Delete($statePath);                                        Add-Row 'no_state_file'
Set-State @{} $null
Add-Row 'older_launcher' '%(old)s'
Add-Row 'other_index_schema' '%(other)s'
Add-Row 'index_field_is_a_number' '%(number)s'
Add-Row 'alert_lane_index_ready' '%(alert)s'
Set-State @{ state = 'building'; boundary = $null } $null;            Add-Row 'alert_lane_index_building' '%(alert)s'
Set-Awaiting @{} $null;                                              Add-Row 'alert_lane_index_awaiting' '%(alert)s'
Set-State @{} $null
Set-Generation ('f' * 32);                                            Add-Row 'local_generation_differs'
Set-Generation 'not a token';                                         Add-Row 'local_generation_malformed'
[IO.File]::Delete($generationPath);                                   Add-Row 'no_local_generation'
"""


def index_fleets(tmp_path: Path) -> dict:
    """Fleet records in one folder, so that they share the generation and the index state beside them."""
    (tmp_path / 'lane-a').mkdir()
    (tmp_path / 'lane-b').mkdir()
    (tmp_path / 'lane-b' / 'wake-waiter.lock').write_bytes(b'W' + b' ' * 30)  # there and free: never came up
    base = dict(schema='wd.wake-fleet.v1', fleet_run_id=RUN, boot_started_utc='2026-12-04T10:00:00Z',
                lanes=[dict(agent='lane-a', folder=str(tmp_path / 'lane-a'))], closed_on_purpose=['lane-a'])
    records = {
        'fleet': base | dict(index_publication=INDEX),
        'old': base,
        'other': base | dict(index_publication='wd.wake-index-state.v9'),
        'number': base | dict(index_publication=7),
        'alert': base | dict(index_publication=INDEX, closed_on_purpose=[],
                             lanes=[dict(agent='lane-b', folder=str(tmp_path / 'lane-b'))]),
    }
    paths = {}
    for name, record in records.items():
        paths[name] = tmp_path / f'{name}-fleet.json'
        paths[name].write_text(json.dumps(record), encoding='utf-8')
    return paths


def test_window_shows_only_routing_reasons_bound_to_its_run_and_generation(host, tmp_path):
    directory = tmp_path / RUN
    directory.mkdir()
    fleet_path = fleet(directory, ['lane-a'], closed_on_purpose=['lane-a']).rename(directory / 'wake-fleet.json')
    generation = '12ab' * 8
    (directory / 'wake-log-generation.json').write_text(json.dumps({'generation': generation}), encoding='utf-8')
    record = dict(schema='wd.wake-routing.v1', fleet_run_id=RUN, log_generation=generation,
                  route='canonical', reason='publisher_busy')
    body = f"Set-Boot '{fleet_path}' 10\n" + r"""
function Read-Row($key) {
    $wake = New-WdConversationWake $fleetPath ''
    Update-WdConversationWake $wake $now
    $Report[$key] = $wake.Text
}
""" + f"$fleetPath = '{fleet_path}'\nRead-Row 'absent'\n"
    changes_by_key = {
        'valid': {}, 'run': {'fleet_run_id': 'other'}, 'generation': {'log_generation': 'ab12' * 8},
        'unknown': {'reason': 'unknown reason'}, 'wrong_route': {'route': 'indexed'},
        'mixed_wrong_generation': {'route': 'mixed', 'reason': 'publisher_exited', 'log_generation': 'ab12' * 8},
        'mixed_prelaunch': {'route': 'mixed', 'reason': 'publisher_busy'},
    }
    loss_reasons = ['coverage_failed', 'publisher_exited', 'readiness_lost']
    for reason in loss_reasons:
        for route in ['canonical', 'mixed']:
            changes_by_key[f'{route}_{reason}'] = {'route': route, 'reason': reason}
    for key, changes in changes_by_key.items():
        payload = json.dumps(record | changes)
        body += (f"[IO.File]::WriteAllText('{directory / 'wake-routing.json'}', '{payload}')\n"
                 f"Read-Row '{key}'\n")
    report = functions(host, tmp_path, body)
    assert report.pop('valid').startswith('WAKE canonical routing: publisher busy | ')
    for reason in loss_reasons:
        description = reason.replace('_', ' ')
        assert report.pop(f'canonical_{reason}') == f'WAKE canonical routing: {description} | ' + LANE_PART
        assert report.pop(f'mixed_{reason}') == f'WAKE native indexed; supervised canonical: {description} | ' + LANE_PART
    assert set(report.values()) == {'WAKE ' + LANE_PART}


def test_the_row_starts_with_the_index_state_a_newer_launcher_advertises(host, tmp_path):
    paths = index_fleets(tmp_path)
    report = functions(host, tmp_path, INDEX_BODY % dict(paths, index=INDEX, run=RUN, generation=GENERATION))
    gray = dict(color='Gray', mark='index:ready,lane-a:closed_on_purpose/info')
    assert report.pop('ready') == dict(gray, text='WAKE first index published | ' + LANE_PART)
    assert report.pop('ready_needs_no_publisher') == dict(gray, text='WAKE first index published | ' + LANE_PART)
    assert report.pop('building') == dict(text='WAKE index building, wake not ready yet | ' + LANE_PART, color='Yellow',
                                          mark='index:building,lane-a:closed_on_purpose/info')
    assert report.pop('building_with_clock_slack') == dict(
        text='WAKE index building, wake not ready yet | ' + LANE_PART, color='Yellow',
        mark='index:building,lane-a:closed_on_purpose/info')
    waiting_label = 'WAKE last row incomplete, index coverage pending | '
    assert report.pop('awaiting_append') == dict(text=waiting_label + LANE_PART, color='Yellow',
                                                 mark='index:awaiting_append,lane-a:closed_on_purpose/info')
    assert report.pop('failed') == dict(text='WAKE INDEX FAILED, lanes cannot be woken through it | ' + LANE_PART, color='Red',
                                        mark='index:failed,lane-a:closed_on_purpose/info')
    # A record of an older launcher advertises nothing: the row is the guard's row and nothing else.
    assert report.pop('older_launcher') == dict(text='WAKE ' + LANE_PART, color='Gray', mark='lane-a:closed_on_purpose/info')
    # The lanes' own alert stays whatever the index says, and the index never makes the colour milder.
    ready = report.pop('alert_lane_index_ready')
    assert ready['text'].startswith('WAKE first index published | 0/1 listening, 1 need attention | lane-b: ') and ready['color'] == 'Red'
    assert ready['mark'] == 'index:ready,lane-b:never_came_up/alert'
    building = report.pop('alert_lane_index_building')
    assert building['text'].startswith('WAKE index building, wake not ready yet | 0/1 listening, 1 need attention | lane-b: ')
    assert building['color'] == 'Red'
    awaiting = report.pop('alert_lane_index_awaiting')
    assert awaiting['text'].startswith(waiting_label + '0/1 listening, 1 need attention | lane-b: ')
    assert awaiting['color'] == 'Red'
    assert awaiting['mark'] == 'index:awaiting_append,lane-b:never_came_up/alert'
    assert set(report) == {
        'awaiting_publisher_ended', 'awaiting_pid_reused', 'awaiting_pid_as_text', 'awaiting_other_run',
        'awaiting_recently_reused_pid', 'awaiting_open_for_write',
        'awaiting_other_generation', 'awaiting_schema_is_list', 'awaiting_state_is_list', 'awaiting_with_boundary',
        'ready_boundary_of_other_generation', 'ready_without_boundary', 'building_no_such_process', 'building_publisher_ended',
        'building_number_given_to_a_later_process', 'building_pid_as_text', 'building_without_pid', 'state_word_not_known',
        'no_state', 'other_run', 'other_generation', 'other_schema', 'state_not_json', 'state_is_a_list', 'state_too_large',
        'no_state_file', 'other_index_schema', 'index_field_is_a_number', 'local_generation_differs',
        'local_generation_malformed', 'no_local_generation'}
    for name, row in report.items():
        assert row == dict(text='WAKE index state not known | ' + LANE_PART, color='Yellow',
                           mark='index:unknown,lane-a:closed_on_purpose/info'), name


def test_the_whole_window_prints_the_row_again_when_the_index_state_changes(host, tmp_path):
    paths = index_fleets(tmp_path)
    (tmp_path / 'wake-index').mkdir()
    (tmp_path / 'wake-log-generation.json').write_text(json.dumps(dict(generation=GENERATION)), encoding='ascii')
    state = dict(schema=INDEX, fleet_run_id=RUN, generation=GENERATION, publisher_pid=1, state='ready',
                 boundary=dict(snapshot_id=1, log=dict(file_identity='x', generation=GENERATION, offset=1, prefix_sha256='y')))
    (tmp_path / 'wake-index' / 'state.json').write_text(json.dumps(state), encoding='utf-8')
    before = snapshot(tmp_path / 'wake-index') | snapshot(tmp_path / 'lane-a')
    lines = whole(host, tmp_path, f"-WakeFleetPath '{paths['fleet']}'", iterations=4)
    assert [line for line in lines if line['text'].startswith('WAKE')] == [
        dict(text='WAKE first index published | ' + LANE_PART, color='Gray')]
    assert before == snapshot(tmp_path / 'wake-index') | snapshot(tmp_path / 'lane-a')
    # The state changes while the lanes do not: the mark differs, so a plain stream prints once more.
    report = functions(host, tmp_path, r"""
$wake = New-WdConversationWake '%s' ''
Update-WdConversationWake $wake $now
$first = $wake.Mark
[IO.File]::Delete((Join-Path $root 'wake-index\state.json'))
Update-WdConversationWake $wake $now.AddSeconds(2)
$Report.within = ($wake.Mark -ceq $first)
Update-WdConversationWake $wake $now.AddSeconds(6)
$Report.after = $wake.Mark
$Report.first = $first
""" % paths['fleet'])
    assert report == {'within': True, 'first': 'index:ready,lane-a:closed_on_purpose/info',
                      'after': 'index:unknown,lane-a:closed_on_purpose/info'}
