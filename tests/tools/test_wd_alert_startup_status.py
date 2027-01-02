"""Offline startup contract with an inert, digest-pinned PowerShell wrapper.

Validates optional ``Invoke-WdMindStartupRead -AlertThreadId`` integration
against the #2370 ``wd.alert-passive-status.v1`` contract across both Windows
PowerShell 5.1 and PowerShell 7 (including DateTime-typed JSON parsing on
PowerShell 7.0-7.4 without ``-DateKind String``), preserves legacy invocation
when ``-AlertThreadId`` is omitted, and enforces default-off launcher wiring
with explicit opt-in.
"""

import hashlib
import json
import os
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest

_support = runpy.run_path(str(Path(__file__).with_name("test_mind_direct_startup_20261112.py")))
_WINDOWS = _support["WINDOWS"]
_THREAD = "01234567-89ab-cdef-0123-456789abcdef"
_AT = "2026-11-12T18:00:00.000000Z"


def _pwsh():
    found = shutil.which("pwsh.exe")
    candidates = [
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "PowerShell/7/pwsh.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WindowsApps/Microsoft.PowerShell_8wekyb3d8bbwe/pwsh.exe",
    ]
    if found:
        candidates.insert(0, Path(found))
    return next((p for p in candidates if p.is_absolute() and p.is_file()), None)


def _shell_exe(startup_shell):
    return _support["SHELL"] if startup_shell == "windows-5.1" else _pwsh()


@pytest.fixture(params=["windows-5.1", "pwsh-7"])
def startup_shell(request, monkeypatch):
    shell = _shell_exe(request.param)
    if shell is None:
        pytest.skip("PowerShell 7 not found")
    # Only the runpy copy used here sees the selected executable.
    monkeypatch.setitem(_support["_run"].__globals__, "SHELL", shell)
    return request.param


def _alert(**changes):
    status = dict(schema="wd.alert-passive-status.v1", authority="none",
                  scope="passive_alert_ledger_not_gate", lane="codex-tools-1", as_of_utc=_AT,
                  observation_status="OBSERVED", reason="observed", capacity_slots=256,
                  used_slots=256, queue_depth=1, uncertain_slots=2, latched_overflow=True,
                  overflow_record="ABSENT", dropped_count_lower_bound=None,
                  first_dropped_utc=None, last_dropped_utc=None)
    return {**status, **changes}


