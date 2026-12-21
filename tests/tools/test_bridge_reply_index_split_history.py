"""Reply index over a split bridge history: verified sealed part plus active rows.

Regression: after one cold cut Read-BridgeReplyIndex read the active file only. A request in the sealed part
vanished from Get-BridgeRequestInventory, and Get-BridgeReplySnapshot reported its reply as an absent request,
with or without a derived cache and with the history pin set.

The index now decides the history mode by the same rule as tools/check_bridge_changes_requested.py (marker
token equals the independent pin), verifies sealed plus retained bytes against the token digest on every query,
and places the sealed request and reply rows before the active rows. Any doubt throws; it never falls back to
the active rows alone. An ordinary single-file log is read as before.

Every case runs on Windows PowerShell 5.1 and PowerShell 7; a host is skipped only when it is not installed.
Rows are synthetic and live under pytest's temporary directories only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from test_wd_reboot_bundle import ROOT, WINDOWS_POWERSHELL

BIN = ROOT / '.agent-bridge' / 'bin'
PWSH = shutil.which('pwsh')
HOSTS = [
    pytest.param(WINDOWS_POWERSHELL, id='powershell',
                 marks=pytest.mark.skipif(WINDOWS_POWERSHELL is None, reason='Windows PowerShell 5.1 is not installed')),
    pytest.param(PWSH, id='pwsh', marks=pytest.mark.skipif(PWSH is None, reason='PowerShell 7 (pwsh) is not installed')),
]
PIN = 'WD_BRIDGE_EXPECTED_HISTORY'
LEAD, WORKER, RID = 'codex-lead-1', 'codex-tools-1', 'synthetic-split-index'
REFUSED = 'cannot be inferred'

QUESTION = dict(ts_utc='2026-09-18T07:30:01Z', agent=LEAD, agent_uuid='lead-uuid', session_id='lead-session',
                run_id='lead-run', to=WORKER, type='wake_request', status='request', task_id='fixture/request',
                message='test only', request_id=RID, request_digest='test-only',
                payload=dict(nonce='v2', expected_responders={
                    WORKER: dict(agent_uuid='tools-uuid', session_id='tools-session', run_id='tools-run')}))
REPLY = dict(ts_utc='2026-09-18T07:30:02Z', agent=WORKER, agent_uuid='tools-uuid', session_id='tools-session',
             run_id='tools-run', to=LEAD, type='message', status='answered', task_id='fixture/request',
             payload=dict(nonce='v2', request_ts_utc=QUESTION['ts_utc']), in_reply_to_request_id=RID,
             in_reply_to_request_digest='test-only',
             in_reply_to_requester={key: QUESTION[key] for key in ('agent', 'agent_uuid', 'session_id', 'run_id')})
CORRECTION = dict(REPLY, ts_utc='2026-09-18T07:30:09Z', message='correction')
NOISE = dict(type='message', agent='noise', status='complete', task_id='fixture/other')


def row(obj: dict) -> bytes:
    return (json.dumps(obj) + '\n').encode()


class Log:
    """One runtime root. split() seals a prefix exactly as the cold cut does."""

    def __init__(self, root: Path, data: bytes):
        self.root, self.shared = root, root / 'shared'
        self.shared.mkdir(parents=True)
        self.active = self.shared / 'events.jsonl'
        self.active.write_bytes(data)
        self.pin: str | None = None
        self.archive: Path | None = None

    def split(self, cut: int, *, digest: str | None = None) -> 'Log':
        original = self.active.read_bytes()
        assert 0 < cut < len(original) and original[cut - 1] == 10
        digest = digest or hashlib.sha256(original).hexdigest()
        token = f'wd-history-v1-{cut}-{len(original)}-{digest}'
        (self.shared / 'archive').mkdir(exist_ok=True)
        self.archive = self.shared / 'archive' / f'{digest}.jsonl'
        self.archive.write_bytes(original[:cut])
        self.active.write_bytes(original[cut:])
        self.marker.write_text(json.dumps(dict(generation=token)), encoding='utf-8')
        self.pin = token
        return self

    @property
    def marker(self) -> Path:
        return self.shared / 'events.generation.json'

    def append(self, data: bytes) -> None:
        with self.active.open('ab') as stream:
            stream.write(data)

    def caches(self) -> list[Path]:
        return sorted((self.shared / 'cache').glob('reply-index.*.json'))

    def run(self, host: str, name: str, *args: str) -> subprocess.CompletedProcess:
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(('WD_', 'AGENT_BRIDGE_', 'CLAUDE_CODE_', 'GIT_', 'PSModulePath'))}
        env['AGENT_BRIDGE_RUNTIME_ROOT'] = str(self.root)
        if self.pin is not None:
            env[PIN] = self.pin
        return subprocess.run([host, '-NoProfile', '-NonInteractive', '-File', str(BIN / f'{name}.ps1'), *args],
                              capture_output=True, env=env, timeout=120)

    def view(self, host: str, *extra: str) -> tuple:
        """(request count, state, reply rows of the exact request) or the refusal text."""
        inventory = self.run(host, 'Get-BridgeRequestInventory', '-Agent', LEAD, *extra)
        snapshot = self.run(host, 'Get-BridgeReplySnapshot', '-Requester', LEAD, '-RequestId', RID, *extra)
        if inventory.returncode or snapshot.returncode:
            return ('refused', (inventory.stderr + snapshot.stderr).decode(errors='replace'))
        result = json.loads(snapshot.stdout)['results'][0]
        return (json.loads(inventory.stdout)['request_count'], result['state'], json.dumps(result, sort_keys=True))


def refused(view: tuple) -> bool:
    if view[0] != 'refused':
        return False
    # pwsh on Linux wraps a single error across coloured, pipe-prefixed lines.
    plain = re.sub(r'\x1b\[[0-9;]*m', '', view[1])
    message = re.sub(r'\r?\n[ \t]*\|[ \t]*', ' ', plain)
    return REFUSED in message and 'Exact request is absent' not in message


def test_wrapped_refusal_preserves_reason_and_excludes_absent_request():
    wrap = '\x1b[0m\n\x1b[36;1m     | \x1b[31;1m'
    failure = 'pending/answered cannot be' + wrap + 'inferred'
    assert refused(('refused', failure))
    assert not refused(('refused', 'unrelated error'))
    assert not refused(('refused', failure + '\nExact request is' + wrap + 'absent'))
    assert not refused((1, 'answered', failure))


@pytest.mark.parametrize('host', HOSTS)
def test_split_equals_full_cold_warm_and_without_cache(tmp_path, host):
    data = row(QUESTION) + row(NOISE) + row(REPLY)
    full = Log(tmp_path / 'full', data)
    expected = full.view(host)
    assert expected[:2] == (1, 'answered')
    split = Log(tmp_path / 'split', data).split(len(row(QUESTION)))
    assert split.view(host, '-NoCache') == expected
    assert not split.caches()
    assert split.view(host) == expected          # cold: derives the cache
    assert split.caches()
    assert split.view(host) == expected          # warm: sealed rows come from the cache
    for cache in split.caches():                 # damaged cache: rebuilt with the sealed rows
        cache.write_text('{"schema":"damaged"}', encoding='utf-8')
    assert split.view(host) == expected
    for cache in split.caches():                 # deleted cache
        cache.unlink()
    assert split.view(host) == expected


@pytest.mark.parametrize('host', HOSTS)
def test_late_answer_and_correction_after_the_cut(tmp_path, host):
    before = row(QUESTION) + row(NOISE)
    full = Log(tmp_path / 'full', before)
    split = Log(tmp_path / 'split', before).split(len(row(QUESTION)))
    pending = full.view(host)
    assert pending[0] == 1 and pending[1] != 'answered'
    assert split.view(host) == pending           # warm cache exists from here on
    for extra in (row(REPLY), row(NOISE) + row(CORRECTION)):
        full.append(extra)
        split.append(extra)
        expected = full.view(host)
        assert expected[:2] == (1, 'answered')
        assert split.view(host) == expected
        assert split.view(host, '-NoCache') == expected


@pytest.mark.parametrize('host', HOSTS)
def test_correction_when_request_and_first_reply_are_sealed(tmp_path, host):
    data = row(QUESTION) + row(REPLY) + row(NOISE) + row(CORRECTION)
    expected = Log(tmp_path / 'full', data).view(host)
    assert expected[:2] == (1, 'answered')
    split = Log(tmp_path / 'split', data).split(len(row(QUESTION) + row(REPLY)))
    assert split.view(host, '-NoCache') == expected
    assert split.view(host) == expected
    assert split.view(host) == expected


@pytest.mark.parametrize('host', HOSTS)
def test_cache_from_before_the_cut_is_not_reused(tmp_path, host):
    data = row(QUESTION) + row(NOISE) + row(REPLY)
    log = Log(tmp_path / 'log', data)
    expected = log.view(host)
    assert log.caches()
    log.split(len(row(QUESTION)))
    assert log.view(host) == expected
    assert log.view(host) == expected


def _archive_missing(log: Log) -> None:
    log.archive.unlink()


def _archive_changed(log: Log) -> None:
    raw = bytearray(log.archive.read_bytes())
    raw[5] ^= 1
    log.archive.write_bytes(bytes(raw))


def _archive_short(log: Log) -> None:
    log.archive.write_bytes(log.archive.read_bytes()[:-1])


def _retained_changed(log: Log) -> None:
    raw = bytearray(log.active.read_bytes())
    raw[5] ^= 1
    log.active.write_bytes(bytes(raw))


def _pin_missing(log: Log) -> None:
    log.pin = None


def _pin_other(log: Log) -> None:
    log.pin = log.pin[:-1] + ('0' if log.pin[-1] != '0' else '1')


def _marker_missing_with_pin(log: Log) -> None:
    log.marker.unlink()


def _marker_and_pin_missing(log: Log) -> None:
    log.marker.unlink()
    log.pin = None


def _marker_other_cut(log: Log) -> None:
    parts = log.pin.split('-')
    parts[3] = str(int(parts[3]) - 1)
    log.marker.write_text(json.dumps(dict(generation='-'.join(parts))), encoding='utf-8')


def _digest_upper_case(log: Log) -> None:
    head, digest = log.pin.rsplit('-', 1)
    log.pin = head + '-' + digest.upper()
    log.marker.write_text(json.dumps(dict(generation=log.pin)), encoding='utf-8')


FAULTS = [_archive_missing, _archive_changed, _archive_short, _retained_changed, _pin_missing, _pin_other,
          _marker_missing_with_pin, _marker_and_pin_missing, _marker_other_cut, _digest_upper_case]


@pytest.mark.parametrize('fault', FAULTS, ids=lambda fault: fault.__name__.lstrip('_'))
@pytest.mark.parametrize('host', HOSTS)
def test_missing_or_corrupt_part_refuses(tmp_path, host, fault):
    data = row(QUESTION) + row(NOISE) + row(REPLY)
    log = Log(tmp_path / 'log', data).split(len(row(QUESTION)))
    assert log.view(host)[:2] == (1, 'answered')  # a warm cache must not rescue a broken history
    fault(log)
    assert refused(log.view(host)), log.view(host)
    assert refused(log.view(host, '-NoCache')), log.view(host, '-NoCache')


@pytest.mark.parametrize('host', HOSTS)
@pytest.mark.parametrize('extra', [(), ('-NoCache',)], ids=['cold', 'no_cache'])
def test_retained_change_after_initial_verification_refuses(tmp_path, host, extra):
    log = Log(tmp_path / 'log', row(QUESTION) + row(REPLY)).split(len(row(QUESTION)))
    # Place a same-length change exactly between the history check and the
    # first active snapshot hash, without relying on process scheduling.
    probe = tmp_path / 'probe.ps1'
    probe.write_text(r"""param([switch]$NoCache)
