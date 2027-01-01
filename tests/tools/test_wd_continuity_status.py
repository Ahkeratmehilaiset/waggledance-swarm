"""Operator visibility of continuity failures is independent of wake delivery."""
import json
from pathlib import Path

import pytest

from test_wd_reboot_bundle import REBOOT, LANE_TEST_SHELLS, _run_powershell
from test_wd_startup_recovery import load, q


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS, ids=lambda p: Path(p).stem)
@pytest.mark.parametrize('case', ['missing', 'alert', 'cleared', 'invalid', 'foreign'])
def test_operator_sees_guard_alert_without_claiming_runtime_health(tmp_path, ps, case):
    path = tmp_path / '.codex-audit/wd-turn-loop/continuity-v1-alert.json'
    path.parent.mkdir(parents=True)
    if case != 'missing':
        value = dict(schema='wd.native-continuity-alert.v1', agent='codex-lead-1',
                     status='unknown', error='work needs reconciliation',
                     observed_at_utc='2026-09-29T05:00:00Z')
        if case == 'foreign':
            value['agent'] = 'codex-tools-1'
        if case == 'cleared':
            value['status'] = 'cleared'
        path.write_text('broken' if case == 'invalid' else json.dumps(value))
    source = REBOOT / 'Get-WdSwarmParallelStatus.ps1'
    script = "$ErrorActionPreference='Stop'\nSet-StrictMode -Version Latest\n"
    for name in ('Read-WdStatusRecord', 'Get-WdStatusContinuityAlert'):
        script += load(source, name)
    script += f"Get-WdStatusContinuityAlert -Worktree {q(tmp_path)} -Agent codex-lead-1 | ConvertTo-Json -Compress"
    report = json.loads(_run_powershell(script, executable=ps).stdout)
    assert report['status'] == (case if case in ('alert', 'cleared') else 'not_observed' if case == 'missing' else 'unknown')
    assert report['task_completion_verified'] is False
    assert report['runtime_health_verified'] is False


@pytest.mark.parametrize('ps', LANE_TEST_SHELLS, ids=lambda p: Path(p).stem)
@pytest.mark.parametrize('state', ['unknown', 'cleared'])
@pytest.mark.parametrize('same', [True, False, None])
def test_guard_evidence_is_bound_to_verified_thread(tmp_path, ps, state, same):
    current = '00000000-0000-4000-8000-000000000001'
    previous = '00000000-0000-4000-8000-000000000002'
    path = tmp_path / '.codex-audit/wd-turn-loop/continuity-v1-alert.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(dict(
        schema='wd.native-continuity-alert.v1', agent='codex-lead-1',
        **({} if same is None else {'thread_id': current if same else previous}), status=state,
        error='reconciliation' if state == 'unknown' else '',
        observed_at_utc='2026-09-29T05:00:00Z',
    )))
    source = REBOOT / 'Get-WdSwarmParallelStatus.ps1'
    script = "$ErrorActionPreference='Stop'\nSet-StrictMode -Version Latest\n"
    for name in ('Read-WdStatusRecord', 'Get-WdStatusContinuityAlert'):
        script += load(source, name)
    script += (f"Get-WdStatusContinuityAlert -Worktree {q(tmp_path)} -Agent codex-lead-1 "
               f"-VerifiedThreadId '{current}' | ConvertTo-Json -Compress")
    report = json.loads(_run_powershell(script, executable=ps).stdout)
    if same is None:
        assert report['status'] == 'unknown'
        assert report['reason'] == 'invalid_continuity_alert'
    elif same:
        assert report['status'] == ('alert' if state == 'unknown' else 'cleared')
    else:
        assert report['status'] == 'unknown'
        assert report['reason'] == 'continuity_thread_mismatch'
    assert report['runtime_health_verified'] is False
    assert report['task_completion_verified'] is False
