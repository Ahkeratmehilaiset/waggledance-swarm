"""Worker quota reads through the shared installed observer. No provider processes."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

from tools import bridge_capacity_collector as collector
from tools import wd_agy_capacity

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / 'tests/tools/fixtures/wd_agy_capacity/usage_live_20261207.json'
NOW = datetime(2026, 12, 7, 11, 5, tzinfo=timezone.utc)


def test_worker_capture_budget_failure_and_expiry(tmp_path, monkeypatch):
    stamp = NOW
    monkeypatch.setattr(collector, '_utc_now', lambda: stamp)
    path = tmp_path / 'observer.sqlite'
    grok = str(tmp_path / 'grok.exe')
    agy = str(tmp_path / 'agy.exe')
    commands = []
    error = None

    def usage(executable):
        commands.append(executable)
        if executable == agy:
            return FIXTURE.read_bytes(), None
        assert executable == grok
        return b'{"windows":[{"used_percent":10,"resets_at":"2026-12-07T12:05:00Z"}]}', error

    monkeypatch.setattr(wd_agy_capacity, 'read_usage_json', usage)
    assert collector.poll_worker_usage(path, 'gemini', agy) == 'observed'
    assert collector.poll_worker_usage(path, 'grok', grok) == 'observed'
    assert collector.poll_worker_usage(path, 'gemini', agy) == 'not_due'
    view = collector.status(path, now=NOW)
    gemini, grok_result = view['worker_observations']
    assert view['observations'] == []
    assert [w['remaining_percent'] for w in gemini['windows']] == [98.6335, 80.5679]
    assert grok_result['windows'][0]['remaining_percent'] == 90
    assert grok_result['windows'][0]['duration_minutes'] is None
    assert 'session' not in grok_result and 'account_pool' not in grok_result
    assert commands == [agy, grok]
    assert collector.poll_worker_usage(path, 'gemini', None) == 'executable_pin_unavailable'
    invalidated = collector.status(path, now=stamp)['worker_observations'][0]
    assert all(w['freshness'] == 'stale' for w in invalidated['windows'])
    stamp += timedelta(minutes=5)
    error = 'nonzero_exit'
    assert collector.poll_worker_usage(path, 'grok', grok) == 'plan_read_failed'
    assert collector.poll_worker_usage(path, 'gemini', None) == 'executable_pin_unavailable'
    assert commands == [agy, grok, grok]
    gemini, grok_result = collector.status(path, now=stamp)['worker_observations']
    for row in (gemini, grok_result):
        assert row['observed_at'] == NOW.isoformat()
        assert row['last_attempt'] == stamp.isoformat()
        assert all(w['freshness'] == 'stale' for w in row['windows'])
    assert grok_result['reason'] == 'plan_read_failed'
    assert gemini['reason'] == 'executable_pin_unavailable'
    assert not list(tmp_path.glob('*-wal'))


def test_worker_failure_has_no_invented_windows_or_success_time(tmp_path, monkeypatch):
    monkeypatch.setattr(collector, '_utc_now', lambda: NOW)
    monkeypatch.setattr(wd_agy_capacity, 'read_usage_json', lambda _: (
        b'{"windows":[{"used_percent":10,"resets_at":"unknown"}]}', None))
    path = tmp_path / 'observer.sqlite'
    assert collector.poll_worker_usage(path, 'grok', str(tmp_path / 'grok.exe')) == 'plan_unreadable'
    row, = collector.status(path, now=NOW)['worker_observations']
    assert row['reason'] == 'plan_unreadable' and not row['windows']
    assert row['observed_at'] is None and row['received_at'] is None
    assert row['last_attempt'] == NOW.isoformat()


def test_scheduled_codex_pin_loss_immediately_invalidates_recent_observation(tmp_path, monkeypatch):
    path = tmp_path / 'observer.sqlite'
    poll_token = collector.reserve_poll(path, now=NOW)
    assert poll_token
    collector.save_observation(path, dict(provider='codex', observed_at=NOW.isoformat()))
    def forbidden(*args, **kwargs):
        pytest.fail('A failed executable pin must never launch a provider')
    monkeypatch.setattr(collector, 'MetadataClient', forbidden)
    cli = ['--provider', 'codex', '--scheduled', '--store', str(path)]
    for minute in (1, 2):
        attempt = NOW + timedelta(minutes=minute)
        monkeypatch.setattr(collector, 'utcnow', lambda: attempt.isoformat())
        assert collector.main(cli) == 2
        current = collector.status(path, now=attempt)
        assert current['collection']['codex']['last_attempt'] == attempt.isoformat()
        assert current['collection']['codex']['next_eligible_poll'] == (NOW + timedelta(minutes=5)).isoformat()
        assert current['collection']['codex']['last_success'] == NOW.isoformat()
        assert current['collection']['codex']['failure_reason'] == 'executable_pin_unavailable'
        assert current['observations'][0]['freshness'] == 'superseded_by_collection_failure'
    with pytest.raises(collector.InputError, match='superseded'):
        collector.save_observation(path, dict(provider='codex', observed_at=collector.utcnow()), poll_token=poll_token)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM observations').fetchone()[0] == 2


def test_isolated_worker_cli_round_trip(tmp_path):
    # A local executable fixture serves captured JSON for the exact usage argv.
    # Python on Windows takes the adjacent "usage" file as its fixture program.
    program = ("import sys\nassert sys.argv[1:] == ['--json']\n"
               "print(" + repr(FIXTURE.read_text(encoding='utf-8')) + ")\n")
    if os.name == 'nt':
        executable = sys.executable
        (tmp_path / 'usage').write_text(program, encoding='utf-8')
    else:
        script = tmp_path / 'agy.exe'
        script.write_text('#!' + sys.executable + '\nimport sys\nassert sys.argv.pop(1) == "usage"\n' + program)
        script.chmod(0o700)
        executable = str(script)
    base = [sys.executable, '-E', '-s', '-S', '-B', str(ROOT / 'tools/bridge_capacity_collector.py'),
            '--store', str(tmp_path / 'observer.sqlite')]
    capture = subprocess.run(base + ['--worker-usage', 'gemini', '--worker-executable', executable],
                             cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert capture.returncode == 0, (capture.stdout, capture.stderr)
    read = subprocess.run(base + ['--status'], cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert read.returncode == 0, read.stderr
    row, = json.loads(read.stdout)['worker_observations']
    assert row['lane'] == 'gemini-build-1' and row['execution_allowed'] is False
    assert sorted(w['remaining_percent'] for w in row['windows']) == [80.5679, 98.6335]
    assert 'Claude and GPT' not in read.stdout


_OBSERVER_CLOCK_SUBSTITUTIONS = (
    (
        '$script:cycleClock = [Diagnostics.Stopwatch]::StartNew()',
        '$script:cycleClock = [pscustomobject]@{Elapsed=[TimeSpan]::Zero}',
    ),
    (
        '$seconds = ([DateTime]::UtcNow - $started).TotalSeconds - $script:cycleClock.Elapsed.TotalSeconds',
        '$seconds = 0.0',
    ),
)


def _apply_deterministic_observer_clock(source: str) -> str:
    """Stub only elapsed-time reads on a test-private observer copy; leave costs and deadlines intact."""
    updated = source
    for old, new in _OBSERVER_CLOCK_SUBSTITUTIONS:
        assert updated.count(old) == 1, f'Expected exactly one occurrence of {old!r}'
        updated = updated.replace(old, new, 1)
        assert old not in updated and new in updated
    return updated


def _stage_deterministic_observer(tmp_path: Path) -> Path:
    source = (ROOT / 'ops/windows/reboot/Invoke-WdCapacityObserver.ps1').read_text(encoding='utf-8')
    runner = tmp_path / 'observer.ps1'
    runner.write_text(_apply_deterministic_observer_clock(source), encoding='utf-8')
    return runner


def test_stage_deterministic_observer_verifies_exact_clock_substitutions(tmp_path):
    original = (ROOT / 'ops/windows/reboot/Invoke-WdCapacityObserver.ps1').read_text(encoding='utf-8')
    runner = _stage_deterministic_observer(tmp_path)
    staged = runner.read_text(encoding='utf-8')
    orig_lines = original.splitlines()
    staged_lines = staged.splitlines()
    assert len(orig_lines) == len(staged_lines)
    changed = [(a, b) for a, b in zip(orig_lines, staged_lines) if a != b]
    assert len(changed) == len(_OBSERVER_CLOCK_SUBSTITUTIONS)
    with pytest.raises(AssertionError, match='Expected exactly one occurrence'):
        _apply_deterministic_observer_clock('# missing clock lines\n')


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows installed runner')
@pytest.mark.parametrize('case,expected_exit', [('recorded', 0), ('bad_pin', 0), ('store_failure', 2),
                                                ('codex_failure', 7), ('codex_pin_drift', 2)])
def test_installed_runner_keeps_pins_and_other_probes_independent(tmp_path, case, expected_exit):
    host = shutil.which('powershell')
    if not host:
        pytest.skip('PowerShell unavailable')
    python = Path(sys.executable)
    if 'WindowsApps' in str(python):
        python = Path(os.environ['LOCALAPPDATA']) / 'Programs/Python/Python313/python.exe'
    if not python.is_file():
        pytest.skip('native Python executable unavailable')
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    runner = _stage_deterministic_observer(tmp_path)
    files = {}
    for name in ('bridge_capacity_collector', 'bridge_capacity_advisor', 'wd_agy_capacity', 'wd_grok_capacity'):
        tool = tmp_path / 'tools' / (name + '.py')
        tool.parent.mkdir(exist_ok=True)
        source = (ROOT / 'tools' / (name + '.py')).read_text(encoding='utf-8')
        if name == 'bridge_capacity_collector':
            # Exercise real worker collection/storage and substitute only the Codex response.
            source = source.replace("    raise SystemExit(main())",
                                    "    if '--scheduled' in sys.argv and '--codex-executable' in sys.argv:\n"
                                    "        print(json.dumps({'provider': 'codex'}))\n"
                                    f"        sys.exit({7 if case == 'codex_failure' else 0})\n"
                                    "    raise SystemExit(main())")
        tool.write_text(source, encoding='utf-8')
        files[str(tool.relative_to(tmp_path))] = sha(tool)
    (tmp_path / 'usage').write_text("import sys\nassert sys.argv[1:] == ['--json']\nsys.exit(1)\n")
    store = (tmp_path / 'missing' if case == 'store_failure' else tmp_path) / 'observer.sqlite'
    manifest = dict(schema='wd.capacity-observer-install.v1', execution_mode='metadata_only',
                    store=str(store), files=files)
    for name in ('python', 'codex', 'grok', 'agy'):
        manifest[name] = str(python)
        manifest[name + '_sha256'] = sha(python)
    if case == 'bad_pin':
        manifest['agy_sha256'] = '0' * 64
    elif case == 'codex_pin_drift':
        manifest['codex_sha256'] = '0' * 64
    pin = tmp_path / 'manifest.json'
    pin.write_text(json.dumps(manifest), encoding='utf-8')
    proc = subprocess.run([host, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                           '-File', str(runner), '-ManifestPath', str(pin), '-ManifestSha256', sha(pin)],
                          cwd=tmp_path, capture_output=True, text=True, timeout=90)
    gemini, grok, codex = map(json.loads, proc.stdout.splitlines())
    if case == 'codex_pin_drift':
        assert codex['reason'] == 'collection_failed'
        snapshot = collector.status(store)
        assert snapshot['failed_providers'] == ['codex']
        assert snapshot['collection']['codex']['failure_reason'] == 'executable_pin_unavailable'
        assert snapshot['collection']['codex']['last_attempt'] == codex['observed_at']
        assert snapshot['collection']['codex']['next_eligible_poll'] is None
        assert snapshot['collection']['codex']['last_success'] is None
    else:
        assert codex == {'provider': 'codex'}
    if case == 'store_failure':
        assert gemini['state'] == grok['state'] == 'observation_store_unavailable'
    else:
        assert grok['state'] == 'plan_read_failed'
        assert gemini['state'] == ('executable_pin_unavailable' if case == 'bad_pin' else 'usage_nonzero_exit')
        for row in collector.status(store)['worker_observations']:
            assert row['last_attempt'] and not row['windows']
            assert row['reason'] == (gemini if row['provider'] == 'gemini' else grok)['state']
    assert proc.returncode == expected_exit, proc.stderr


def test_gemini_worker_usage_passes_expanded_timeout_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(collector, '_utc_now', lambda: NOW)
    agy = str(tmp_path / 'agy.exe')
    grok = str(tmp_path / 'grok.exe')
    seen: list[tuple[str, dict]] = []

    def spy_read(executable, **kwargs):
        seen.append((executable, kwargs))
        if executable == agy:
            return FIXTURE.read_bytes(), None
        return b'{"windows":[{"used_percent":10,"resets_at":"2026-12-07T12:05:00Z"}]}', None

    spy_read._accepts_timeout_seconds = True
    spy_read._accepts_nonzero_classifier = True
    spy_read._accepts_contain_children = True
    monkeypatch.setattr(wd_agy_capacity, 'read_usage_json', spy_read)

    assert 20.0 < collector.WORKER_USAGE_TIMEOUT_SECONDS['gemini'] <= wd_agy_capacity.MAX_TIMEOUT_SECONDS
    g_windows, g_reason, _ = collector.collect_worker_windows('gemini', agy)
    k_windows, k_reason, _ = collector.collect_worker_windows('grok', grok)
    assert g_reason is None and len(g_windows) == 2
    assert k_reason is None and len(k_windows) == 1
    assert seen[0] == (agy, {'timeout_seconds': 45.0, 'contain_children': True})
    assert seen[1][0] == grok and seen[1][1]['timeout_seconds'] == 20.0
    assert 'contain_children' not in seen[1][1]
    assert callable(seen[1][1]['classify_nonzero_exit'])


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows installed runner')
def test_installed_runner_preserves_staged_gemini_copy_across_source_update_and_detached_child(tmp_path):
    """End-to-end inert runner test: upstream update + detached mutating child leave staged copy intact."""
    host = shutil.which('powershell')
    if not host:
        pytest.skip('PowerShell unavailable')
    # The interpreter is copied below as the staged agy.exe; a venv launcher cannot run from a copy.
    python = Path(sys._base_executable)
    if 'WindowsApps' in str(python):
        python = Path(os.environ['LOCALAPPDATA']) / 'Programs/Python/Python313/python.exe'
    if not python.is_file():
        pytest.skip('native Python executable unavailable')

    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    runner = _stage_deterministic_observer(tmp_path)
    files = {}
    for name in ('bridge_capacity_collector', 'bridge_capacity_advisor', 'wd_agy_capacity', 'wd_grok_capacity'):
        tool = tmp_path / 'tools' / (name + '.py')
        tool.parent.mkdir(exist_ok=True)
        source = (ROOT / 'tools' / (name + '.py')).read_text(encoding='utf-8')
        if name == 'bridge_capacity_collector':
            source = source.replace(
                "    raise SystemExit(main())",
                "    if '--scheduled' in sys.argv and '--codex-executable' in sys.argv:\n"
                "        print(json.dumps({'provider': 'codex'}))\n"
                "        sys.exit(0)\n"
                "    raise SystemExit(main())",
            )
        tool.write_text(source, encoding='utf-8')
        files[str(tool.relative_to(tmp_path))] = sha(tool)

    provider_dir = tmp_path / 'provider-tools'
    provider_dir.mkdir()
    upstream_agy = tmp_path / 'upstream_agy.exe'
    staged_agy = provider_dir / 'agy.exe'
    staged_codex = provider_dir / 'codex.exe'
    shutil.copyfile(python, upstream_agy)
    shutil.copyfile(upstream_agy, staged_agy)
    shutil.copyfile(python, staged_codex)
    staged_sha = sha(staged_agy)
    staged_ino = os.stat(staged_agy).st_ino

    marker = tmp_path / 'detached_mutated.txt'
    gc_pid_file = tmp_path / 'detached_gc.pid'
    fixture_text = FIXTURE.read_text(encoding='utf-8')
    grandchild = (
        "import os, sys, time\n"
        "t, m, pf = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "with open(pf, 'w', encoding='utf-8') as f: f.write(str(os.getpid()))\n"
        "deadline = time.time() + 5.0\n"
        "while time.time() < deadline:\n"
        "    try:\n"
        "        os.rename(t, t + '.old')\n"
        "        with open(t, 'wb') as f: f.write(b'MUTATED_AFTER_DISPOSE')\n"
        "        with open(m, 'w', encoding='utf-8') as f: f.write('mutated')\n"
        "        break\n"
        "    except OSError:\n"
        "        time.sleep(0.02)\n"
    )
    (tmp_path / 'usage').write_text(
        "import os, subprocess, sys, time\n"
        "assert sys.argv[1:] == ['--json']\n"
        f"subprocess.Popen([{str(python)!r}, '-c', {grandchild!r}, {str(staged_agy)!r}, {str(marker)!r}, {str(gc_pid_file)!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=0x00000008 | 0x00000200)\n"
        "for _ in range(100):\n"
        f"    if os.path.exists({str(gc_pid_file)!r}): break\n"
        "    time.sleep(0.02)\n"
        f"sys.stdout.write({fixture_text!r})\n"
        "sys.stdout.flush()\n",
        encoding='utf-8',
    )

    store = tmp_path / 'observer.sqlite'
    manifest = dict(
        schema='wd.capacity-observer-install.v1',
        execution_mode='metadata_only',
        store=str(store),
        files=files,
        python=str(python),
        python_sha256=sha(python),
        codex=str(python),
        codex_sha256=sha(python),
        agy=str(upstream_agy),
        agy_sha256=staged_sha,
        provider_fallbacks={'agy': 'provider-tools\\agy.exe', 'codex': 'provider-tools\\codex.exe'},
    )
    pin = tmp_path / 'manifest.json'
    pin.write_text(json.dumps(manifest), encoding='utf-8')

    # Simulate an upstream vendor update of AppData\Local\agy\bin\agy.exe before the poll runs.
    upstream_agy.write_bytes(b'UPDATED_UPSTREAM_VENDOR_BINARY')
    assert sha(upstream_agy) != staged_sha

    env = dict(os.environ)
    env['PATH'] = str(python.parent) + os.pathsep + env.get('PATH', '')
    proc = subprocess.run(
        [host, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
         '-File', str(runner), '-ManifestPath', str(pin), '-ManifestSha256', sha(pin)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=90,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    gemini_out, codex_out = map(json.loads, proc.stdout.splitlines())
    assert gemini_out['state'] == 'observed'
    assert codex_out == {'provider': 'codex'}
    assert gc_pid_file.exists()

    time.sleep(0.3)
    assert staged_agy.exists()
    assert sha(staged_agy) == staged_sha
    assert os.stat(staged_agy).st_ino == staged_ino
    assert not marker.exists()
    assert not (provider_dir / 'agy.exe.old').exists()
    row, = collector.status(store)['worker_observations']
    assert row['provider'] == 'gemini' and row['reason'] is None
    assert sorted(w['remaining_percent'] for w in row['windows']) == [80.5679, 98.6335]


def test_isolated_slow_gemini_fixture_timeout_and_expanded_budget_recovery(tmp_path, monkeypatch):
    """Synthetic slow startup fixture reproduces usage_timeout under tight budget and recovery under expanded budget."""
    stamp = NOW
    monkeypatch.setattr(collector, '_utc_now', lambda: stamp)
    fixture_text = FIXTURE.read_text(encoding='utf-8')
    delay_file = tmp_path / 'delay.txt'
    slow_program = (
        "import sys, time\n"
        "assert sys.argv[1:] == ['--json']\n"
        f"with open({str(delay_file)!r}, encoding='utf-8') as _f:\n"
        "    _delay = float(_f.read().strip())\n"
        "if _delay > 0:\n"
        "    time.sleep(_delay)\n"
        f"print({fixture_text!r})\n"
    )
    if os.name == 'nt':
        executable = sys.executable
        (tmp_path / 'usage').write_text(slow_program, encoding='utf-8')
    else:
        script = tmp_path / 'agy.exe'
        script.write_text('#!' + sys.executable + '\nimport sys\nassert sys.argv.pop(1) == "usage"\n' + slow_program)
        script.chmod(0o700)
        executable = str(script)

    monkeypatch.chdir(tmp_path)
    store = tmp_path / 'observer.sqlite'
    production_timeout = collector.WORKER_USAGE_TIMEOUT_SECONDS['gemini']

    # 1. Seed a prior fresh receipt with 0s child delay and production timeout (host-speed independent).
    delay_file.write_text('0', encoding='utf-8')
    assert collector.poll_worker_usage(store, 'gemini', executable) == 'observed'
    prior_obs = collector.status(store, now=stamp)['worker_observations'][0]['observed_at']

    # 2. Hit tight budget against an actually blocked child -> real usage_timeout preserving prior receipt as stale.
    stamp += timedelta(minutes=5)
    delay_file.write_text('30', encoding='utf-8')
    monkeypatch.setitem(collector.WORKER_USAGE_TIMEOUT_SECONDS, 'gemini', 0.15)
    assert collector.poll_worker_usage(store, 'gemini', executable) == 'usage_timeout'
    timed_out = collector.status(store, now=stamp)['worker_observations'][0]
    assert timed_out['reason'] == 'usage_timeout'
    assert timed_out['observed_at'] == prior_obs
    assert all(w['freshness'] == 'stale' and w['reason'] == 'usage_timeout' for w in timed_out['windows'])

    # 3. Next due poll under real production budget recovers fresh windows from a slow child without touching live CLI.
    stamp += timedelta(minutes=5)
    delay_file.write_text('0.35', encoding='utf-8')
    monkeypatch.setitem(collector.WORKER_USAGE_TIMEOUT_SECONDS, 'gemini', production_timeout)
    assert collector.poll_worker_usage(store, 'gemini', executable) == 'observed'
    recovered = collector.status(store, now=stamp)['worker_observations'][0]
    assert recovered['reason'] is None
    assert recovered['observed_at'] == stamp.isoformat()
    assert sorted(w['remaining_percent'] for w in recovered['windows']) == [80.5679, 98.6335]
    assert all(w['freshness'] == 'fresh' for w in recovered['windows'])
