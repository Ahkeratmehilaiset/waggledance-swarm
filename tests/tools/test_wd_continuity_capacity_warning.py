"""A full alert ledger is named on the launcher console with fixed text.

The alert sender answers ``unknown`` for several different causes. Only the
validated reason ``ledger_full`` gets its own console line; every other
``unknown`` result, and a sender that states no reason, keeps the generic
line. The receipt itself is returned unchanged, nothing from it is printed,
and nothing is sent, reset or retried because of it. Synthetic files only.
"""
import hashlib
import json
from pathlib import Path

import pytest

from test_wd_reboot_bundle import REBOOT, LANE_TEST_SHELLS, _run_powershell
from test_wd_startup_recovery import load, q

TOOLS = REBOOT / 'start-wd-tools-consumer.ps1'
LEAD = REBOOT / 'start-wd-agent.ps1'
THREAD = '01a0a07b-ca98-71e1-90cb-d588435a2d8d'
FULL_TEXT = ('Continuity alert ledger is full for this conversation (ledger_full): '
             'this alert was not sent to the bridge; reviewed maintenance is required')
GENERIC_TEXT = 'Continuity operator notice delivery is unknown; inspect durable alert ledger'
SCHEMA = 'wd.continuity-alert-result.v1'

# name -> (receipt the synthetic sender prints, whether the full-ledger line is expected)
RECEIPTS = {
    'ledger_full': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': 'a' * 64,
                     'reason_code': 'ledger_full'}, True),
    'ledger_full_closing_notice': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': 'a' * 64,
                                    'reason_code': 'ledger_full', 'ledger_full_notice': 'published',
                                    'notice_key': 'b' * 64, 'overflow_accounting': 'recorded'}, True),
    'other_reason': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': 'a' * 64,
                      'reason_code': 'delivery_uncertain'}, False),
    'oversized_reason': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': 'a' * 64,
                          'reason_code': 'ledger_oversized'}, False),
    'old_sender_no_reason': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': 'a' * 64}, False),
    'upper_case': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': '',
                    'reason_code': 'LEDGER_FULL'}, False),
    'padded': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': '',
                'reason_code': 'ledger_full '}, False),
    'list_value': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': '',
                    'reason_code': ['ledger_full']}, False),
    'number_value': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': '', 'reason_code': 1}, False),
    'null_value': ({'schema': SCHEMA, 'status': 'unknown', 'alert_key': '', 'reason_code': None}, False),
    'published_with_reason': ({'schema': SCHEMA, 'status': 'published', 'alert_key': 'a' * 64,
                               'reason_code': 'ledger_full'}, False),
    'queued_with_reason': ({'schema': SCHEMA, 'status': 'queued', 'alert_key': 'a' * 64,
                            'reason_code': 'ledger_full'}, False),
}


def _bundle(tmp_path: Path, receipt: dict) -> tuple[Path, str, Path]:
    """A synthetic bundle whose sender prints one fixed receipt and records that it was called."""
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    calls = tmp_path / 'calls.txt'
    text = json.dumps(receipt, separators=(',', ':'))
    assert "'" not in text
    publisher = bundle / 'Send-WdContinuityAlert.ps1'
    publisher.write_text(
        'param($Agent,$TaskId,$ThreadId,$Worktree,$Reason,$CheckpointDigest,$ProgressKey)\n'
        f"Add-Content -LiteralPath {q(calls)} -Value 'call'\n"
        f"'{text}'\n", encoding='utf-8')
    registry = bundle / 'tools-bootstrap/configs/bridge_identity_registry.json'
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({'identities': {'codex-lead-1': 'd3c9d1d1-96a9-4eb8-a8e2-6f05f9d1a101',
                                                   'codex-tools-1': '7a8af68d-20bc-4598-9953-23c5dd98b102'}}))
    manifest = bundle / 'deployment-manifest.json'
    manifest.write_text(json.dumps({'files': {
        publisher.name: hashlib.sha256(publisher.read_bytes()).hexdigest().upper(),
        registry.relative_to(bundle).as_posix(): hashlib.sha256(registry.read_bytes()).hexdigest().upper()}}))
    audit = tmp_path / '.codex-audit'
    audit.mkdir()
    return bundle, hashlib.sha256(manifest.read_bytes()).hexdigest().upper(), calls


