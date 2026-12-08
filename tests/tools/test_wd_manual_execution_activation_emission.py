# SPDX-License-Identifier: Apache-2.0
"""Cold approval emission and admission fixtures, never an installer/executor run.

During file-disjoint development WD_TEST_MANUAL_EMITTER_SOURCE may select the
owner's exact Source file. CI defaults to this repository's installer. A selected
Source digest is emitted with every result; a missing helper fails setup, never
counts as a successful negative. WD_TEST_EMITTER_MUTANT selects one in-memory
binding mutation for a separate RED run of the same unmodified test assertions.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "ops/windows/reboot"
SOURCE = "a" * 40
DEFINITION_HASH = "B" * 64
TOOLS = ["tools/merge_with_bridge_receipt.py", "tools/write_bridge_consensus_merge_receipt.py"]
ACTIVATION = dict(schema="wd.bridge-manual-execution-activation.v1", enabled=True,
                  source_commit=SOURCE, definition_sha256=DEFINITION_HASH,
                  agent="codex-tools-1", tools=TOOLS, approval_reference_sha256="C" * 64)
DEFINITION = dict(schema="wd.bridge-code-package.v1", python_files=TOOLS, manual_execution_capability=dict(
    schema="wd.bridge-manual-execution.v1", invocation_marker="--wd-manual-execution",
    entrypoints=dict(merge=TOOLS[0], receipt=TOOLS[1])))
DEFINITION.update(wheel_store_relative="wheels", python_site_relative="site")

# Each replacement removes precisely one binding guard, without altering
# fixtures or test assertions. These are opt-in mutation inputs, not fallbacks.
MUTANTS = {
    "MUT_SOURCE_BINDING": ("$record.source_commit -cne $SourceCommit", "$false"),
    "MUT_DEFINITION_BINDING": ("$record.definition_sha256 -cne $DefinitionHash", "$false"),
    "MUT_APPROVAL_REFERENCE": (r"$record.approval_reference_sha256 -cnotmatch '\A[0-9A-Fa-f]{64}\z'", "$false"),
    "MUT_ENABLED_NATIVE_BOOL": ("$record.enabled -isnot [bool] -or $record.enabled -ne $true", "$false"),
    "MUT_TOOL_BINDING": ("(@($record.tools | Sort-Object) -join ',') -cne ($manualPaths -join ',')", "$false"),
    "MUT_FLEET_ACTOR_BINDING": ("$record.agent -cnotin $FleetAgentNames", "$false"),
    "MUT_AGENT_ALLOWLIST": ("$record.agent -cnotin $agents", "$false"),
    "MUT_SCHEMA_BINDING": ("$record.schema -cne 'wd.bridge-manual-execution-activation.v1'", "$false"),
    "MUT_CLOSED_FIELDS": ("($names -join ',') -cne 'agent,approval_reference_sha256,definition_sha256,enabled,schema,source_commit,tools'", "$false"),
    "MUT_DUPLICATE_JSON": ("-not [WaggleDance.BridgeSnapshotDeltaV1.JsonContractValidator]::IsValid($Text)", "$false"),
}

ADMISSION_MUTANTS = {
    "MUT_ADMISSION_ANCHOR": ("$expected.ToUpperInvariant() -cne $ManifestHash", "$false"),
    "MUT_ADMISSION_RUNTIME": (
        "-not [IO.Path]::GetFullPath($value).TrimEnd('\\').Equals($runtimeFull, [StringComparison]::OrdinalIgnoreCase)", "$false"),
    "MUT_ADMISSION_DUPLICATE_OPTION": ("$options.ContainsKey($name) -or ", "$false -or "),
    "MUT_ADMISSION_UNKNOWN_OPTION": ("($name -cnotin $valued -and $name -cnotin $flags)", "$false"),
    "MUT_ADMISSION_FLAG_VALUE": ("$split.Count -ne 1", "$false"),
    "MUT_ADMISSION_ANCHOR_REASON": (
        "throw 'manual bridge execution requires the matching external deployment manifest anchor'", "throw 'MUTANT_WRONG_REASON'"),
    "MUT_ADMISSION_ACTOR_REASON": (
        "throw 'manual bridge execution activation binding is invalid'", "throw 'MUTANT_WRONG_REASON'"),
    "MUT_ADMISSION_RUNTIME_REASON": (
        "throw 'manual bridge execution runtime source differs from the inherited context'", "throw 'MUTANT_WRONG_REASON'"),
    "MUT_ADMISSION_DUPLICATE_REASON": (
        "throw 'manual bridge execution refuses duplicate or unknown options'", "throw 'MUTANT_WRONG_REASON'"),
    "MUT_ADMISSION_UNKNOWN_REASON": (
        "throw 'manual bridge execution refuses duplicate or unknown options'", "throw 'MUTANT_WRONG_REASON'"),
    "MUT_ADMISSION_FLAG_REASON": (
        "throw 'manual bridge execution flag cannot have a value'", "throw 'MUTANT_WRONG_REASON'"),
}
READ_MUTANTS = {
    "MUT_APPROVAL_OPENED_HANDLE_BINDING": (
        "$openedPath.Substring(4).Equals($full, [StringComparison]::OrdinalIgnoreCase)", "$true"),
}


@pytest.fixture(scope="session", params=["powershell", "pwsh"])
def shell(request):
    if os.name != "nt":
        pytest.skip("PowerShell admission parity needs Windows")
    path = (os.environ.get("WD_TEST_PWSH") if request.param == "pwsh" else None) or shutil.which(request.param)
    if path is None and request.param == "pwsh":
        installed = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "PowerShell/7/pwsh.exe"
        path = str(installed) if installed.is_file() else None
    if path is None and request.param == "pwsh":
        installed = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WindowsApps/Microsoft.PowerShell_8wekyb3d8bbwe/pwsh.exe"
        path = str(installed) if installed.is_file() else None
    if path is None:
        pytest.skip(f"{request.param} unavailable")
    try:
        version = subprocess.run([path, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                                  "$PSVersionTable.PSVersion.Major"], capture_output=True, text=True, timeout=15)
    except OSError as exc:
        # Host absence/access denial is NOT parity proof. Report it visibly;
        # reviewers must run the required shell in an eligible environment.
        pytest.skip(f"{request.param} host cannot execute: {type(exc).__name__}")
    assert version.returncode == 0 and version.stdout.strip() == ("7" if request.param == "pwsh" else "5")
    return path


def _quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _invoke(shell, tmp_path, *, text=None, admit=False, omit=False, tail=None,
            anchor="D" * 64, actor="codex-tools-1", runtime_alias=None, fleet=None,
            existing="same", main_flow=False, missing_supervisor=False, approval_bytes=None,
            hide_hash_cmdlet=False, redirect_open=False):
    source = Path(os.environ.get("WD_TEST_MANUAL_EMITTER_SOURCE", str(OPS / "Deploy-WdRebootBundle.ps1")))
    before = source.read_bytes()
    fixture = tmp_path / "fixture.json"
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    audit = tmp_path / ".codex-audit"
    audit.mkdir(exist_ok=True)
    fixture.write_text(json.dumps(dict(text=json.dumps(ACTIVATION) if text is None else text,
        definition=DEFINITION, admit=admit, omit=omit, tail=tail or [], existing=existing,
        main_flow=main_flow, missing_supervisor=missing_supervisor,
        read_approval=approval_bytes is not None, hide_hash_cmdlet=hide_hash_cmdlet,
        redirect_open=redirect_open,
        fleet=["codex-tools-1"] if fleet is None else fleet,
        mutant=os.environ.get("WD_TEST_EMITTER_MUTANT", ""))), encoding="utf-8")
    if approval_bytes is not None:
        (tmp_path / "approval.json").write_bytes(approval_bytes)
    if redirect_open:
        alternate = copy.deepcopy(ACTIVATION)
        alternate["approval_reference_sha256"] = "F" * 64
        (tmp_path / "other-approval.json").write_bytes(json.dumps(alternate).encode("utf-8"))
    script = tmp_path / "probe.ps1"
    script.write_text("$ErrorActionPreference='Stop'\n" +
        f"$source={_quote(source)}\n$fixture={_quote(fixture)}\n" +
        f". {_quote(ROOT / '.agent-bridge/bin/BridgeLogReader.ps1')}\n" +
        f". {_quote(OPS / 'BridgeCodeContext.ps1')}\n" +
        "$f=Get-Content -LiteralPath $fixture -Raw|ConvertFrom-Json\n"
        "$tokens=$null;$errors=$null\n"
        "$ast=[Management.Automation.Language.Parser]::ParseFile($source,[ref]$tokens,[ref]$errors)\n"
        "if($errors.Count){throw 'EMITTER_PARSE_FAILED'}\n"
        "$defs=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.FunctionDefinitionAst]},$true))\n"
        "$helper=@($defs|Where-Object {$_.Name -ceq 'ConvertFrom-WdManualExecutionApprovalRecord'})\n"
        "$binding=@($defs|Where-Object {$_.Name -ceq 'Assert-WdManualExecutionManifestBinding'})\n"
        "if($helper.Count -ne 1 -or $binding.Count -ne 1){throw 'EMITTER_HELPER_MISSING'}\n"
        "$body=$helper[0].Extent.Text\n" +
        "$mutations=ConvertFrom-Json -InputObject " + _quote(json.dumps(MUTANTS)) + "\n"
        "if($f.mutant -and $mutations.PSObject.Properties[[string]$f.mutant]){\n"
        " $m=$mutations.PSObject.Properties[[string]$f.mutant]\n"
        " if($null -eq $m -or ([regex]::Matches($body,[regex]::Escape([string]$m.Value[0]))).Count -ne 1){throw 'MUTATION_NOT_EXACT'}\n"
        " $body=$body.Replace([string]$m.Value[0],[string]$m.Value[1])\n}\n"
        ". ([scriptblock]::Create($body))\n"
        ". ([scriptblock]::Create($binding[0].Extent.Text))\n" +
        "$readMutations=ConvertFrom-Json -InputObject " + _quote(json.dumps(READ_MUTANTS)) + "\n"
        "foreach($name in @('Read-WdManualExecutionApprovalText','Assert-WdPathWithoutReparse','Resolve-FullPath')){\n"
        " $def=@($defs|Where-Object {$_.Name -ceq $name});if($def.Count -ne 1){throw 'READER_HELPER_MISSING'}\n"
        " $readBody=$def[0].Extent.Text\n"
        " if($name -ceq 'Read-WdManualExecutionApprovalText'){\n"
        "  if($f.redirect_open){\n"
        # Deterministic I/O fault injection models ancestor redirection between
        # validation and File.Open. It opens a REAL alternate file/handle, with
        # no actual rename/junction, Source write, or replacement of the guard.
        "   $open='[IO.File]::Open($full, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)'\n"
        "   if(([regex]::Matches($readBody,[regex]::Escape($open))).Count -ne 1){throw 'OPEN_INJECTION_NOT_EXACT'}\n"
        "   $readBody=$readBody.Replace($open," + _quote(
            "[IO.File]::Open(" + _quote(tmp_path / "other-approval.json") +
            ", [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)") + ")\n"
        "  }\n"
        "  if($f.mutant -and $readMutations.PSObject.Properties[[string]$f.mutant]){\n"
        "   $m=$readMutations.PSObject.Properties[[string]$f.mutant].Value\n"
        "   if(([regex]::Matches($readBody,[regex]::Escape([string]$m[0]))).Count -ne 1){throw 'READ_MUTATION_NOT_EXACT'}\n"
        "   $readBody=$readBody.Replace([string]$m[0],[string]$m[1])\n"
        "  }\n"
        " }\n"
        " . ([scriptblock]::Create($readBody))\n}\n" +
        "$admissionMutations=ConvertFrom-Json -InputObject " + _quote(json.dumps(ADMISSION_MUTANTS)) + "\n"
        "if($f.mutant -and $admissionMutations.PSObject.Properties[[string]$f.mutant]){\n"
        " $guard='function Assert-WdBridgeManualExecution {'+(Get-Command Assert-WdBridgeManualExecution).Definition+'}'\n"
        " $m=$admissionMutations.PSObject.Properties[[string]$f.mutant].Value\n"
        " if(([regex]::Matches($guard,[regex]::Escape([string]$m[0]))).Count -ne 1){throw 'ADMISSION_MUTATION_NOT_EXACT'}\n"
        " . ([scriptblock]::Create($guard.Replace([string]$m[0],[string]$m[1])))\n}\n"
        "if($f.mutant -and -not $mutations.PSObject.Properties[[string]$f.mutant] -and -not $admissionMutations.PSObject.Properties[[string]$f.mutant] -and -not $readMutations.PSObject.Properties[[string]$f.mutant] -and $f.mutant -cnotin @('MUT_MAIN_PREWRITE_VALIDATION','MUT_DEFAULT_SUPERVISOR_READ')){throw 'UNKNOWN_MUTANT'}\n"
        # Digest real bytes with .NET, independent of PS5 module auto-discovery.
        "function Get-ProbeSha([string]$path){$s=[Security.Cryptography.SHA256]::Create();try{[BitConverter]::ToString($s.ComputeHash([IO.File]::ReadAllBytes($path))).Replace('-','')}finally{$s.Dispose()}}\n"
        "function Get-ProbeFiles { @(Get-ChildItem -LiteralPath $PSScriptRoot -Recurse -File|Sort-Object FullName|ForEach-Object {$_.FullName+'='+ (Get-ProbeSha $_.FullName)}) -join '|' }\n"
        "if($f.hide_hash_cmdlet){function Get-FileHash {throw 'HASH_CMDLET_MUST_NOT_BE_USED'}}\n"
        "$manifestObject=[ordered]@{source_commit='" + SOURCE + "'}\n"
        "$head='" + SOURCE + "';$branch='synthetic';$upstream='synthetic';$sourceHashes=@{}\n"
        "$bridgeCodeDefinition=$f.definition;$bridgeCodePackage=@{Hash='" + DEFINITION_HASH + "'}\n"
        "$bridgePython=@{Path='inert';Sha256=('E'*64)};$bridgePythonStage=@{Wheels=@{};Site=@{}}\n"
        "$definitionHash='" + DEFINITION_HASH + "';$manifestHash=('D'*64)\n"
        "$before=Get-ProbeFiles;$script:sideEffects=@();$manualActivation=$null\n"
        "try {\n"
        " if($f.read_approval){$f.text=Read-WdManualExecutionApprovalText -Path (Join-Path $PSScriptRoot 'approval.json')}\n"
        " if($f.main_flow){\n"
        # Real enclosing main statement slice, from initialization through its
        # FIRST staging side effect. Never evaluate the rest of the installer.
        "  $start=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Left.Extent.Text -ceq '$manualFleetAgents'},$true)|Where-Object {$_.Parent -is [Management.Automation.Language.StatementBlockAst] -and $_.Parent.Parent -is [Management.Automation.Language.TryStatementAst]})\n"
        "  $stop=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Left.Extent.Text -ceq '$bridgePythonStage'},$true))\n"
        "  if($start.Count -ne 1 -or $stop.Count -ne 1){throw 'MAIN_SLICE_NOT_EXACT'}\n"
        # The staging assignment may sit inside one try/finally that releases
        # the pinned build Python; end the slice at that whole statement, which
        # must be a sibling of the start. Any other nesting fails closed.
        "  $stopStatement=$stop[0]\n"
        "  if($stopStatement.Parent -ne $start[0].Parent){\n"
        "   $tryStatement=$stopStatement.Parent.Parent\n"
        "   if(-not ($stopStatement.Parent -is [Management.Automation.Language.StatementBlockAst] -and $tryStatement -is [Management.Automation.Language.TryStatementAst] -and $tryStatement.Body -eq $stopStatement.Parent -and $tryStatement.CatchClauses.Count -eq 0 -and $tryStatement.Parent -eq $start[0].Parent)){throw 'MAIN_SLICE_NOT_EXACT'}\n"
        "   $stopStatement=$tryStatement\n"
        "  }\n"
        "  if($stopStatement.Extent.StartOffset -le $start[0].Extent.StartOffset){throw 'MAIN_SLICE_NOT_EXACT'}\n"
        "  $main=$ast.Extent.Text.Substring($start[0].Extent.StartOffset,$stopStatement.Extent.EndOffset-$start[0].Extent.StartOffset)\n"
        "  if($f.mutant -ceq 'MUT_DEFAULT_SUPERVISOR_READ'){\n"
        "   if(([regex]::Matches($main,[regex]::Escape('$manualFleetAgents = @()'))).Count -ne 1){throw 'MAIN_MUTATION_NOT_EXACT'}\n"
        "   $main=$main.Replace('$manualFleetAgents = @()','$manualFleetAgents = @([string]$materializedFleet.tools_supervisor.agent)')\n"
        "  }\n"
        "  if($f.mutant -ceq 'MUT_MAIN_PREWRITE_VALIDATION'){\n"
        "   $conversion=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Extent.Text -match '^\\$manualActivation\\s*=\\s*ConvertFrom-WdManualExecutionApprovalRecord'},$true))\n"
        "   if($conversion.Count -ne 1 -or -not $main.Contains($conversion[0].Extent.Text)){throw 'MAIN_MUTATION_NOT_EXACT'}\n"
        "   $main=$main.Replace($conversion[0].Extent.Text,'$manualActivation = $null')\n"
        "  }\n"
        "  $materializedFleet=[pscustomobject]@{lanes=@([pscustomobject]@{agent='codex-tools-1'});bridge_python=[pscustomobject]@{executable='inert'}}\n"
        "  if(-not $f.missing_supervisor){$materializedFleet|Add-Member tools_supervisor ([pscustomobject]@{agent='codex-tools-1'})}\n" +
        f"  $toolsBootstrapSource={_quote(ROOT / '.agent-bridge/bin')}\n" +
        "  $materializationRoot=Join-Path $PSScriptRoot 'never-created-stage';$WheelSource='inert'\n"
        # No host stage or host trust: the slice resolves the bridge Python
        # through the stub below and opens no pinned executable handle.
        "  $hostStage=$null;$hostTrust=$null\n"
        "  $manualApprovalText=if($f.omit){$null}else{$f.text}\n"
        "  function Resolve-WdBridgePythonExecutable {param($ConfiguredPath) @{Path='inert';Sha256=('E'*64)}}\n"
        "  function Install-WdBridgePythonSite {param($Definition,$PythonExecutable,$WheelDirectory,$SiteDirectory,$WorkDirectory,$WheelSource) $script:sideEffects+= 'dependency_staging';throw 'STAGING_BOUNDARY_REACHED'}\n"
        "  Set-StrictMode -Version Latest\n"
        "  . ([scriptblock]::Create($main)) 6>$null\n"
        "  throw 'MAIN_BOUNDARY_NOT_REACHED'\n"
        " }\n"
        " if(-not $f.omit){$manualActivation=ConvertFrom-WdManualExecutionApprovalRecord -Text $f.text -SourceCommit $head -DefinitionHash $definitionHash -Definition $f.definition -FleetAgentNames @($f.fleet)}\n"
        # Execute only the real manifest assignment and its adjacent activation
        # conditional from the installer AST, never its top-level install flow.
        " $assign=@($ast.EndBlock.Statements|Where-Object {$_.Extent.Text -match '^\\$manifestObject\\s*='})\n"
        " $wire=@($ast.EndBlock.Statements|Where-Object {$_.Extent.Text -match '^if\\s*\\(\\$null -ne \\$manualActivation\\)'})\n"
        # Main code lives in a top-level try block, so FindAll is required.
        " if($assign.Count -eq 0){$assign=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Left.Extent.Text -ceq '$manifestObject'},$true))}\n"
        " if($wire.Count -eq 0){$wire=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.IfStatementAst] -and $n.Extent.Text -match '^if\\s*\\(\\$null -ne \\$manualActivation\\)'},$true))}\n"
        " if($assign.Count -ne 1 -or $wire.Count -ne 1){throw 'MANIFEST_WIRING_MISSING'}\n"
        " . ([scriptblock]::Create($assign[0].Extent.Text));. ([scriptblock]::Create($wire[0].Extent.Text))\n"
        " $deployment=$manifestObject|ConvertTo-Json -Depth 10|ConvertFrom-Json\n"
        " $existing=$deployment|ConvertTo-Json -Depth 10|ConvertFrom-Json\n"
        " if($f.existing -ceq 'missing'){$existing.PSObject.Properties.Remove('manual_execution')}\n"
        " if($f.existing -ceq 'different'){$existing.manual_execution.approval_reference_sha256=('F'*64)}\n"
        " Assert-WdManualExecutionManifestBinding -Deployment $existing -ExpectedActivation $manualActivation -SourceCommit $head -DefinitionHash $definitionHash -Definition $f.definition -FleetAgentNames @($f.fleet)\n"
        " if($f.admit){\n"
        "  $argv=@('--wd-manual-execution','17','--expected-head',('a'*40),'--expected-base-sha',('b'*40),'--from-agent','codex-tools-1','--repo','Ahkeratmehilaiset/waggledance-swarm','--out-dir',(Join-Path $PSScriptRoot '.codex-audit/receipt'),'--consensus-proposal-id','synthetic','--bridge-task-id','synthetic/task','--json')+@($f.tail)\n"
        # Isolate flag-value rejection from duplicate-option rejection.
        "  if(@($f.tail) -ccontains '--json=true'){$argv=@($argv|Where-Object {$_ -cne '--json'})}\n"
        "  $null=Assert-WdBridgeManualExecution -Deployment $deployment -Definition $f.definition -DefinitionHash $definitionHash -ManifestHash $manifestHash -Tool 'tools/merge_with_bridge_receipt.py' -Arguments $argv -RuntimeRoot (Join-Path $PSScriptRoot 'runtime')\n"
        " }\n"
        " $out=@{accepted=$true;record=$manualActivation;has_activation=($null -ne $deployment.PSObject.Properties['manual_execution'])}\n"
        "}catch{$types=@();$cause=$_.Exception;while($null -ne $cause){$types+=$cause.GetType().FullName;$cause=$cause.InnerException};$out=@{accepted=$false;reason=$_.Exception.Message;error_types=$types}}\n"
        "$after=Get-ProbeFiles;if($before -cne $after){throw 'UNEXPECTED_WRITE'}\n"
        "$out.side_effects=@($script:sideEffects);$out.main_record=$manualActivation\n"
        "$out.source_sha256=Get-ProbeSha $source;$out.executor_ran=$false;$out.ps_version=$PSVersionTable.PSVersion.ToString()\n"
        "$out|ConvertTo-Json -Depth 10 -Compress\n", encoding="utf-8")
    env = dict(os.environ)
    env.update(WD_REBOOT_EXPECTED_MANIFEST_HASH=anchor, AGENT_BRIDGE_AGENT=actor,
               AGENT_BRIDGE_RUNTIME_ROOT=str(runtime), AGENT_BRIDGE_ROOT=runtime_alias or str(runtime))
    run = subprocess.run([shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                          "-File", str(script)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=45)
    assert run.returncode == 0, run.stdout + run.stderr
    assert source.read_bytes() == before
    result = json.loads(run.stdout)
    assert result["source_sha256"] == hashlib.sha256(before).hexdigest().upper()
    assert result["executor_ran"] is False
    assert int(result["ps_version"].split(".")[0]) == (7 if Path(shell).stem.lower() == "pwsh" else 5)
    return result


def test_emitted_approval_reaches_unchanged_admission_without_executor(shell, tmp_path):
    result = _invoke(shell, tmp_path, admit=True)
    assert result["accepted"], result
    assert result["record"] == ACTIVATION and result["has_activation"]


def test_real_source_hash_does_not_depend_on_hash_cmdlet(shell, tmp_path):
    result = _invoke(shell, tmp_path, admit=True, hide_hash_cmdlet=True)
    assert result["accepted"], result


@pytest.mark.parametrize("suffix", ["", "\n"], ids=["valid64", "trailing_lf"])
def test_approval_reference_requires_exact_64_hex_and_no_final_lf(shell, tmp_path, suffix):
    record = copy.deepcopy(ACTIVATION)
    record["approval_reference_sha256"] += suffix
    result = _invoke(shell, tmp_path, text=json.dumps(record))
    if suffix:
        assert not result["accepted"], result
        assert result["reason"] == "manual execution approval binding or field type is invalid", result
        assert result["side_effects"] == []
    else:
        assert result["accepted"] and result["record"] == ACTIVATION, result


@pytest.mark.parametrize("redirect_open", [False, True])
def test_checked_approval_path_must_match_real_opened_handle(shell, tmp_path, redirect_open):
    result = _invoke(shell, tmp_path, approval_bytes=json.dumps(ACTIVATION).encode("utf-8"),
                     redirect_open=redirect_open)
    if redirect_open:
        assert not result["accepted"], result
        assert "opened handle differs from its checked path" in result["reason"], result
        assert result["side_effects"] == []
    else:
        assert result["accepted"] and result["record"] == ACTIVATION, result


@pytest.mark.parametrize("invalid", [False, True])
def test_actual_main_validation_reaches_staging_only_for_valid_input(shell, tmp_path, invalid):
    result = _invoke(shell, tmp_path, main_flow=True, text='{malformed' if invalid else None)
    if invalid:
        assert result["side_effects"] == [], result
        assert "strict JSON contract" in result["reason"], result
    else:
        assert result["side_effects"] == ["dependency_staging"], result
        assert result["reason"] == "STAGING_BOUNDARY_REACHED", result
        assert result["main_record"] == ACTIVATION, result


@pytest.mark.parametrize("missing_supervisor", [False, True])
def test_omission_without_supervisor_reaches_staging_without_activation(shell, tmp_path, missing_supervisor):
    result = _invoke(shell, tmp_path, main_flow=True, omit=True, missing_supervisor=missing_supervisor)
    assert result["reason"] == "STAGING_BOUNDARY_REACHED", result
    assert result["side_effects"] == ["dependency_staging"] and result["main_record"] is None
    # Inactive existing-target binding must also accept the real empty list.
    other = tmp_path / "binding"
    other.mkdir()
    inactive = _invoke(shell, other, omit=True, fleet=[])
    assert inactive["accepted"] and not inactive["has_activation"], inactive


@pytest.mark.parametrize("case", ["valid", "bom", "max_bytes", "empty", "oversized", "invalid_utf8"])
def test_bounded_approval_reader_uses_real_bytes_and_strict_utf8(shell, tmp_path, case):
    valid = json.dumps(ACTIVATION).encode("utf-8")
    data = dict(valid=valid, bom=b"\xef\xbb\xbf" + valid, max_bytes=valid + b" " * (16384-len(valid)),
                empty=b"", oversized=valid + b" " * (16385-len(valid)), invalid_utf8=b"\xff")[case]
    result = _invoke(shell, tmp_path, approval_bytes=data)
    if case in {"valid", "bom", "max_bytes"}:
        assert result["accepted"] and result["record"] == ACTIVATION, result
    else:
        assert not result["accepted"], result
        assert result["side_effects"] == []
        if case == "invalid_utf8":
            assert "System.Text.DecoderFallbackException" in result["error_types"], result
        else:
            assert "1 to 16384 UTF-8 bytes" in result["reason"], result


def test_default_omission_keeps_manifest_shape_and_admission_refuses(shell, tmp_path):
    plain = _invoke(shell, tmp_path, omit=True)
    assert plain["accepted"] and not plain["has_activation"]
    denied = _invoke(shell, tmp_path, omit=True, admit=True)
    assert not denied["accepted"] and "not activated" in denied["reason"]


INVALID = ["wrong_source", "wrong_definition", "wrong_actor", "fleet_actor", "wrong_tool", "bad_reference",
           "extra", "missing", "duplicate", "case_alias", "boolean_alias", "string_alias", "non_array_tools", "wrong_schema"]


@pytest.mark.parametrize("case", INVALID)
def test_invalid_record_refuses_before_manifest_or_machine_write(shell, tmp_path, case):
    record = copy.deepcopy(ACTIVATION)
    fleet = None
    if case == "wrong_source": record["source_commit"] = "b" * 40
    elif case == "wrong_definition": record["definition_sha256"] = "A" * 64
    elif case == "wrong_actor": record["agent"] = "operator"; fleet = ["operator"]
    elif case == "fleet_actor": fleet = ["codex-lead-1"]
    elif case == "wrong_tool": record["tools"][0] = "tools/idle_consensus_auto_merge.py"
    elif case == "bad_reference": record["approval_reference_sha256"] = "not-an-approval"
    elif case == "extra": record["allow_anything"] = True
    elif case == "missing": del record["approval_reference_sha256"]
    elif case == "case_alias": record["Enabled"] = record.pop("enabled")
    elif case == "boolean_alias": record["enabled"] = "true"
    elif case == "string_alias": record["source_commit"] = 1
    elif case == "non_array_tools": record["tools"] = ",".join(TOOLS)
    elif case == "wrong_schema": record["schema"] = "wrong-schema"
    text = json.dumps(record)
    if case == "duplicate": text = text[:-1] + ',"enabled":true}'
    result = _invoke(shell, tmp_path, text=text, fleet=fleet)
    assert not result["accepted"], (case, result)
    assert "manual execution approval" in result["reason"]


@pytest.mark.parametrize("case", ["anchor", "actor", "runtime", "duplicate_option", "unknown_option", "flag_alias"])
def test_actual_emitted_record_cannot_weaken_admission(shell, tmp_path, case):
    kwargs = dict(admit=True)
    if case == "anchor": kwargs["anchor"] = "A" * 64
    elif case == "actor": kwargs["actor"] = "codex-lead-1"
    elif case == "runtime": kwargs["runtime_alias"] = str(tmp_path / "other-runtime")
    elif case == "duplicate_option": kwargs["tail"] = ["--expected-head=" + SOURCE]
    elif case == "unknown_option": kwargs["tail"] = ["--grok-fallback"]
    else: kwargs["tail"] = ["--json=true"]
    result = _invoke(shell, tmp_path, **kwargs)
    assert not result["accepted"], (case, result)
    reasons = {
        "anchor": "manual bridge execution requires the matching external deployment manifest anchor",
        "actor": "manual bridge execution activation binding is invalid",
        "runtime": "manual bridge execution runtime source differs from the inherited context",
        "duplicate_option": "manual bridge execution refuses duplicate or unknown options",
        "unknown_option": "manual bridge execution refuses duplicate or unknown options",
        "flag_alias": "manual bridge execution flag cannot have a value",
    }
    assert result["reason"] == reasons[case], (case, result)


@pytest.mark.parametrize("existing", ["missing", "different"])
def test_existing_manifest_requires_the_exact_requested_activation(shell, tmp_path, existing):
    result = _invoke(shell, tmp_path, existing=existing)
    assert not result["accepted"] and "existing manifest" in result["reason"]


def test_invalid_approval_is_validated_before_dependency_staging_and_machine_writes():
    source = Path(os.environ.get("WD_TEST_MANUAL_EMITTER_SOURCE", str(OPS / "Deploy-WdRebootBundle.ps1"))).read_text(encoding="utf-8")
    parse_call = source.index("$manualActivation = ConvertFrom-WdManualExecutionApprovalRecord")
    assert parse_call < source.index("$bridgePythonStage = Install-WdBridgePythonSite")
    assert parse_call < source.index("$machineMutationStarted = $true")
    assert ". (Join-Path $toolsBootstrapSource 'BridgeLogReader.ps1')" in source[:parse_call]
