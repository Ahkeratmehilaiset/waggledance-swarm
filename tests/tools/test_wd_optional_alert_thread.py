# SPDX-License-Identifier: BUSL-1.1
"""Synthetic offline regressions for PR #2371 follow-up:
1. Send-WdContinuityAlert.ps1 ProgressKey header documentation accuracy.
2. Optional fail-closed -AlertThreadId wiring in start-wd-agent.ps1 and
   start-wd-tools-consumer.ps1 to Invoke-WdMindStartupRead.ps1.

All tests are strictly synthetic and offline (no live logs, no installs, no
launcher activation, no guessed thread IDs).
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
REBOOT = ROOT / "ops" / "windows" / "reboot"
SENDER = REBOOT / "Send-WdContinuityAlert.ps1"
AGENT_LAUNCHER = REBOOT / "start-wd-agent.ps1"
TOOLS_LAUNCHER = REBOOT / "start-wd-tools-consumer.ps1"
DEPLOYER = REBOOT / "Deploy-WdRebootBundle.ps1"
VALID_UUID = "01a0a07b-ca98-71e1-90cb-d588435a2d8d"
DUMMY_GEN = "a" * 40
DUMMY_COMMIT = "f" * 40


def _available_shells() -> list[str]:
    shells: list[str] = []
    for name in ("powershell.exe", "pwsh.exe", "pwsh"):
        found = shutil.which(name)
        if found and found not in shells:
            shells.append(found)
    return shells


SHELLS = _available_shells()
shell_ids = {"ids": lambda s: Path(s).stem}
pytestmark = pytest.mark.skipif(not SHELLS, reason="PowerShell is required")


def _ps_literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _child_env() -> dict[str, str]:
    """Environment for a child shell, without the parent's module path.

    Each shell builds its own default module path when the variable is absent. A module
    path inherited from a PowerShell 7 parent makes a Windows PowerShell 5.1 child resolve
    the wrong Microsoft.PowerShell.Utility, and Get-FileHash is then not found.
    """
    return {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}


def _run_ps(shell: str, script: str, timeout: int = 45) -> subprocess.CompletedProcess[str]:
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_child_env(),
    )


def test_sender_progress_key_header_matches_hold_possible_implementation() -> None:
    text = SENDER.read_text(encoding="utf-8-sig")
    header = text.split("#>", 1)[0]
    assert "ProgressKey (optional, 64 lowercase hex)" in header
    assert "For reasons" in header and "other than hold_possible" in header
    assert "For" in header and "hold_possible, ProgressKey" in header
    assert "alone does not suppress a new send" in header
    assert "updated_at_utc, next_wakeup_utc" in header
    assert "changed checkpoint evidence" in header
    assert "spends another" in header and "ledger slot" in header
    # Old inaccurate blanket sentence must be gone.
    assert "When it is\n    given, the alert key uses it instead of CheckpointDigest" not in header
    assert "When it is\r\n    given, the alert key uses it instead of CheckpointDigest" not in header


@pytest.mark.parametrize("launcher", (AGENT_LAUNCHER, TOOLS_LAUNCHER), ids=("agent", "tools"))
def test_launcher_wiring_preserves_default_and_never_guesses_thread_id(launcher: Path) -> None:
    text = launcher.read_text(encoding="utf-8-sig")
    assert "[string] $AlertThreadId = ''" in text
    assert "function Resolve-WdOptionalAlertThreadId" in text
    assert "$PSBoundParameters.ContainsKey('AlertThreadId')" in text
    assert "Invoke-WdMindStartupRead -BundleRoot" in text
    assert "@mindOptionalAlertParams" in text
    # Must never derive AlertThreadId from saved conversation/thread files.
    assert "AlertThreadId = $savedConversation" not in text
    assert "AlertThreadId = $SupersededThreadId" not in text
    assert "AlertThreadId = $threadId" not in text


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize(
    "script_path",
    (SENDER, AGENT_LAUNCHER, TOOLS_LAUNCHER, DEPLOYER),
    ids=("sender", "agent_launcher", "tools_launcher", "deployer"),
)
def test_modified_ps1_scripts_parse_cleanly(shell: str, script_path: Path) -> None:
    ps = f"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
[void][Management.Automation.Language.Parser]::ParseFile({_ps_literal(str(script_path))}, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) {{ $errors | ForEach-Object {{ Write-Error $_ }}; exit 1 }}
Write-Output 'PARSE_OK'
"""
    res = _run_ps(shell, ps)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "PARSE_OK"


