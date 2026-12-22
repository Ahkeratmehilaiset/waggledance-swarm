"""History owner opt-in of the manual Mind owner launcher; synthetic only.

No bundle, worker, child process or Mind code runs here. The launcher is
dot-sourced with its pinned-file reader and its process object replaced, so
each test sees exactly what the launcher would read, refuse and hand over.

Contract under test (agreed with the runtime owner):
* -EnableHistoryOwner and -OwnerHistorySha256 come together or not at all;
* the digest must be the manifest's own pin of wd-mind-owner-history.json and
  the grant must be the v1 form for this policy and for the history this
  bundle pins (manifest pin of wd-mind-history-prefix.json, not the policy
  approval descriptor, which is bound separately);
* the child gets WD_MIND_OWNER_HISTORY_SHA256 only then, never by inheritance,
  and its command line is the same with and without the opt-in;
* the one bound line counts only for this grant and manifest, only while
  STARTING, only once; anything else of that kind invalidates the stream;
* a missing bound line means never bound; nothing is ever reported as ready;
* every status frame carries index_refresh OWNER_IDLE when the start handed
  over a grant and NOT_SCHEDULED when it did not; the other value, in any
  state, invalidates the stream, and the status object names the same value;
* the one exact wd.mind-history-owner-hold.v1 line (OWNER_REBIND_REQUIRED) counts
  only in a granted session, after the bound line, while HOLD, and once; the
  status object shows it as HistoryOwnerHoldReason and as null in all other cases.
"""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