def _notice(tmp_path: Path, ps: str, agent: str, receipt: dict) -> tuple[dict, Path]:
    bundle, anchor, calls = _bundle(tmp_path, receipt)
    (tmp_path / '.codex-audit' / 'wd-current-state.json').write_text(
        json.dumps(dict(agent=agent, task_id='authorized-task', history='private history must not be shown')))
    script = "$ErrorActionPreference='Stop'\nSet-StrictMode -Version Latest\n"
    script += load(REBOOT / 'Invoke-WdLaneTurnLoop.ps1', 'Assert-WdTurnPath')
    script += load(TOOLS, 'Invoke-WdContinuityOperatorNotice')
    script += f"""
$env:WD_BRIDGE_PYTHON_WRAPPER={q(bundle / 'Invoke-WdBridgePython.ps1')}
$env:WD_REBOOT_EXPECTED_MANIFEST_HASH='{anchor}'
$all=@(Invoke-WdContinuityOperatorNotice -Agent {agent} -ThreadId '{THREAD}' -Worktree {q(tmp_path)} -RuntimeRoot {q(tmp_path / 'runtime')} -SessionId fixture-session -ErrorText 'held' 3>&1)
$lines=@($all | Where-Object {{ $_ -is [Management.Automation.WarningRecord] }} | ForEach-Object {{ [string]$_.Message }})
$values=@($all | Where-Object {{ $_ -isnot [Management.Automation.WarningRecord] }})
$shown=[ordered]@{{warning_count=$lines.Count;warnings=($lines -join '|');value_count=$values.Count;
 receipt=($values[0] | ConvertTo-Json -Compress -Depth 6)}}
$shown | ConvertTo-Json -Compress
"""
    return json.loads(_run_powershell(script, executable=ps).stdout), calls


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS, ids=lambda p: Path(p).stem)
@pytest.mark.parametrize('agent', ['codex-lead-1', 'codex-tools-1'])
@pytest.mark.parametrize('case', sorted(RECEIPTS))
def test_only_the_validated_full_ledger_reason_gets_the_fixed_console_line(tmp_path, ps, agent, case):
    receipt, expect_full = RECEIPTS[case]
    shown, calls = _notice(tmp_path, ps, agent, receipt)
    # The receipt comes back as one value with every field the sender gave: unknown stays unknown.
    assert shown['value_count'] == 1, shown
    assert json.loads(shown['receipt']) == receipt, shown
    # The sender was called once; the new line causes no second call.
    assert calls.read_text(encoding='utf-8-sig').split() == ['call'], shown
    if expect_full:
        assert shown['warning_count'] == 1 and shown['warnings'] == FULL_TEXT, shown
    else:
        assert shown['warning_count'] == 0 and shown['warnings'] == '', shown
    # Fixed text only: no key, thread, task or checkpoint detail reaches the console.
    for private in ('a' * 64, 'b' * 64, THREAD, 'authorized-task', 'private history'):
        assert private not in shown['warnings']


def _function_text(source: str, name: str) -> str:
    start = source.index('function ' + name + ' {')
    end = source.index('\nfunction ', start + 1)
    return source[start:end]


def test_the_fixed_line_lives_in_the_one_function_both_launchers_use():
    tools = TOOLS.read_text(encoding='utf-8-sig').replace('\r\n', '\n')
    lead = LEAD.read_text(encoding='utf-8-sig').replace('\r\n', '\n')
    assert tools.count('function Invoke-WdContinuityOperatorNotice {') == 1
    notice = _function_text(tools, 'Invoke-WdContinuityOperatorNotice')
    assert tools.count(FULL_TEXT) == 1 and notice.count(FULL_TEXT) == 1
    # Lead runs this same definition by name, so it prints the same line without its own copy.
    assert "'Invoke-WdContinuityOperatorNotice'" in lead and FULL_TEXT not in lead
    # Validated before it is used: present, a string, and exactly the one code, on an unknown result.
    assert ("if ($receipt.status -ceq 'unknown' -and $null -ne $receipt.PSObject.Properties['reason_code'] -and\n"
            "        $receipt.reason_code -is [string] -and $receipt.reason_code -ceq 'ledger_full') {") in notice
    # The line is fixed text: the warning statement carries no variable and no concatenation.
    line = next(row for row in notice.splitlines() if FULL_TEXT in row)
    assert line.strip() == "Write-Warning -WarningAction Continue '" + FULL_TEXT + "'"
    # After the receipt check and before the unchanged return.
    assert notice.index("throw 'Continuity notice receipt invalid'") < notice.index(FULL_TEXT) < notice.rindex(
        'return $receipt')
    # No new send, write or reset rides on the reason.
    tail = notice[notice.index("throw 'Continuity notice receipt invalid'"):]
    for forbidden in ('& $publisher', 'Remove-Item', 'Set-Content', 'Write-WdTurnJson', 'Move-Item', 'WriteAllText'):
        assert forbidden not in tail, forbidden


def test_the_relay_keeps_the_generic_line_for_every_other_unknown_result():
    tools = TOOLS.read_text(encoding='utf-8-sig').replace('\r\n', '\n')
    assert tools.count(GENERIC_TEXT) == 1
    relay = _function_text(tools, 'Invoke-WdNativeToolsWakeRelay')
    assert relay.count(GENERIC_TEXT) == 1 and FULL_TEXT not in relay
    assert ("if ($notice.status -ceq 'unknown' -and -not (\n"
            "                                $null -ne $notice.PSObject.Properties['reason_code'] -and\n"
            "                                $notice.reason_code -is [string] -and "
            "$notice.reason_code -ceq 'ledger_full')) {\n"
            "                            Write-Warning '" + GENERIC_TEXT + "'\n"
            "                        }") in relay
    # The spooled line is untouched, and the code appears nowhere else in the launcher.
    assert relay.count("if ($notice.status -ceq 'queued') { Write-Warning "
                       "'Continuity operator notice is spooled, not yet confirmed operator-visible' }") == 1
    assert tools.count("'ledger_full'") == 2 and tools.count('ledger_full') == 3