$ErrorActionPreference = 'Stop'
. (Join-Path $env:FIXTURE_BIN 'BridgeReplyIndex.ps1')
$original = ${function:Assert-BridgeReplyHistoryDigest}
$script:changed = $false
function Assert-BridgeReplyHistoryDigest {
    param($History, $Archive)
    & $original $History $Archive
    if (!$script:changed) {
        $script:changed = $true
        [IO.File]::Copy($env:FIXTURE_REPLACEMENT, $History.active, $true)
    }
}
$shared = Join-Path $env:AGENT_BRIDGE_RUNTIME_ROOT 'shared'
Read-BridgeReplyIndex -Path (Join-Path $shared 'events.jsonl') -CachePath (Join-Path $shared 'cache/reply-index.json') -NoCache:$NoCache
""", encoding='utf-8')
    replacement = tmp_path / 'replacement.jsonl'
    replacement.write_bytes(row(dict(REPLY, status='modified')))
    assert replacement.stat().st_size == log.active.stat().st_size
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('WD_', 'AGENT_BRIDGE_', 'CLAUDE_CODE_', 'GIT_', 'PSModulePath'))}
    env.update(AGENT_BRIDGE_RUNTIME_ROOT=str(log.root), FIXTURE_BIN=str(BIN),
               FIXTURE_REPLACEMENT=str(replacement))
    env[PIN] = log.pin
    run = subprocess.run([host, '-NoProfile', '-NonInteractive', '-File', str(probe), *extra],
                         capture_output=True, env=env, timeout=120)
    assert log.active.read_bytes() == replacement.read_bytes()
    assert run.returncode != 0 and b'Reply history digest differs' in run.stderr, run.stderr
    assert not log.caches()


@pytest.mark.parametrize('host', HOSTS)
def test_ordinary_log_is_unchanged(tmp_path, host):
    data = row(QUESTION) + row(NOISE) + row(REPLY)
    plain = Log(tmp_path / 'plain', data)
    expected = plain.view(host)
    assert expected[:2] == (1, 'answered')
    # An archive folder with files of another name form is not a sealed part.
    other = Log(tmp_path / 'other', data)
    (other.shared / 'archive').mkdir()
    (other.shared / 'archive' / 'events-20260918.jsonl').write_bytes(row(NOISE))
    assert other.view(host) == expected
    assert other.view(host) == expected
    assert other.view(host, '-NoCache') == expected


def _known_pair():
    import base64

    source = (BIN / 'Test-BridgeSpoolReplaySmoke.ps1').read_text(encoding='utf-8-sig')
    block = source.split("$bareCrPhysicalBase64 = @'", 1)[1].split("'@", 1)[0]
    pair = base64.b64decode(block).rstrip(b'\r\n')
    assert hashlib.sha256(pair).hexdigest() == '53f863ac93dd977504346feddc382ccd65bafceb4aeaad2bba1765712190a0d3'
    return pair


@pytest.mark.parametrize('host', HOSTS)
def test_sealed_reply_index_recognizes_exact_historical_pair(tmp_path, host):
    prefix = row(QUESTION) + _known_pair() + b'\r\n' + row(NOISE)
    log = Log(tmp_path, prefix + row(REPLY)).split(len(prefix))
    cold = log.view(host)
    assert cold[:2] == (1, 'answered'), cold
    assert log.caches()
    for cache in log.caches():
        envelope = json.loads(cache.read_bytes())
        stamp = json.loads(envelope['content'])['parser_stamp']
        assert stamp.endswith(':sealed-pair-v1:history:' + log.pin)
    assert log.view(host) == cold
    assert log.view(host, '-NoCache') == cold


@pytest.mark.parametrize('host', HOSTS)
def test_changed_historical_pair_refuses_even_with_matching_archive_pin(tmp_path, host):
    changed = _known_pair().replace(b'attention', b'attentioN', 1)
    assert changed != _known_pair()
    prefix = row(QUESTION) + changed + b'\n' + row(NOISE)
    log = Log(tmp_path, prefix + row(REPLY)).split(len(prefix))
    assert refused(log.view(host, '-NoCache'))


@pytest.mark.parametrize('host', HOSTS)
def test_cr_whitespace_inside_one_object_is_ordinary_json(tmp_path, host):
    prefix = row(QUESTION) + b'{"n":\r1}\n'
    data = prefix + row(REPLY)
    expected = Log(tmp_path / 'plain', data).view(host)
    assert expected[:2] == (1, 'answered')
    log = Log(tmp_path / 'split', data).split(len(prefix))
    for extra in ((), (), ('-NoCache',)):
        assert log.view(host, *extra) == expected