HELPER = Path(__file__).resolve().parents[2] / 'ops/windows/reboot/Start-WdMindManualOwner.ps1'
MANIFEST, POLICY, APPROVAL, PYTHON, DESCRIPTOR, GRANT, OTHER, HISTORY = (c * 64 for c in 'abcd1e97')
ENV = 'WD_MIND_OWNER_HISTORY_SHA256'

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows PowerShell launcher')
windows_shells = pytest.mark.parametrize('shell', [
    str(Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'),
    pytest.param(shutil.which('pwsh'), marks=pytest.mark.skipif(shutil.which('pwsh') is None,
                                                                reason='PowerShell 7 unavailable')),
], ids=['powershell51', 'pwsh7'])


def _helper(tmp_path, mutate=None):
    if mutate is None:
        return HELPER
    text = HELPER.read_text(encoding='utf-8-sig')
    old, new = mutate
    assert text.count(old) == 1, old
    path = tmp_path / 'Start-WdMindManualOwner.ps1'
    path.write_text(text.replace(old, new), encoding='utf-8')
    return path


def _run(shell, script):
    from wd_mind_owned_compat import run_owned
    encoded = base64.b64encode(script.encode('utf-16le')).decode()
    proc = run_owned([shell, '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                     text=True, encoding='utf-8', timeout=60,
                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.lstrip('\ufeff'))


# --- the wire ----------------------------------------------------------------

def _status(state, manifest=MANIFEST, refresh='OWNER_IDLE'):
    # Most cases here are granted sessions, whose frames carry OWNER_IDLE.
    return json.dumps({'schema': 'wd.mind-local-owner-status.v1', 'state': state,
                       'manifest_sha256': manifest, 'authority': 'none', 'caller_authentication': 'UNKNOWN',
                       'source_authentication': 'UNKNOWN', 'index_refresh': refresh},
                      sort_keys=True, separators=(',', ':'))


def _bound(grant=GRANT, manifest=MANIFEST):
    return ('{"authority":"none","grant_sha256":"' + grant + '","manifest_sha256":"' + manifest +
            '","schema":"wd.mind-history-owner-bound.v1"}')


def _wire(shell, helper, lines, *, grant=GRANT, stopping=False, exited=False):
    wire = ''.join(line + '\n' for line in lines).encode('ascii')
    quoted = str(helper).replace("'", "''")
    script = f"""
$ErrorActionPreference='Stop'
. '{quoted}'
$bytes=[Convert]::FromBase64String('{base64.b64encode(wire).decode()}')
$process=[pscustomobject]@{{StandardOutput=[pscustomobject]@{{BaseStream=(New-Object IO.MemoryStream)}};HasExited=${str(exited).lower()};ExitCode=0}}
$record=@{{OutRead=[Threading.Tasks.Task]::FromResult($bytes.Length);ErrRead=$null;OutBuffer=$bytes;
 Line=(New-Object IO.MemoryStream);Manifest='{MANIFEST}';ReportedState='';State='HOLD';Process=$process;
 Stopping=${str(stopping).lower()};Invalid=$false;OutDone=$false;ErrDone=$false;CloseDiagnostic=$null;
 HistoryOwnerGrant='{grant}';HistoryOwnerBound=$false;HistoryOwnerHoldReason=$null}}
$global:WdMindManualOwnerRecords=@{{('f'*32)=$record}}
$owner=[pscustomobject]@{{Token=('f'*32)}}
$binding=Get-WdMindManualOwnerHistoryBinding -Owner $owner
$status=Get-WdMindManualOwnerStatus -Owner $owner
@{{bound=$binding.child_stated_bound;requested=$binding.requested;authority=$binding.authority;
  schema=$binding.schema;grant=$binding.grant_sha256;raw=$record.HistoryOwnerBound;invalid=$record.Invalid;
  state=$status.state;refresh=$status.index_refresh;hold=$status.HistoryOwnerHoldReason;keys=(@($status.PSObject.Properties|ForEach-Object{{$_.Name}}) -join ',')}} | ConvertTo-Json -Compress
"""
    return _run(shell, script)


@windows_shells
def test_bound_line_after_starting_is_recorded_once(shell, tmp_path):
    result = _wire(shell, HELPER, [_status('STARTING'), _bound()])
    assert result == {'bound': True, 'requested': True, 'authority': 'none', 'grant': GRANT, 'raw': True,
                      'schema': 'wd.mind-manual-owner-history-binding.v1', 'invalid': False,
                      'state': 'STARTING', 'refresh': 'OWNER_IDLE', 'hold': None,
                      'keys': 'schema,state,authority,caller_authentication,index_refresh,HistoryOwnerHoldReason'}


@windows_shells
def test_missing_bound_line_means_never_bound(shell):
    result = _wire(shell, HELPER, [_status('STARTING')])
    assert (result['bound'], result['requested'], result['invalid'], result['state']) == (
        False, True, False, 'STARTING')


@pytest.mark.parametrize('lines', [
    [_bound()],                                                  # before STARTING
    [_bound(), _status('STARTING')],                             # reordered
    [_status('STARTING'), _bound(), _bound()],                   # duplicate
    [_status('STARTING'), _bound(grant=OTHER)],                  # another grant
    [_status('STARTING'), _bound(manifest=OTHER)],               # another manifest
    [_status('STARTING'), _bound(grant=GRANT.upper())],          # not the exact bytes
    [_status('STARTING'), _bound().replace('"authority":"none"', '"authority":"owner"')],
    [_status('STARTING'), _bound()[:-1] + ',"state":"READY"}'],  # extra field
    [_status('STARTING'), '{"schema":"wd.mind-history-owner-bound.v1"}'],
    [_status('STARTING'), _bound().replace('bound.v1', 'bound.v2')],
    [_status('STARTING'), _status('HOLD'), _bound()],            # no longer STARTING
    [_status('STARTING'), _status('READY'), _bound()],
    [_status('STARTING'), _status('STOPPED'), _bound()],
], ids=['before', 'reordered', 'duplicate', 'grant', 'manifest', 'case', 'authority', 'extra', 'bare',
        'version', 'after_hold', 'after_ready', 'after_stopped'])
@windows_shells
def test_any_other_bound_line_invalidates_and_is_never_bound(lines, shell):
    result = _wire(shell, HELPER, lines)
    assert (result['bound'], result['raw'], result['invalid'], result['state']) == (False, False, True, 'HOLD')


@windows_shells
def test_bound_line_without_the_opt_in_is_refused(shell):
    result = _wire(shell, HELPER, [_status('STARTING', refresh='NOT_SCHEDULED'), _bound()], grant='')
    assert (result['bound'], result['requested'], result['grant'], result['invalid']) == (False, False, '', True)


@windows_shells
def test_bound_line_while_stopping_is_refused(shell):
    result = _wire(shell, HELPER, [_status('STARTING'), _bound()], stopping=True)
    assert (result['bound'], result['invalid']) == (False, True)


@pytest.mark.parametrize('later', ['HOLD', 'READY', 'STOPPED'])
@windows_shells
def test_a_later_state_withdraws_the_statement_and_never_reads_ready(later, shell):
    result = _wire(shell, HELPER, [_status('STARTING'), _bound(), _status(later)])
    assert (result['bound'], result['invalid'], result['state']) == (False, False, 'HOLD')


@windows_shells
def test_exit_withdraws_the_statement(shell):
    result = _wire(shell, HELPER, [_status('STARTING'), _bound()], exited=True)
    assert result['bound'] is False and result['state'] in ('HOLD', 'FAILED')


# --- preflight and start -----------------------------------------------------

def _grant(**changes):
    grant = {'schema': 'wd.mind-owner-history.v1', 'identifier_policy_sha256': POLICY,
             'descriptor_sha256': HISTORY, 'refresh': 'same_generation_append_only'}
    for key, value in changes.items():
        if value is None:
            grant.pop(key, None)
        else:
            grant[key] = value
    return json.dumps(grant, sort_keys=True, separators=(',', ':'))


def _start(shell, helper, options, *, grant_text=None, manifest_grant=GRANT, fail_grant_read=0,
           diagnostics=False, manifest_history=HISTORY):
    grant_text = _grant() if grant_text is None else grant_text
    files = {'wd-mind-identifier-policy-approval.json': DESCRIPTOR, 'Invoke-WdBridgePython.ps1': 'a' * 64,
             'Start-WdMindManualOwner.ps1': 'a' * 64, 'tools-bootstrap/tools/wd_mind_runtime_child.py': 'a' * 64}
    if manifest_grant is not None:
        files['wd-mind-owner-history.json'] = manifest_grant
    if manifest_history is not None:
        files['wd-mind-history-prefix.json'] = manifest_history
    manifest = json.dumps({'schema_version': 1, 'files': files}, separators=(',', ':'))
    descriptor = ('{"approval_reference_sha256":"' + APPROVAL + '","identifier_policy_sha256":"' + POLICY +
                  '","schema":"wd.mind-identifier-policy-approval.v1"}')
    b64 = lambda text: base64.b64encode(text.encode('utf-8')).decode()
    quoted = str(helper).replace("'", "''")
    script = f"""
$ErrorActionPreference='Stop'
$env:{ENV}='{OTHER}'
. '{quoted}'
$global:Reads=@(); $global:GrantReads=0; $global:Started=$null
function Read-WdMindManualPinnedBytes {{
    param([string]$Path,[string]$Sha256,[int]$MaxBytes)
    $name=[IO.Path]::GetFileName($Path)
    $global:Reads+=@($name+':'+$Sha256)
    if ($name -ceq 'deployment-manifest.json') {{ return ,[Convert]::FromBase64String('{b64(manifest)}') }}
    if ($name -ceq 'wd-mind-identifier-policy-approval.json') {{ return ,[Convert]::FromBase64String('{b64(descriptor)}') }}
    if ($name -ceq 'wd-mind-owner-history.json') {{
        $global:GrantReads++
        if ($global:GrantReads -eq {fail_grant_read}) {{ throw 'synthetic-private-grant-changed' }}
        return ,[Convert]::FromBase64String('{b64(grant_text)}')
    }}
    if ($name -ceq 'Start-WdMindManualOwner.ps1') {{ return ,[Text.Encoding]::UTF8.GetBytes($script:WdMindManualOwnerHelperText) }}
    return ,[byte[]](1)
}}
function New-Object {{
    if ($args[0] -ceq 'Diagnostics.Process') {{
        $fake=[pscustomobject]@{{StartInfo=$null}}
        $fake | Add-Member -MemberType ScriptMethod -Name Start -Value {{ $global:Started=$this.StartInfo; return $false }}
        return $fake
    }}
    Microsoft.PowerShell.Utility\\New-Object @args
}}
$message=''; $h=$null
try {{
    $h=Start-WdMindManualOwner -Enabled -BundleRoot 'C:\\synthetic' -ExpectedManifestHash '{MANIFEST}' `
        -OperatorPolicyPath 'C:\\synthetic\\policy.json' -OperatorPolicySha256 '{POLICY}' `
        -OperatorApprovalReferenceSha256 '{APPROVAL}' -BridgePythonPath 'C:\\synthetic\\python.exe' `
        -BridgePythonSha256 '{PYTHON}' {'-IncludeStartupDiagnostics' if diagnostics else ''} {options}
}} catch {{ $message=[string]$_.Exception.Message }}
$child=$null; $command=''; $names=@()
if ($null -ne $global:Started) {{
    $names=@($global:Started.EnvironmentVariables.Keys|ForEach-Object{{[string]$_}}|Sort-Object)
    if ($global:Started.EnvironmentVariables.ContainsKey('{ENV}')) {{ $child=[string]$global:Started.EnvironmentVariables['{ENV}'] }}
    $command=[Text.Encoding]::Unicode.GetString([Convert]::FromBase64String(($global:Started.Arguments -split ' ')[-1]))
}}
$recordGrant=$null
if ($null -ne $h) {{ $recordGrant=[string]$global:WdMindManualOwnerRecords[[string]$h.Token].HistoryOwnerGrant }}
@{{message=$message;started=($null -ne $global:Started);child=$child;command=$command;names=($names -join ',');
  reads=$global:Reads.Count;grantReads=$global:GrantReads;recordGrant=$recordGrant;parent=$env:{ENV}}} | ConvertTo-Json -Compress
"""
    return _run(shell, script)


BOTH = f"-EnableHistoryOwner -OwnerHistorySha256 '{GRANT}'"


@windows_shells
def test_without_the_opt_in_the_child_never_sees_an_inherited_digest(shell):
    result = _start(shell, HELPER, '')
    assert result['message'] == '' and result['started'] is True
    assert result['parent'] == OTHER  # the launcher's own session did carry one
    assert result['child'] is None and ENV.upper() not in result['names'].upper()
    assert result['grantReads'] == 0 and result['recordGrant'] == ''
    assert 'tools/wd_mind_runtime_child.py -VerifyPackage --mind-local-candidate-owner --policy-path ' in result['command']


@windows_shells
def test_opt_in_hands_over_exactly_the_checked_digest_and_the_same_command(shell):
    plain = _start(shell, HELPER, '')
    result = _start(shell, HELPER, BOTH)
    assert result['message'] == '' and result['started'] is True
    assert result['child'] == GRANT and result['recordGrant'] == GRANT
    assert result['command'] == plain['command'], 'the child path and arguments must not change'
    assert 'history' not in result['command'].lower()
    assert result['grantReads'] == 2  # once to check, once more before the start
    extra = set(result['names'].split(',')) - set(plain['names'].split(','))
    assert extra == {ENV}


@pytest.mark.parametrize('options', [
    '-EnableHistoryOwner',
    f"-OwnerHistorySha256 '{GRANT}'",
    "-OwnerHistorySha256 ''",
    "-EnableHistoryOwner -OwnerHistorySha256 ''",
    f"-EnableHistoryOwner -OwnerHistorySha256 '{GRANT.upper()}'",
    f"-EnableHistoryOwner -OwnerHistorySha256 '{GRANT[:-1]}'",
    f"-EnableHistoryOwner -OwnerHistorySha256 '{GRANT}0'",
    f"-EnableHistoryOwner -OwnerHistorySha256 ' {GRANT}'",
    "-EnableHistoryOwner -OwnerHistorySha256 'wd-history-v1-5-10-" + 'e' * 64 + "'",
], ids=['switch_only', 'digest_only', 'empty_only', 'empty', 'upper', 'short', 'long', 'space', 'token'])
@windows_shells
def test_both_or_neither_is_refused_before_anything_is_read(options, shell):
    result = _start(shell, HELPER, options)
    assert result['message'] == 'mind_manual_history_owner_option'
    assert result['started'] is False and result['reads'] == 0


@pytest.mark.parametrize('case', [
    {'manifest_grant': None},                       # the manifest does not pin a grant
    {'manifest_grant': OTHER},                      # the digest is not the manifest's pin
    {'grant_text': _grant(schema='wd.mind-owner-history.v2')},   # a later form: not implemented
    {'grant_text': _grant(schema='wd.mind-owner-history')},
    {'grant_text': _grant(refresh='any')},
    {'grant_text': _grant(identifier_policy_sha256=OTHER)},
    {'grant_text': _grant(descriptor_sha256=OTHER)},       # another history, same policy
    {'grant_text': _grant(descriptor_sha256=DESCRIPTOR)},  # the policy approval pin is not the history
    {'manifest_history': OTHER},                           # the bundle pins another history
    {'manifest_history': None},                            # the bundle pins no history
    {'manifest_history': 'wd-history-v1-5-10-' + 'e' * 64},
    {'grant_text': _grant(chain='x')},              # an unknown key
    {'grant_text': _grant(refresh=None)},           # a missing key
    {'grant_text': '[' + _grant() + ']'},
    {'grant_text': 'not json'},
    {'grant_text': _grant(schema=1)},
    {'fail_grant_read': 1},                         # unreadable at the check
    {'fail_grant_read': 2},                         # changed between check and start
], ids=['unpinned', 'pin_differs', 'v2', 'no_version', 'refresh', 'policy', 'other_history', 'approval_pin', 'bundle_history_differs',
        'bundle_history_absent', 'bundle_history_malformed', 'extra_key',
        'missing_key', 'array', 'not_json', 'typed', 'read_fails', 'changed_before_start'])
@windows_shells
def test_grant_that_is_not_exactly_the_pinned_v1_form_starts_nothing(case, shell):
    plain = _start(shell, HELPER, BOTH, **case)
    assert plain['message'] == 'mind_manual_owner_refused'
    assert plain['started'] is False and plain['child'] is None
    named = _start(shell, HELPER, BOTH, diagnostics=True, **case)
    assert named['message'] == 'mind_manual_owner_refused:HISTORY_OWNER' and named['started'] is False


@windows_shells
def test_manifest_pin_in_upper_case_is_the_same_pin(shell):
    result = _start(shell, HELPER, BOTH, manifest_grant=GRANT.upper(), manifest_history=HISTORY.upper())
    assert result['message'] == '' and result['child'] == GRANT


@windows_shells
def test_without_the_opt_in_the_history_pin_is_not_required(shell):
    result = _start(shell, HELPER, '', manifest_history=None, manifest_grant=None)
    assert result['message'] == '' and result['started'] is True and result['child'] is None


# --- deliberate faults: each must fail a check above ---------------------------

FAULTS = {
    'inherited_digest_kept': ("""$environmentAllow=@('SYSTEMROOT',""", """$environmentAllow=@('WD_MIND_OWNER_HISTORY_SHA256','SYSTEMROOT',"""),
    'pin_equality_dropped': (""" -or
               $grantPin.Value.ToLowerInvariant() -cne $historyGrant){throw 'grant_pin'}""", """){throw 'grant_pin'}"""),
    'history_binding_dropped': (""" -or
               $grant.descriptor_sha256 -cne $historyPin.Value.ToLowerInvariant()){throw 'grant'}""", """){throw 'grant'}"""),
    'schema_unchecked': ("""$grant.schema -cne 'wd.mind-owner-history.v1' -or""", """$false -or"""),
    'second_read_dropped': ("""            $preflightStage='HISTORY_OWNER'
            [void](Read-WdMindManualPinnedBytes (Join-Path $root $grantName) $historyGrant 65536)
""", ""),
    'pairing_unchecked': ("""if ([bool]$EnableHistoryOwner -ne $PSBoundParameters.ContainsKey('OwnerHistorySha256') -or""",
                          """if ($false -or"""),
    'bound_in_any_state': ("""$Record.ReportedState -ceq 'STARTING' -and -not $Record.Stopping -and
                        $Record.ContainsKey('HistoryOwnerBound')""", """$Record.ContainsKey('HistoryOwnerBound')"""),
    'duplicate_accepted': (""" -and -not $Record.HistoryOwnerBound) {""", """) {"""),
    'later_state_keeps_bound': ("""$record.HistoryOwnerBound -and $record.ReportedState -ceq 'STARTING' -and
            $record.State -ceq 'STARTING' -and""", """$record.HistoryOwnerBound -and"""),
}


def _powershell():
    return shutil.which('pwsh') or str(Path(os.environ.get('SystemRoot', 'C:/Windows')) /
                                       'System32/WindowsPowerShell/v1.0/powershell.exe')


def test_inherited_digest_is_removed_twice_over(tmp_path):
    # Allow-list and explicit removal each suffice; only both faults together leak.
    one = _start(_powershell(), _helper(tmp_path, FAULTS['inherited_digest_kept']), '')
    assert one['child'] is None
    text = _helper(tmp_path, FAULTS['inherited_digest_kept']).read_text(encoding='utf-8')
    remove = "$info.EnvironmentVariables.Remove('WD_MIND_OWNER_HISTORY_SHA256')"
    assert text.count(remove) == 1
    both = tmp_path / 'both.ps1'
    both.write_text(text.replace(remove, ''), encoding='utf-8')
    assert _start(_powershell(), both, '')['child'] == OTHER


def test_fault_pin_equality_dropped(tmp_path):
    result = _start(_powershell(), _helper(tmp_path, FAULTS['pin_equality_dropped']), BOTH, manifest_grant=OTHER)
    assert result['started'] is True


def test_fault_history_binding_dropped(tmp_path):
    result = _start(_powershell(), _helper(tmp_path, FAULTS['history_binding_dropped']), BOTH,
                    grant_text=_grant(descriptor_sha256=OTHER))
    assert result['started'] is True


def test_fault_schema_unchecked(tmp_path):
    result = _start(_powershell(), _helper(tmp_path, FAULTS['schema_unchecked']), BOTH,
                    grant_text=_grant(schema='wd.mind-owner-history.v2'))
    assert result['started'] is True


def test_fault_second_read_dropped(tmp_path):
    result = _start(_powershell(), _helper(tmp_path, FAULTS['second_read_dropped']), BOTH, fail_grant_read=2)
    assert result['started'] is True


def test_fault_pairing_unchecked(tmp_path):
    result = _start(_powershell(), _helper(tmp_path, FAULTS['pairing_unchecked']), f"-OwnerHistorySha256 '{GRANT}'")
    assert result['message'] != 'mind_manual_history_owner_option'


def test_fault_bound_in_any_state(tmp_path):
    result = _wire(_powershell(), _helper(tmp_path, FAULTS['bound_in_any_state']), [_bound()])
    assert result['raw'] is True


def test_fault_duplicate_accepted(tmp_path):
    result = _wire(_powershell(), _helper(tmp_path, FAULTS['duplicate_accepted']),
                   [_status('STARTING'), _bound(), _bound()])
    assert result['invalid'] is False


def test_fault_later_state_keeps_bound(tmp_path):
    result = _wire(_powershell(), _helper(tmp_path, FAULTS['later_state_keeps_bound']),
                   [_status('STARTING'), _bound(), _status('HOLD')])
    assert result['bound'] is True


# --- index_refresh follows the grant -------------------------------------------

STATES = ['STARTING', 'READY', 'HOLD', 'STOPPED']


@pytest.mark.parametrize('state', STATES)
@pytest.mark.parametrize(('grant', 'value'), [(GRANT, 'OWNER_IDLE'), ('', 'NOT_SCHEDULED')],
                         ids=['granted', 'not_granted'])
@windows_shells
def test_the_sessions_own_refresh_value_is_accepted_in_every_state(state, grant, value, shell):
    result = _wire(shell, HELPER, [_status(state, refresh=value)], grant=grant)
    assert (result['invalid'], result['refresh'], result['requested']) == (False, value, bool(grant))
    assert result['state'] != 'READY' and result['bound'] is False


@pytest.mark.parametrize('state', STATES)
@pytest.mark.parametrize(('grant', 'sent', 'own'), [
    (GRANT, 'NOT_SCHEDULED', 'OWNER_IDLE'), ('', 'OWNER_IDLE', 'NOT_SCHEDULED'),
], ids=['granted_says_not_scheduled', 'not_granted_says_owner_idle'])
@windows_shells
def test_the_other_refresh_value_invalidates_in_every_state(state, grant, sent, own, shell):
    result = _wire(shell, HELPER, [_status(state, refresh=sent)], grant=grant)
    assert (result['invalid'], result['state'], result['bound']) == (True, 'HOLD', False)
    # The status object keeps naming what this start asked for, not the refused line.
    assert result['refresh'] == own


@pytest.mark.parametrize('value', ['owner_idle', 'OWNER_IDLE ', 'SCHEDULED', 'IDLE', '', 'OWNER_IDLE","x":"y'])
@pytest.mark.parametrize('grant', [GRANT, ''], ids=['granted', 'not_granted'])
@windows_shells
def test_any_unknown_refresh_value_invalidates(value, grant, shell):
    line = _status('STARTING', refresh='PLACEHOLDER').replace('PLACEHOLDER', value)
    result = _wire(shell, HELPER, [line], grant=grant)
    assert (result['invalid'], result['state']) == (True, 'HOLD')


@windows_shells
def test_a_refresh_value_that_changes_mid_stream_invalidates(shell):
    result = _wire(shell, HELPER, [_status('STARTING'), _bound(), _status('HOLD', refresh='NOT_SCHEDULED')])
    assert (result['invalid'], result['bound'], result['raw']) == (True, False, False)


@windows_shells
def test_a_grant_that_is_not_a_digest_is_not_a_granted_session(shell):
    # Records are built only by the start function; a malformed value there can never mean granted.
    result = _wire(shell, HELPER, [_status('STARTING', refresh='NOT_SCHEDULED')], grant=GRANT.upper())
    assert (result['invalid'], result['refresh']) == (False, 'NOT_SCHEDULED')
    result = _wire(shell, HELPER, [_status('STARTING')], grant=GRANT.upper())
    assert result['invalid'] is True


def test_fault_refresh_value_fixed_to_not_scheduled(tmp_path):
    helper = _helper(tmp_path, ("{ return 'OWNER_IDLE' }", "{ return 'NOT_SCHEDULED' }"))
    result = _wire(_powershell(), helper, [_status('STARTING', refresh='NOT_SCHEDULED')])
    assert (result['invalid'], result['refresh']) == (False, 'NOT_SCHEDULED')  # a granted session is not told apart


def test_fault_refresh_value_unchecked(tmp_path):
    helper = _helper(tmp_path, ("(Get-WdMindManualOwnerIndexRefresh $Record)+'\",'+", "'OWNER_IDLE'+'\",'+"))
    result = _wire(_powershell(), helper, [_status('STARTING')], grant='')
    assert result['invalid'] is False  # a session without a grant accepts OWNER_IDLE


# --- the reason of a HOLD after the history owner was bound -------------------------

REASON = '{"authority":"none","reason":"OWNER_REBIND_REQUIRED","schema":"wd.mind-history-owner-hold.v1"}'
BOUND_THEN_HOLD = [_status('STARTING'), _bound(), _status('HOLD')]


@windows_shells
def test_hold_reason_after_bound_and_hold_is_shown_once(shell):
    result = _wire(shell, HELPER, BOUND_THEN_HOLD + [REASON])
    assert (result['hold'], result['invalid'], result['state']) == ('OWNER_REBIND_REQUIRED', False, 'HOLD')
    # The bound statement itself stays withdrawn by the HOLD; the raw record keeps that it was made.
    assert (result['bound'], result['raw'], result['refresh']) == (False, True, 'OWNER_IDLE')
    assert result['keys'] == 'schema,state,authority,caller_authentication,index_refresh,HistoryOwnerHoldReason'


@windows_shells
def test_hold_reason_stays_through_stopped(shell):
    result = _wire(shell, HELPER, BOUND_THEN_HOLD + [REASON, _status('STOPPED')])
    assert (result['hold'], result['invalid']) == ('OWNER_REBIND_REQUIRED', False)


@pytest.mark.parametrize('lines', [
    [],
    [_status('STARTING')],
    [_status('STARTING'), _bound()],
    BOUND_THEN_HOLD,
    BOUND_THEN_HOLD + [_status('STOPPED')],
], ids=['nothing', 'starting', 'bound', 'hold_without_reason', 'stopped_without_reason'])
@windows_shells
def test_hold_reason_is_null_until_the_child_states_it(lines, shell):
    result = _wire(shell, HELPER, lines)
    assert result['hold'] is None and result['invalid'] is False


@pytest.mark.parametrize('lines', [
    [REASON],                                                        # before anything
    [_status('STARTING'), REASON],                                   # not bound, not HOLD
    [_status('STARTING'), _bound(), REASON],                         # bound, still STARTING
    [_status('STARTING'), _status('HOLD'), REASON],                  # HOLD, never bound
    BOUND_THEN_HOLD + [REASON, REASON],                              # replay
    BOUND_THEN_HOLD + [_status('STOPPED'), REASON],                  # after STOPPED
    BOUND_THEN_HOLD + [REASON.replace('OWNER_REBIND_REQUIRED', 'OWNER_MEMORY_BUDGET')],
    BOUND_THEN_HOLD + [REASON.replace('OWNER_REBIND_REQUIRED', 'owner_rebind_required')],
    BOUND_THEN_HOLD + [REASON.replace('OWNER_REBIND_REQUIRED', '')],
    BOUND_THEN_HOLD + [REASON.replace('hold.v1', 'hold.v2')],
    BOUND_THEN_HOLD + [REASON.replace('"authority":"none"', '"authority":"owner"')],
    BOUND_THEN_HOLD + [REASON[:-1] + ',"state":"READY"}'],            # extra field
    BOUND_THEN_HOLD + [REASON + ' '],                                # not the exact bytes
    BOUND_THEN_HOLD + ['{"schema":"wd.mind-history-owner-hold.v1"}'],
], ids=['first', 'unbound_starting', 'bound_starting', 'hold_unbound', 'replay', 'after_stopped',
        'other_reason', 'case', 'empty_reason', 'version', 'authority', 'extra', 'trailing', 'bare'])
@windows_shells
def test_any_other_hold_reason_line_invalidates_and_shows_nothing(lines, shell):
    result = _wire(shell, HELPER, lines)
    assert (result['hold'], result['invalid'], result['state']) == (None, True, 'HOLD')


@windows_shells
def test_hold_reason_without_the_opt_in_is_refused(shell):
    lines = [_status('STARTING', refresh='NOT_SCHEDULED'), _status('HOLD', refresh='NOT_SCHEDULED'), REASON]
    result = _wire(shell, HELPER, lines, grant='')
    assert (result['hold'], result['invalid']) == (None, True)


@windows_shells
def test_a_refused_line_after_the_reason_withdraws_it(shell):
    result = _wire(shell, HELPER, BOUND_THEN_HOLD + [REASON, _status('HOLD', refresh='NOT_SCHEDULED')])
    assert (result['hold'], result['invalid']) == (None, True)


@windows_shells
def test_a_later_starting_state_hides_the_reason(shell):
    result = _wire(shell, HELPER, BOUND_THEN_HOLD + [REASON, _status('STARTING')])
    assert result['hold'] is None


def test_fault_hold_reason_accepted_without_a_bound_line(tmp_path):
    helper = _helper(tmp_path, ("$Record.ContainsKey('HistoryOwnerBound') -and $Record.HistoryOwnerBound -and\n"
                                "                        $Record.ReportedState -ceq 'HOLD' -and",
                                "$Record.ReportedState -ceq 'HOLD' -and"))
    result = _wire(_powershell(), helper, [_status('STARTING'), _status('HOLD'), REASON])
    assert (result['hold'], result['invalid']) == ('OWNER_REBIND_REQUIRED', False)


def test_fault_hold_reason_replay_accepted(tmp_path):
    helper = _helper(tmp_path, ("$Record.ContainsKey('HistoryOwnerHoldReason') -and $null -eq $Record.HistoryOwnerHoldReason) {",
                                "$Record.ContainsKey('HistoryOwnerHoldReason')) {"))
    result = _wire(_powershell(), helper, BOUND_THEN_HOLD + [REASON, REASON])
    assert (result['hold'], result['invalid']) == ('OWNER_REBIND_REQUIRED', False)


# --- after a new seal: the package is re-staged, the operator's digest is not ----

NEW_GRANT, NEW_HISTORY = '2' * 64, '3' * 64


@windows_shells
def test_the_digest_of_the_previous_grant_is_refused_after_restaging(shell):
    """A new seal means a new history descriptor, so a new grant and a new manifest pin of it.
    The digest the operator used before names nothing in this package any more."""
    restaged = {'manifest_grant': NEW_GRANT, 'manifest_history': NEW_HISTORY,
                'grant_text': _grant(descriptor_sha256=NEW_HISTORY)}
    stale = _start(shell, HELPER, BOTH, **restaged)
    assert stale['message'] == 'mind_manual_owner_refused'
    assert stale['started'] is False and stale['child'] is None
    # Refused at the manifest pin, before the grant file is read at all.
    assert stale['grantReads'] == 0
    named = _start(shell, HELPER, BOTH, diagnostics=True, **restaged)
    assert named['message'] == 'mind_manual_owner_refused:HISTORY_OWNER' and named['started'] is False

    fresh = _start(shell, HELPER, f"-EnableHistoryOwner -OwnerHistorySha256 '{NEW_GRANT}'", **restaged)
    assert fresh['message'] == '' and fresh['started'] is True
    assert fresh['child'] == NEW_GRANT and fresh['recordGrant'] == NEW_GRANT
    assert fresh['grantReads'] == 2


@windows_shells
def test_the_new_digest_with_the_previous_grant_bytes_is_refused_after_restaging(shell):
    """Half a re-staging: the manifest pins the new history, the grant still names the old one."""
    half = {'manifest_grant': NEW_GRANT, 'manifest_history': NEW_HISTORY, 'grant_text': _grant()}
    result = _start(shell, HELPER, f"-EnableHistoryOwner -OwnerHistorySha256 '{NEW_GRANT}'",
                    diagnostics=True, **half)
    assert result['message'] == 'mind_manual_owner_refused:HISTORY_OWNER'
    assert result['started'] is False and result['child'] is None