def _extract_and_call_resolver(
    shell: str,
    launcher: Path,
    *,
    supplied: bool,
    thread_id: str | None,
    lane: str,
) -> subprocess.CompletedProcess[str]:
    supplied_lit = "$true" if supplied else "$false"
    if thread_id is None:
        tid_expr = "$null"
    elif "\n" in thread_id:
        parts = thread_id.split("\n")
        tid_expr = "(" + " + [char]10 + ".join(_ps_literal(p) for p in parts) + ")"
    else:
        tid_expr = _ps_literal(thread_id)
    ps = f"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile({_ps_literal(str(launcher))}, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) {{ throw 'parse_error' }}
$fn = $ast.Find({{ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'Resolve-WdOptionalAlertThreadId' }}, $true)
if ($null -eq $fn) {{ throw 'resolver_missing' }}
. ([scriptblock]::Create($fn.Extent.Text))
$out = Resolve-WdOptionalAlertThreadId -Supplied {supplied_lit} -ThreadId {tid_expr} -Lane {_ps_literal(lane)}
[pscustomobject]@{{ value = $out }} | ConvertTo-Json -Compress
"""
    return _run_ps(shell, ps)


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize("launcher", (AGENT_LAUNCHER, TOOLS_LAUNCHER), ids=("agent", "tools"))
@pytest.mark.parametrize(
    "lane",
    ("codex-lead-1", "codex-tools-1", "fable-5", "claude-rco-1", "gemini-build-1", "grok-build-1"),
)
def test_resolver_omitted_returns_empty_for_all_lanes(
    shell: str, launcher: Path, lane: str
) -> None:
    res = _extract_and_call_resolver(shell, launcher, supplied=False, thread_id="", lane=lane)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["value"] == ""


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize("launcher", (AGENT_LAUNCHER, TOOLS_LAUNCHER), ids=("agent", "tools"))
@pytest.mark.parametrize("lane", ("codex-lead-1", "codex-tools-1"))
def test_resolver_accepts_explicit_lowercase_uuid_for_codex_lanes(
    shell: str, launcher: Path, lane: str
) -> None:
    res = _extract_and_call_resolver(
        shell, launcher, supplied=True, thread_id=VALID_UUID, lane=lane
    )
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["value"] == VALID_UUID


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize("launcher", (AGENT_LAUNCHER, TOOLS_LAUNCHER), ids=("agent", "tools"))
@pytest.mark.parametrize(
    "lane", ("fable-5", "claude-rco-1", "claude-rco-2", "gemini-build-1", "grok-build-1")
)
def test_resolver_rejects_non_codex_lane_when_supplied(
    shell: str, launcher: Path, lane: str
) -> None:
    res = _extract_and_call_resolver(
        shell, launcher, supplied=True, thread_id=VALID_UUID, lane=lane
    )
    assert res.returncode != 0
    assert "only supported for codex-lead-1 or codex-tools-1" in res.stderr


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize("launcher", (AGENT_LAUNCHER, TOOLS_LAUNCHER), ids=("agent", "tools"))
@pytest.mark.parametrize(
    "bad_tid",
    [
        None,
        "",
        "   ",
        VALID_UUID.upper(),
        f" {VALID_UUID}",
        f"{VALID_UUID} ",
        f"{VALID_UUID}\n",
        f"../{VALID_UUID}",
        "not-a-uuid",
        "01a0a07b-ca98-71e1-90cb-d588435a2d8g",
    ],
    ids=[
        "null",
        "empty",
        "spaces",
        "uppercase_uuid",
        "leading_space",
        "trailing_space",
        "trailing_newline",
        "path_traversal",
        "non_uuid",
        "non_hex_char",
    ],
)
def test_resolver_rejects_malformed_alert_thread_ids(
    shell: str, launcher: Path, bad_tid: str | None
) -> None:
    res = _extract_and_call_resolver(
        shell, launcher, supplied=True, thread_id=bad_tid, lane="codex-lead-1"
    )
    assert res.returncode != 0
    assert "lowercase UUID" in res.stderr


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize(
    ("agent", "tid", "expected_err"),
    [
        ("fable-5", VALID_UUID, "only supported for codex-lead-1 or codex-tools-1"),
        ("claude-rco-1", VALID_UUID, "only supported for codex-lead-1 or codex-tools-1"),
        ("codex-lead-1", "", "lowercase UUID"),
        ("codex-lead-1", VALID_UUID.upper(), "lowercase UUID"),
        ("codex-lead-1", "bad-thread", "lowercase UUID"),
    ],
)
def test_agent_launcher_cli_fails_closed_before_dryrun_on_invalid_alert_thread(
    shell: str, agent: str, tid: str, expected_err: str
) -> None:
    ps = (
        f"& {_ps_literal(str(AGENT_LAUNCHER))} "
        f"-Agent {_ps_literal(agent)} -DryRun -AlertThreadId {_ps_literal(tid)}"
    )
    res = _run_ps(shell, ps)
    assert res.returncode != 0
    assert expected_err in res.stderr


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize(
    "bad_tid",
    ["", "   ", VALID_UUID.upper(), "not-a-uuid", f"../{VALID_UUID}"],
)
def test_tools_launcher_cli_fails_closed_before_validate_only_on_invalid_alert_thread(
    shell: str, bad_tid: str
) -> None:
    ps = (
        f"& {_ps_literal(str(TOOLS_LAUNCHER))} "
        f"-Generation {_ps_literal(DUMMY_GEN)} -ValidateOnly -AlertThreadId {_ps_literal(bad_tid)}"
    )
    res = _run_ps(shell, ps)
    assert res.returncode != 0
    assert "lowercase UUID" in res.stderr


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize("supplied_tid", (None, VALID_UUID), ids=("omitted_default", "explicit_uuid"))
def test_launcher_splat_forwards_alert_thread_only_when_explicitly_supplied(
    shell: str, supplied_tid: str | None
) -> None:
    """Exercise the exact launcher splat pattern against a capturing spy."""
    if supplied_tid is None:
        setup = "$script:WdOptionalAlertThreadId = Resolve-WdOptionalAlertThreadId -Supplied $false -ThreadId '' -Lane 'codex-lead-1'"
    else:
        setup = f"$script:WdOptionalAlertThreadId = Resolve-WdOptionalAlertThreadId -Supplied $true -ThreadId {_ps_literal(supplied_tid)} -Lane 'codex-lead-1'"
    ps = f"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile({_ps_literal(str(AGENT_LAUNCHER))}, [ref]$tokens, [ref]$errors)
$fn = $ast.Find({{ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'Resolve-WdOptionalAlertThreadId' }}, $true)
. ([scriptblock]::Create($fn.Extent.Text))

function Invoke-WdMindStartupRead {{
  [CmdletBinding()]
  param(
    [Parameter(Mandatory)] [string] $BundleRoot,
    [Parameter(Mandatory)] [string] $ExpectedManifestHash,
    [Parameter(Mandatory)] [string] $Lane,
    [string] $Worktree = '',
    [string] $AlertThreadId = ''
  )
  return [pscustomobject]@{{
    had_alert_param = $PSBoundParameters.ContainsKey('AlertThreadId')
    alert_thread_id = $AlertThreadId
    lane = $Lane
  }}
}}

{setup}
$mindOptionalAlertParams = @{{}}
if ($script:WdOptionalAlertThreadId) {{ $mindOptionalAlertParams['AlertThreadId'] = $script:WdOptionalAlertThreadId }}
$r = Invoke-WdMindStartupRead -BundleRoot 'C:\\synthetic\\bundle' -ExpectedManifestHash ({_ps_literal('0' * 64)}) -Lane 'codex-lead-1' -Worktree 'C:\\synthetic\\wt' @mindOptionalAlertParams
$r | ConvertTo-Json -Compress
"""
    res = _run_ps(shell, ps)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    if supplied_tid is None:
        assert data["had_alert_param"] is False
        assert data["alert_thread_id"] == ""
    else:
        assert data["had_alert_param"] is True
        assert data["alert_thread_id"] == VALID_UUID