def _read(tmp_path, startup_shell, alert, *, published=False, thread=_THREAD, lane="codex-tools-1", expect_wrapper=True):
    worktree = tmp_path / "synthetic lane"
    worktree.mkdir()
    fleet = dict(lanes=[{"agent": name} for name in _support["_view"]()["lanes"]
                        if name != "codex-tools-1"], tools_supervisor={"agent": "codex-tools-1"})
    raw = json.dumps(fleet).encode()
    digest = hashlib.sha256(raw).hexdigest()
    view = dict(schema="wd.mind-direct-status.v1", authority="none",
                scope="bounded_bridge_status_not_gate", lane=lane, fleet_sha256=digest,
                coverage="bounded_tail", generation="UNKNOWN", continuity="UNKNOWN",
                sender_authentication="UNKNOWN", as_of_utc=_AT, observation_status="UNKNOWN", facts=[])
    if published:
        view = dict(_support["_view"](), status_observation=view, fleet_sha256=digest, source_event_refs=[])
    if alert is not None:
        view["alert_passive_status"] = alert
    bundle, _ = _support["_package"](tmp_path, view=view)
    wrapper = bundle / "Invoke-WdBridgePython.ps1"
    literal = _support["_literal"]
    directory = worktree / ".codex-audit" / "wd-turn-loop"
    guard = ("if ($args -cnotcontains '--alert-ledger-dir' -or $args -cnotcontains "
             + literal(directory) + " -or $args -cnotcontains '--alert-thread-id' -or "
             + "$args -cnotcontains " + literal(_THREAD) + ") {exit 7};")
    if thread is None:
        guard = "if ($args -match '^--alert-') {exit 7};"
    marker = worktree / "synthetic-wrapper-version.txt"
    proof = ("[IO.File]::WriteAllText(" + literal(marker)
             + ",$PSVersionTable.PSVersion.ToString());")
    wrapper.write_bytes((guard + proof).encode() + wrapper.read_bytes())
    (bundle / "wd-fleet.json").write_bytes(raw)
    manifest = bundle / "deployment-manifest.json"
    pins = json.loads(manifest.read_bytes())
    for name in (wrapper.name, "wd-fleet.json"):
        pins["files"][name] = hashlib.sha256((bundle / name).read_bytes()).hexdigest()
    manifest.write_bytes(json.dumps(pins).encode())
    manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
    if lane == "codex-tools-1":
        setup = "" if thread is None else (
            "$PSDefaultParameterValues['Invoke-WdMindStartupRead:AlertThreadId']=" + literal(thread))
        result = _support["_run"](bundle, manifest_hash, worktree=worktree, setup=setup)
    else:
        script = (
            "$ErrorActionPreference='Stop'; Set-StrictMode -Version Latest; "
            f". {literal(_support['HELPER'])}; "
            f"$r = Invoke-WdMindStartupRead -BundleRoot {literal(bundle)} "
            f"-ExpectedManifestHash {literal(manifest_hash)} -Lane {literal(lane)} "
            f"-Worktree {literal(worktree)} -TimeoutSeconds 5 -AlertThreadId {literal(thread)}; "
            "$r | ConvertTo-Json -Depth 16 -Compress"
        )
        result = _support["_run_startup_script"](script, shell=_shell_exe(startup_shell))
    if expect_wrapper:
        _assert_wrapper(result, marker, startup_shell)
    else:
        assert not marker.exists()
        assert result["cleanup"] == "not_started"
        assert result["record_written"] is True
    return result


def _assert_wrapper(result, marker, startup_shell):
    assert marker.is_file(), (startup_shell, result["outcome"], result["reason"], result["cleanup"])
    expected = "5.1." if startup_shell == "windows-5.1" else "7."
    assert marker.read_text(encoding="utf-8-sig").startswith(expected)
    assert result["cleanup"] == "wrapper_exited"
    assert result["record_written"] is True


def _assert_refused(result):
    assert result["outcome"] == "refused"
    assert result["reason"] == "startup_read_refused"
    assert result["view_json"] == result["view_sha256"] == ""


def test_transport_refusal_cannot_satisfy_a_validation_negative(tmp_path):
    result = dict(outcome="refused", reason="reader_refused", cleanup="wrapper_exited",
                  view_json="", view_sha256="", record_written=True)
    marker = tmp_path / "synthetic-wrapper-version.txt"
    with pytest.raises(AssertionError):
        _assert_wrapper(result, marker, "pwsh-7")
    marker.write_text("7.0.0", encoding="utf-8")
    _assert_wrapper(result, marker, "pwsh-7")
    with pytest.raises(AssertionError):
        _assert_refused(result)
    result["reason"] = "startup_read_refused"
    _assert_refused(result)
    result["cleanup"] = "timeout"
    with pytest.raises(AssertionError):
        _assert_wrapper(result, marker, "pwsh-7")


@_WINDOWS
@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("alert", [
    _alert(),
    _alert(used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
           dropped_count_lower_bound=1, first_dropped_utc="2026-11-12T17:59:00.0000000Z",
           last_dropped_utc="2026-11-12T18:05:00.0000000Z"),
    _alert(observation_status="UNKNOWN", reason="ledger_missing", used_slots=None, queue_depth=None,
           uncertain_slots=None, latched_overflow=None, overflow_record="UNKNOWN"),
    _alert(observation_status="UNKNOWN", reason="ledger_over_capacity", used_slots=257, queue_depth=0,
           uncertain_slots=0, latched_overflow=True, overflow_record="ABSENT"),
    _alert(observation_status="UNKNOWN", reason="overflow_record_unknown", used_slots=4, queue_depth=1,
           uncertain_slots=0, latched_overflow=None, overflow_record="UNKNOWN"),
    _alert(observation_status="UNKNOWN", reason="overflow_record_unknown", used_slots=256, queue_depth=0,
           uncertain_slots=0, latched_overflow=True, overflow_record="UNKNOWN"),
])
def test_content_free_extension(tmp_path, startup_shell, alert, published):
    result = _read(tmp_path, startup_shell, alert, published=published)
    assert result["outcome"] == "success"
    assert result["reason"] == "status_projection"
    assert json.loads(result["view_json"])["alert_passive_status"] == alert
    assert _THREAD not in result["view_json"]
    assert "wd-turn-loop" not in result["view_json"]


@_WINDOWS
@pytest.mark.parametrize("alert", [
    None, _alert(payload="private"), _alert(used_slots=True), _alert(lane="codex-lead-1"),
    _alert(latched_overflow=False), _alert(used_slots=2), _alert(dropped_count_lower_bound=0),
    _alert(as_of_utc="2026-11-12T18:00:01.000000Z"), _alert(reason="free text"),
    _alert(used_slots=3, queue_depth=2, uncertain_slots=2, latched_overflow=False),
    _alert(used_slots=3, overflow_record="OBSERVED", dropped_count_lower_bound=1,
           first_dropped_utc="2026-11-12T17:59:00.0000000Z",
           last_dropped_utc="2026-11-12T18:05:00.0000001Z"),
])
def test_missing_or_invalid_extension_is_withheld(tmp_path, startup_shell, alert):
    _assert_refused(_read(tmp_path, startup_shell, alert))


@_WINDOWS
@pytest.mark.parametrize("lane,thread", [
    ("claude-rco-1", _THREAD),
    ("fable-5", _THREAD),
    ("codex-tools-1", _THREAD.upper()),
    ("codex-tools-1", "../not-a-uuid"),
])
def test_invalid_lane_or_thread_id_refused_before_wrapper(tmp_path, startup_shell, lane, thread):
    _assert_refused(_read(tmp_path, startup_shell, _alert(lane=lane), lane=lane, thread=thread, expect_wrapper=False))


@_WINDOWS
def test_legacy_read_omits_flags(tmp_path, startup_shell):
    result = _read(tmp_path, startup_shell, None, thread=None)
    assert result["outcome"] == "success"
    assert result["reason"] == "status_projection"
    assert "alert_passive_status" not in json.loads(result["view_json"])


@_WINDOWS
def test_legacy_read_rejects_unsolicited_extension(tmp_path, startup_shell):
    _assert_refused(_read(tmp_path, startup_shell, _alert(), thread=None))