def test_deployer_wrapper_specs_cover_agent_lead_tools_and_tools_consumer() -> None:
    text = DEPLOYER.read_text(encoding="utf-8-sig")
    for expected in (
        "Name = 'start-wd-agent.ps1'; Target = 'start-wd-agent.ps1'; Kind = 'agent'; Agent = ''",
        "Name = 'start-wd-codex-lead.ps1'; Target = 'start-wd-agent.ps1'; Kind = 'agent'; Agent = 'codex-lead-1'",
        "Name = 'start-wd-codex-tools.ps1'; Target = 'start-wd-tools-consumer.ps1'; Kind = 'tools'; Agent = ''",
        "Name = 'start-wd-tools-consumer.ps1'; Target = 'start-wd-tools-consumer.ps1'; Kind = 'tools'; Agent = ''",
    ):
        assert expected in text


def _build_synthetic_wrapper_setup_ps(
    bundle_dir: Path,
    wrapper_dir: Path,
    target_path: Path,
    wrapper_path: Path,
    *,
    wrapper_kind: str,
    fixed_agent: str,
) -> str:
    manifest_path = bundle_dir / "deployment-manifest.json"
    pointer_path = wrapper_dir / "WD_REBOOT_STATE_CURRENT.json"
    return f"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile({_ps_literal(str(DEPLOYER))}, [ref]$tokens, [ref]$errors)