@_WINDOWS
def test_datetime_typed_json_restores_exact_stamps_and_rejects_bad_formats(startup_shell):
    """Simulate pwsh 7.0-7.4 ConvertFrom-Json (no -DateKind) auto-parsing ISO timestamps to DateTime."""
    shell = _shell_exe(startup_shell)
    assert shell is not None
    startup_script = (_support["REBOOT"] / "Invoke-WdMindStartupRead.ps1").read_text(encoding="utf-8-sig")
    # Extract the inner helpers directly from Invoke-WdMindStartupRead.ps1 (no code duplication).
    helper_block = startup_script.split("    function Assert-WdMindObject(", 1)[1].split(
        "    function Assert-WdMindDirectStatus(", 1
    )[0]
    helper_code = "function Assert-WdMindObject(" + helper_block

    valid_alert = _alert(
        used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
        dropped_count_lower_bound=2, first_dropped_utc="2026-11-12T17:59:00.1234567Z",
        last_dropped_utc="2026-11-12T18:05:00.0000000Z",
    )
    valid_outer = {"schema": "wd.mind-direct-status.v1", "as_of_utc": _AT, "alert_passive_status": valid_alert}
    bad_6digit = _alert(
        used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
        dropped_count_lower_bound=2, first_dropped_utc="2026-11-12T17:59:00.123456Z",
        last_dropped_utc="2026-11-12T18:05:00.0000000Z",
    )
    bad_100ns = _alert(
        used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
        dropped_count_lower_bound=2, first_dropped_utc="2026-11-12T17:59:00.0000000Z",
        last_dropped_utc="2026-11-12T18:05:00.0000001Z",
    )
    bad_offset = _alert(
        used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
        dropped_count_lower_bound=2, first_dropped_utc="2026-11-12T17:59:00.0000000+00:00",
        last_dropped_utc="2026-11-12T18:05:00.0000000Z",
    )

    literal = _support["_literal"]
    ps_script = "\n".join([
        "$ErrorActionPreference = 'Stop'",
        "Set-StrictMode -Version Latest",
        helper_code,
        # Parse WITHOUT -DateKind so pwsh 7 converts ISO strings to [DateTime];
        # on PS 5.1 also force [DateTime] values to exercise the fallback path.
        f"$rawValid = {literal(json.dumps(valid_outer, separators=(',', ':')))}",
        "$obj = $rawValid | ConvertFrom-Json",
        "if ($obj.alert_passive_status.as_of_utc -is [string]) {",
        "    $c = [Globalization.CultureInfo]::InvariantCulture",
        "    $obj.alert_passive_status.as_of_utc = [DateTimeOffset]::Parse($obj.alert_passive_status.as_of_utc, $c).UtcDateTime",
        "    $obj.alert_passive_status.first_dropped_utc = [DateTimeOffset]::Parse($obj.alert_passive_status.first_dropped_utc, $c).UtcDateTime",
        "    $obj.alert_passive_status.last_dropped_utc = [DateTimeOffset]::Parse($obj.alert_passive_status.last_dropped_utc, $c).UtcDateTime",
        "}",
        "if ($obj.alert_passive_status.as_of_utc -isnot [datetime]) { throw 'expected_datetime_setup' }",
        "Restore-WdMindDateTimeText -Object $obj -RawJson $rawValid",
        "Assert-WdPassiveAlert $obj.alert_passive_status 'codex-tools-1' $obj.as_of_utc",
        "if ($obj.alert_passive_status.first_dropped_utc -cne '2026-11-12T17:59:00.1234567Z') { throw 'precision_lost' }",
        "if ($obj.alert_passive_status.as_of_utc -cne '2026-11-12T18:00:00.000000Z') { throw 'as_of_lost' }",
        # Every malformed timestamp must still fail closed even when typed as DateTime.
        "$badCases = @(",
        f"    {literal(json.dumps({'as_of_utc': _AT, 'alert_passive_status': bad_6digit}, separators=(',', ':')))},",
        f"    {literal(json.dumps({'as_of_utc': _AT, 'alert_passive_status': bad_100ns}, separators=(',', ':')))},",
        f"    {literal(json.dumps({'as_of_utc': _AT, 'alert_passive_status': bad_offset}, separators=(',', ':')))})",
        "foreach ($rawBad in $badCases) {",
        "    $b = $rawBad | ConvertFrom-Json",
        "    if ($b.alert_passive_status.first_dropped_utc -is [string]) {",
        "        $c = [Globalization.CultureInfo]::InvariantCulture",
        "        $b.alert_passive_status.first_dropped_utc = [DateTimeOffset]::Parse($b.alert_passive_status.first_dropped_utc, $c).UtcDateTime",
        "        $b.alert_passive_status.last_dropped_utc = [DateTimeOffset]::Parse($b.alert_passive_status.last_dropped_utc, $c).UtcDateTime",
        "    }",
        "    $failed = $false",
        "    try {",
        "        Restore-WdMindDateTimeText -Object $b -RawJson $rawBad",
        "        Assert-WdPassiveAlert $b.alert_passive_status 'codex-tools-1' $b.as_of_utc",
        "    } catch { $failed = $true }",
        "    if (-not $failed) { throw 'bad_stamp_accepted' }",
        "}",
        "Write-Output 'DATETIME_TYPING_OK'",
    ])
    run = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert run.returncode == 0, (startup_shell, run.stdout, run.stderr)
    assert run.stdout.strip() == "DATETIME_TYPING_OK"