if ($errors.Count -ne 0) {{ throw 'deployer_parse_error' }}
$fn = $ast.Find({{ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'New-ForwardingWrapper' }}, $true)
if ($null -eq $fn) {{ throw 'New-ForwardingWrapper_missing' }}
. ([scriptblock]::Create($fn.Extent.Text))
$utf8 = New-Object Text.UTF8Encoding($false)
$manifestPath = {_ps_literal(str(manifest_path))}
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {{
  [IO.File]::WriteAllText($manifestPath, '{{"schema_version":1}}' + "`n", $utf8)
}}
$manifestHash = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash
$targetHash = (Get-FileHash -LiteralPath {_ps_literal(str(target_path))} -Algorithm SHA256).Hash
$pointer = [ordered]@{{
  source_commit = {_ps_literal(DUMMY_COMMIT)}
  final_commit = {_ps_literal(DUMMY_COMMIT)}
  manifest_sha256 = $manifestHash
  final_manifest_sha256 = $manifestHash
  active_bundle = {_ps_literal(str(bundle_dir))}
}}
[IO.File]::WriteAllText({_ps_literal(str(pointer_path))}, ($pointer | ConvertTo-Json -Compress), $utf8)
$wrapperText = New-ForwardingWrapper `
  -Target {_ps_literal(str(target_path))} `
  -ExpectedHash $targetHash `
  -ExpectedManifestHash $manifestHash `
  -WrapperKind {_ps_literal(wrapper_kind)} `
  -FixedAgent {_ps_literal(fixed_agent)} `
  -ExpectedFinalCommit {_ps_literal(DUMMY_COMMIT)} `
  -ExpectedFinalManifestHash $manifestHash
[IO.File]::WriteAllText({_ps_literal(str(wrapper_path))}, [string]$wrapperText, $utf8)
"""


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize(
    ("wrapper_name", "wrapper_kind", "fixed_agent"),
    [
        ("start-wd-agent.ps1", "agent", ""),
        ("start-wd-codex-lead.ps1", "agent", "codex-lead-1"),
        ("start-wd-codex-tools.ps1", "tools", ""),
        ("start-wd-tools-consumer.ps1", "tools", ""),
    ],
    ids=("agent", "lead", "codex_tools", "tools_consumer"),
)
def test_generated_wrappers_forward_alert_thread_only_when_supplied_and_preserve_raw_values(
    shell: str,
    tmp_path: Path,
    wrapper_name: str,
    wrapper_kind: str,
    fixed_agent: str,
) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    if wrapper_kind == "agent":
        target = bundle / "start-wd-agent.ps1"
        target.write_text(
            "[CmdletBinding()]\n"
            "param(\n"
            "  [Parameter(Mandatory)] [string] $Agent,\n"
            "  [switch] $DryRun,\n"
            "  [string] $AlertThreadId = ''\n"
            ")\n"
            "[pscustomobject]@{\n"
            "  agent = $Agent\n"
            "  had_alert_param = $PSBoundParameters.ContainsKey('AlertThreadId')\n"
            "  alert_thread_id = $AlertThreadId\n"
            "  bound_keys = @($PSBoundParameters.Keys | Sort-Object)\n"
            "}\n",
            encoding="utf-8",
        )
        base_args = "-DryRun" if fixed_agent else "-Agent 'codex-lead-1' -DryRun"
        expected_agent = fixed_agent or "codex-lead-1"
        expected_default_keys = ["Agent", "DryRun"]
        expected_with_keys = ["Agent", "AlertThreadId", "DryRun"]
    else:
        target = bundle / "start-wd-tools-consumer.ps1"
        target.write_text(
            "[CmdletBinding()]\n"
            "param(\n"
            "  [string] $ConfigPath = '',\n"
            "  [Parameter(Mandatory)] [string] $Generation,\n"
            "  [switch] $ValidateOnly,\n"
            "  [string] $AlertThreadId = ''\n"
            ")\n"
            "[pscustomobject]@{\n"
            "  generation = $Generation\n"
            "  had_alert_param = $PSBoundParameters.ContainsKey('AlertThreadId')\n"
            "  alert_thread_id = $AlertThreadId\n"
            "  bound_keys = @($PSBoundParameters.Keys | Sort-Object)\n"
            "}\n",
            encoding="utf-8",
        )
        base_args = f"-Generation {_ps_literal(DUMMY_GEN)} -ValidateOnly"
        expected_agent = None
        expected_default_keys = ["Generation", "ValidateOnly"]
        expected_with_keys = ["AlertThreadId", "Generation", "ValidateOnly"]

    wrapper = tmp_path / wrapper_name
    setup = _build_synthetic_wrapper_setup_ps(
        bundle,
        tmp_path,
        target,
        wrapper,
        wrapper_kind=wrapper_kind,
        fixed_agent=fixed_agent,
    )
    ps = setup + f"""
$omitted = & {_ps_literal(str(wrapper))} {base_args}
$explicit = & {_ps_literal(str(wrapper))} {base_args} -AlertThreadId {_ps_literal(VALID_UUID)}
$emptyVal = & {_ps_literal(str(wrapper))} {base_args} -AlertThreadId ''
$spacesVal = & {_ps_literal(str(wrapper))} {base_args} -AlertThreadId '   '
$upperVal = & {_ps_literal(str(wrapper))} {base_args} -AlertThreadId {_ps_literal(VALID_UUID.upper())}
[ordered]@{{
  omitted = $omitted
  explicit = $explicit
  empty_val = $emptyVal
  spaces_val = $spacesVal
  upper_val = $upperVal
}} | ConvertTo-Json -Compress -Depth 5
"""
    res = _run_ps(shell, ps)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)

    assert data["omitted"]["had_alert_param"] is False
    assert data["omitted"]["alert_thread_id"] == ""
    assert data["omitted"]["bound_keys"] == expected_default_keys

    assert data["explicit"]["had_alert_param"] is True
    assert data["explicit"]["alert_thread_id"] == VALID_UUID
    assert data["explicit"]["bound_keys"] == expected_with_keys

    # Malformed/blank inputs must be forwarded verbatim so the launcher fails closed.
    assert data["empty_val"]["had_alert_param"] is True
    assert data["empty_val"]["alert_thread_id"] == ""
    assert data["spaces_val"]["had_alert_param"] is True
    assert data["spaces_val"]["alert_thread_id"] == "   "
    assert data["upper_val"]["had_alert_param"] is True
    assert data["upper_val"]["alert_thread_id"] == VALID_UUID.upper()

    if expected_agent is not None:
        for case in ("omitted", "explicit", "empty_val", "spaces_val", "upper_val"):
            assert data[case]["agent"] == expected_agent
    else:
        for case in ("omitted", "explicit", "empty_val", "spaces_val", "upper_val"):
            assert data[case]["generation"] == DUMMY_GEN


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
def test_generated_wrapper_param_sets_match_real_launchers_and_exclude_non_target_kinds(
    shell: str, tmp_path: Path
) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    dummy_target = bundle / "dummy.ps1"
    dummy_target.write_text("param()\n", encoding="utf-8")
    manifest = bundle / "deployment-manifest.json"
    manifest.write_text('{"schema_version":1}\n', encoding="utf-8")
    ps = f"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile({_ps_literal(str(DEPLOYER))}, [ref]$tokens, [ref]$errors)
$fn = $ast.Find({{ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'New-ForwardingWrapper' }}, $true)
. ([scriptblock]::Create($fn.Extent.Text))
function Get-ParamNames([string]$sourceText) {{
  $t = $null; $e = $null
  $a = [Management.Automation.Language.Parser]::ParseInput($sourceText, [ref]$t, [ref]$e)
  if ($e.Count -ne 0) {{ throw 'parse_error' }}
  return @($a.ParamBlock.Parameters | ForEach-Object {{ $_.Name.VariablePath.UserPath }} | Sort-Object)
}}
function Get-FileParamNames([string]$filePath) {{
  $t = $null; $e = $null
  $a = [Management.Automation.Language.Parser]::ParseFile($filePath, [ref]$t, [ref]$e)
  if ($e.Count -ne 0) {{ throw 'parse_error' }}
  return @($a.ParamBlock.Parameters | ForEach-Object {{ $_.Name.VariablePath.UserPath }} | Sort-Object)
}}
$h = (Get-FileHash -LiteralPath {_ps_literal(str(dummy_target))} -Algorithm SHA256).Hash
$mh = (Get-FileHash -LiteralPath {_ps_literal(str(manifest))} -Algorithm SHA256).Hash
$common = @{{
  Target = {_ps_literal(str(dummy_target))}
  ExpectedHash = $h
  ExpectedManifestHash = $mh
  ExpectedFinalCommit = {_ps_literal(DUMMY_COMMIT)}
  ExpectedFinalManifestHash = $mh
}}
[ordered]@{{
  real_agent = Get-FileParamNames {_ps_literal(str(AGENT_LAUNCHER))}
  real_tools = Get-FileParamNames {_ps_literal(str(TOOLS_LAUNCHER))}
  wrap_agent = Get-ParamNames (New-ForwardingWrapper @common -WrapperKind agent -FixedAgent '')
  wrap_lead = Get-ParamNames (New-ForwardingWrapper @common -WrapperKind agent -FixedAgent 'codex-lead-1')
  wrap_tools = Get-ParamNames (New-ForwardingWrapper @common -WrapperKind tools -FixedAgent '')
  wrap_fleet = Get-ParamNames (New-ForwardingWrapper @common -WrapperKind fleet -FixedAgent '')
  wrap_supervisor = Get-ParamNames (New-ForwardingWrapper @common -WrapperKind supervisor -FixedAgent '')
  wrap_grok = Get-ParamNames (New-ForwardingWrapper @common -WrapperKind grok -FixedAgent '')
}} | ConvertTo-Json -Compress -Depth 4
"""
    res = _run_ps(shell, ps)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["wrap_agent"] == data["real_agent"]
    assert data["wrap_lead"] == [p for p in data["real_agent"] if p != "Agent"]
    assert data["wrap_tools"] == data["real_tools"]
    assert "AlertThreadId" in data["wrap_agent"]
    assert "AlertThreadId" in data["wrap_lead"]
    assert "AlertThreadId" in data["wrap_tools"]
    assert "AlertThreadId" not in data["wrap_fleet"]
    assert "AlertThreadId" not in data["wrap_supervisor"]
    assert "AlertThreadId" not in data["wrap_grok"]


@pytest.mark.parametrize("shell", SHELLS, **shell_ids)
@pytest.mark.parametrize(
    ("wrapper_name", "wrapper_kind", "fixed_agent", "invoke_args", "expected_err"),
    [
        (
            "start-wd-agent.ps1",
            "agent",
            "",
            ["-Agent", "codex-lead-1", "-DryRun", "-AlertThreadId", ""],
            "lowercase UUID",
        ),
        (
            "start-wd-agent.ps1",
            "agent",
            "",
            ["-Agent", "codex-lead-1", "-DryRun", "-AlertThreadId", VALID_UUID.upper()],
            "lowercase UUID",
        ),
        (
            "start-wd-agent.ps1",
            "agent",
            "",
            ["-Agent", "fable-5", "-DryRun", "-AlertThreadId", VALID_UUID],
            "only supported for codex-lead-1 or codex-tools-1",
        ),
        (
            "start-wd-codex-lead.ps1",
            "agent",
            "codex-lead-1",
            ["-DryRun", "-AlertThreadId", ""],
            "lowercase UUID",
        ),
        (
            "start-wd-codex-lead.ps1",
            "agent",
            "codex-lead-1",
            ["-DryRun", "-AlertThreadId", "   "],
            "lowercase UUID",
        ),
        (
            "start-wd-codex-lead.ps1",
            "agent",
            "codex-lead-1",
            ["-DryRun", "-AlertThreadId", "bad-thread"],
            "lowercase UUID",
        ),
        (
            "start-wd-fable-5.ps1",
            "agent",
            "fable-5",
            ["-DryRun", "-AlertThreadId", VALID_UUID],
            "only supported for codex-lead-1 or codex-tools-1",
        ),
        (
            "start-wd-claude-rco.ps1",
            "agent",
            "claude-rco-1",
            ["-DryRun", "-AlertThreadId", VALID_UUID],
            "only supported for codex-lead-1 or codex-tools-1",
        ),
        (
            "start-wd-codex-tools.ps1",
            "tools",
            "",
            ["-Generation", DUMMY_GEN, "-ValidateOnly", "-AlertThreadId", ""],
            "lowercase UUID",
        ),
        (
            "start-wd-codex-tools.ps1",
            "tools",
            "",
            ["-Generation", DUMMY_GEN, "-ValidateOnly", "-AlertThreadId", VALID_UUID.upper()],
            "lowercase UUID",
        ),
        (
            "start-wd-tools-consumer.ps1",
            "tools",
            "",
            ["-Generation", DUMMY_GEN, "-ValidateOnly", "-AlertThreadId", "   "],
            "lowercase UUID",
        ),
        (
            "start-wd-tools-consumer.ps1",
            "tools",
            "",
            ["-Generation", DUMMY_GEN, "-ValidateOnly", "-AlertThreadId", f"../{VALID_UUID}"],
            "lowercase UUID",
        ),
    ],
    ids=[
        "agent_empty_tid",
        "agent_upper_tid",
        "agent_non_codex_lane",
        "lead_empty_tid",
        "lead_spaces_tid",
        "lead_bad_tid",
        "fable_fixed_rejected",
        "rco1_fixed_rejected",
        "codex_tools_empty_tid",
        "codex_tools_upper_tid",
        "tools_consumer_spaces_tid",
        "tools_consumer_traversal_tid",
    ],
)
def test_generated_wrappers_fail_closed_end_to_end_against_real_launchers(
    shell: str,
    tmp_path: Path,
    wrapper_name: str,
    wrapper_kind: str,
    fixed_agent: str,
    invoke_args: list[str],
    expected_err: str,
) -> None:
    """Copy the real launcher into a synthetic temp bundle (no deployment) and invoke
    the generated wrapper via -File to verify end-to-end fail-closed refusal."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    src = AGENT_LAUNCHER if wrapper_kind == "agent" else TOOLS_LAUNCHER
    target = bundle / src.name
    shutil.copyfile(src, target)
    wrapper = tmp_path / wrapper_name
    setup = _build_synthetic_wrapper_setup_ps(
        bundle,
        tmp_path,
        target,
        wrapper,
        wrapper_kind=wrapper_kind,
        fixed_agent=fixed_agent,
    )
    gen = _run_ps(shell, setup)
    assert gen.returncode == 0, gen.stderr

    res = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(wrapper), *invoke_args],
        capture_output=True,
        text=True,
        timeout=45,
        env=_child_env(),
    )
    assert res.returncode != 0
    assert expected_err in res.stderr