def _run_launcher_default_off_contract(shell, launcher_path: Path, *, launcher_name: str):
    """Parse real launcher PowerShell AST from disk and execute its extracted
    ParamBlock, optional AlertThreadId resolver assignment, and
    Invoke-WdMindStartupRead startup-read slice against a capturing stub
    (no launcher execution)."""
    literal = _support["_literal"]
    if launcher_name == "start-wd-agent.ps1":
        default_invoke = "& $probe -Agent 'codex-lead-1'"
        optin_invoke = f"& $probe -Agent 'codex-lead-1' -AlertThreadId {literal(_THREAD)}"
        ambient_setup = "\n".join([
            "$script:LaneManifestAnchor = '0' * 64",
            "$worktree = 'C:\\synthetic\\lead-wt'",
        ])
    else:
        default_invoke = f"& $probe -Generation {literal('a' * 40)}"
        optin_invoke = f"& $probe -Generation {literal('a' * 40)} -AlertThreadId {literal(_THREAD)}"
        ambient_setup = "\n".join([
            "$toolsExpectedManifestHash = '0' * 64",
            "$agent = 'codex-tools-1'",
            "$worktree = 'C:\\synthetic\\tools-wt'",
        ])

    saved_conv_stmt = f"$savedConversation = [pscustomobject]@{{ thread_id = '{_THREAD}' }}"
    thread_id_stmt = f"$threadId = '{_THREAD}'"
    ps_script = "\n".join([
        "$ErrorActionPreference = 'Stop'",
        "Set-StrictMode -Version Latest",
        "$tokens = $null; $errors = $null",
        f"$ast = [Management.Automation.Language.Parser]::ParseFile({literal(str(launcher_path))}, [ref]$tokens, [ref]$errors)",
        "if ($errors.Count -ne 0) { throw ('parse_error: ' + ($errors[0].Message)) }",
        # 1. ParamBlock contract: AlertThreadId must exist, be optional, and default to ''.
        "$alertParams = @($ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -ceq 'AlertThreadId' })",
        "if ($alertParams.Count -ne 1) { throw ('expected_one_alert_param:' + $alertParams.Count) }",
        "$alertParam = $alertParams[0]",
        "foreach ($attr in $alertParam.Attributes) {",
        "    if ($attr -is [Management.Automation.Language.AttributeAst] -and $attr.TypeName.Name -ieq 'Parameter') {",
        "        foreach ($na in $attr.NamedArguments) {",
        "            if ($na.ArgumentName -ieq 'Mandatory' -and ($na.ExpressionOmitted -or $na.Argument.Extent.Text -ine '$false')) {",
        "                throw 'alert_param_must_not_be_mandatory'",
        "            }",
        "        }",
        "    }",
        "}",
        "if ($null -eq $alertParam.DefaultValue -or $alertParam.DefaultValue -isnot [Management.Automation.Language.StringConstantExpressionAst] -or $alertParam.DefaultValue.Value -cne '') {",
        "    throw 'alert_param_default_must_be_empty_string'",
        "}",
        # 2. Single assignment to WdOptionalAlertThreadId (blocks hidden fallback assignments later in the file).
        "$optAssigns = @($ast.FindAll({ param($n) $n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Left -is [Management.Automation.Language.VariableExpressionAst] -and $n.Left.VariablePath.UserPath -imatch '^(?:script:)?WdOptionalAlertThreadId$' }, $true))",
        "if ($optAssigns.Count -ne 1) { throw ('expected_one_optional_assign:' + $optAssigns.Count) }",
        # 3. Single Invoke-WdMindStartupRead call site, no direct -AlertThreadId argument, splats @mindOptionalAlertParams.
        "$mindCalls = @($ast.FindAll({ param($n) $n -is [Management.Automation.Language.CommandAst] -and $n.GetCommandName() -ceq 'Invoke-WdMindStartupRead' }, $true))",
        "if ($mindCalls.Count -ne 1) { throw ('expected_one_mind_call:' + $mindCalls.Count) }",
        "$mindCall = $mindCalls[0]",
        "$directAlertArg = @($mindCall.CommandElements | Where-Object { $_ -is [Management.Automation.Language.CommandParameterAst] -and $_.ParameterName -ieq 'AlertThreadId' })",
        "if ($directAlertArg.Count -ne 0) { throw 'direct_alert_thread_arg_forbidden' }",
        "$splatArgs = @($mindCall.CommandElements | Where-Object { $_ -is [Management.Automation.Language.VariableExpressionAst] -and $_.Splatted })",
        "if ($splatArgs.Count -ne 1 -or $splatArgs[0].VariablePath.UserPath -cne 'mindOptionalAlertParams') {",
        "    throw 'expected_mindOptionalAlertParams_splat'",
        "}",
        # 4. Guard all writes to mindOptionalAlertParams across the entire script (init + conditional assign only).
        "$splatAssigns = @($ast.FindAll({ param($n) $n -is [Management.Automation.Language.AssignmentStatementAst] -and (($n.Left -is [Management.Automation.Language.VariableExpressionAst] -and $n.Left.VariablePath.UserPath -ieq 'mindOptionalAlertParams') -or ($n.Left -is [Management.Automation.Language.IndexExpressionAst] -and $n.Left.Target -is [Management.Automation.Language.VariableExpressionAst] -and $n.Left.Target.VariablePath.UserPath -ieq 'mindOptionalAlertParams')) }, $true))",
        "if ($splatAssigns.Count -ne 2) { throw ('unexpected_splat_assignments:' + $splatAssigns.Count) }",
        # 5. Extract real statements from the enclosing block (mindOptionalAlertParams init -> Invoke-WdMindStartupRead call).
        "$resolverFn = $ast.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'Resolve-WdOptionalAlertThreadId' }, $true)",
        "if ($null -eq $resolverFn) { throw 'missing_resolver_fn' }",
        "$stmtBlock = $mindCall.Parent",
        "while ($null -ne $stmtBlock -and $stmtBlock -isnot [Management.Automation.Language.StatementBlockAst]) { $stmtBlock = $stmtBlock.Parent }",
        "if ($null -eq $stmtBlock) { throw 'missing_stmt_block' }",
        "$slice = New-Object 'Collections.Generic.List[string]'",
        "$collecting = $false",
        "foreach ($st in $stmtBlock.Statements) {",
        "    if (-not $collecting -and $st.Extent.Text -cmatch '\\$mindOptionalAlertParams\\s*=') { $collecting = $true }",
        "    if ($collecting) { [void]$slice.Add($st.Extent.Text) }",
        "    if ($collecting -and $st.Extent.StartOffset -le $mindCall.Extent.StartOffset -and $st.Extent.EndOffset -ge $mindCall.Extent.EndOffset) { break }",
        "}",
        "if ($slice.Count -lt 2) { throw ('startup_slice_incomplete:' + $slice.Count) }",
        # 6. Execute the extracted real launcher wiring with decoy ambient state against a capturing stub.
        "$probeSource = @(",
        "    '[CmdletBinding()]'",
        "    $ast.ParamBlock.Extent.Text",
        "    'Set-StrictMode -Version Latest'",
        "    \"`$ErrorActionPreference = 'Stop'\"",
        f"    {literal(ambient_setup)}",
        "    '$PSScriptRoot = ''C:\\synthetic\\bundle'''",
        f"    {literal(saved_conv_stmt)}",
        f"    {literal(thread_id_stmt)}",
        "    $resolverFn.Extent.Text",
        "    $optAssigns[0].Extent.Text",
        "    'function Invoke-WdMindStartupRead {'",
        "    '  [CmdletBinding()]'",
        "    '  param([Parameter(Mandatory)][string]$BundleRoot,[Parameter(Mandatory)][string]$ExpectedManifestHash,[Parameter(Mandatory)][string]$Lane,[string]$Worktree='''',[string]$AlertThreadId='''')'",
        "    '  $script:Captured = [pscustomobject]@{ had_alert_param = $PSBoundParameters.ContainsKey(''AlertThreadId''); alert_thread_id = $AlertThreadId; lane = $Lane }'",
        "    '  return [pscustomobject]@{ outcome = ''success''; reason = ''status_projection''; record_written = $true }'",
        "    '}'",
        "    '$script:Captured = $null'",
        "    ($slice -join \"`n\")",
        "    'return $script:Captured'",
        ") -join \"`n\"",
        "$probe = [scriptblock]::Create($probeSource)",
        f"$env:WD_ALERT_THREAD_ID = {literal(_THREAD)}",
        f"$env:ALERT_THREAD_ID = {literal(_THREAD)}",
        "try {",
        f"    $defaultRes = {default_invoke}",
        f"    $optInRes = {optin_invoke}",
        "} finally {",
        "    Remove-Item Env:WD_ALERT_THREAD_ID, Env:ALERT_THREAD_ID -ErrorAction SilentlyContinue",
        "}",
        "if ($null -eq $defaultRes -or $null -eq $optInRes) { throw 'probe_did_not_capture' }",
        "if ($defaultRes.had_alert_param -or $defaultRes.alert_thread_id -cne '') { throw 'unintended_default_activation' }",
        f"if (-not $optInRes.had_alert_param -or $optInRes.alert_thread_id -cne {literal(_THREAD)}) {{ throw 'explicit_opt_in_lost' }}",
        "[pscustomobject]@{ default = $defaultRes; opt_in = $optInRes } | ConvertTo-Json -Compress",
    ])
    return subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )


@_WINDOWS
@pytest.mark.parametrize("name", ["start-wd-agent.ps1", "start-wd-tools-consumer.ps1"])
def test_launchers_keep_alert_thread_id_default_off_unless_explicitly_opted_in(startup_shell, name):
    shell = _shell_exe(startup_shell)
    assert shell is not None
    run = _run_launcher_default_off_contract(shell, _support["REBOOT"] / name, launcher_name=name)
    assert run.returncode == 0, (startup_shell, name, run.stdout, run.stderr)
    data = json.loads(run.stdout)
    assert data["default"]["had_alert_param"] is False
    assert data["default"]["alert_thread_id"] == ""
    assert data["opt_in"]["had_alert_param"] is True
    assert data["opt_in"]["alert_thread_id"] == _THREAD


@_WINDOWS
@pytest.mark.parametrize(
    ("mutation_name", "old_snippet", "new_snippet", "expected_marker"),
    [
        (
            "non_empty_param_default",
            "[string] $AlertThreadId = ''",
            f"[string] $AlertThreadId = '{_THREAD}'",
            "alert_param_default_must_be_empty_string",
        ),
        (
            "fallback_reassignment",
            "$mindOptionalAlertParams = @{}",
            f"$script:WdOptionalAlertThreadId = '{_THREAD}'\n  $mindOptionalAlertParams = @{{}}",
            "expected_one_optional_assign:2",
        ),
        (
            "unconditional_splat_activation",
            "if ($script:WdOptionalAlertThreadId) { $mindOptionalAlertParams['AlertThreadId'] = $script:WdOptionalAlertThreadId }",
            f"$mindOptionalAlertParams['AlertThreadId'] = '{_THREAD}'",
            "unintended_default_activation",
        ),
        (
            "direct_named_alert_arg",
            "@mindOptionalAlertParams",
            f"-AlertThreadId '{_THREAD}'",
            "direct_alert_thread_arg_forbidden",
        ),
    ],
)
def test_default_off_contract_detects_unintended_activation_mutations(
    tmp_path, startup_shell, mutation_name, old_snippet, new_snippet, expected_marker
):
    shell = _shell_exe(startup_shell)
    assert shell is not None
    source = (_support["REBOOT"] / "start-wd-agent.ps1").read_text(encoding="utf-8-sig")
    assert old_snippet in source, mutation_name
    mutated_path = tmp_path / f"mutated-{mutation_name}.ps1"
    mutated_path.write_text(source.replace(old_snippet, new_snippet, 1), encoding="utf-8")
    run = _run_launcher_default_off_contract(shell, mutated_path, launcher_name="start-wd-agent.ps1")
    assert run.returncode != 0, (startup_shell, mutation_name, run.stdout)
    assert expected_marker in run.stderr, (startup_shell, mutation_name, run.stderr)
