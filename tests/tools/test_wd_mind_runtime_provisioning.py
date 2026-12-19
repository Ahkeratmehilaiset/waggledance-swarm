"""Synthetic descriptor admission/staging; never run the live installer or assets."""
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "ops/windows/reboot/Deploy-WdRebootBundle.ps1"
POWERSHELL = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
COMMIT = "d" * 40
WORKER = "a" * 64
RUNTIME = "wd-mind-runtime-manifest.json"
IDENTITY = "wd-mind-interpreter-identity.json"
ENCODER = "wd-mind-e5-encoder-binding.json"
LOCATION = "wd-mind-runtime-location.json"
MESSAGE_POLICY = "wd-mind-message-policy.json"
HISTORY = "wd-mind-history-prefix.json"
HISTORY_CODE = "tools-bootstrap/tools/wd_mind_history_prefix_readonly.py"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows installer contract")


def _quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _documents():
    weights = hashlib.sha256(b"synthetic weights only").hexdigest()
    policy = {"prefix": "passage: ", "truncate_chars": 2000, "normalize": True,
              "dtype": "float32", "dim": 384}
    return {
        RUNTIME: {"schema": "wd.q4-runtime-manifest.v1", "generation": "c" * 40,
                  "revision": "b" * 40, "files": [
                      {"path": "model/model.safetensors", "size": 1, "sha256": weights},
                      {"path": "site/synthetic.py", "size": 1, "sha256": "e" * 64}]},
        IDENTITY: {"schema": "wd.q4-interpreter-identity.v1", "files": [
            {"role": role, "path": name, "size": 1, "sha256": "f" * 64}
            for role, name in [("interpreter", "python.exe"), ("stdlib", "python.zip"), ("dll", "python.dll")]]},
        ENCODER: {"schema": "wd.mind-memory-encoder-binding.v1",
                  "encoder": {"model": "intfloat/multilingual-e5-small", "revision": "b" * 40,
                              "weights_sha256": weights}, "code_sha256": WORKER,
                  "passage_policy": policy, "query_policy": dict(policy, prefix="query: ")},
    }


def _fixture(tmp_path, documents=None, raw=None, outer_change=None, version=1):
    documents = documents or _documents()
    pins = {}
    for name, document in documents.items():
        data = (raw or {}).get(name, json.dumps(document, ensure_ascii=False).encode("utf-8"))
        (tmp_path / name).write_bytes(data)
        pins[name] = {"sha256": hashlib.sha256(data).hexdigest(), "schema": document["schema"]}
    outer = {"schema": f"wd.mind-runtime-descriptor-set.v{version}", "source_commit": COMMIT, "files": pins}
    if outer_change:
        outer_change(outer)
    path = tmp_path / "descriptor-set.json"
    path.write_bytes(json.dumps(outer).encode("utf-8"))
    return path


def _probe(tmp_path, path, *, mutate="", omit=False, redirect=False, main=False, redirect_root=False, enable_guardian=False, enable_fast=False, shell=POWERSHELL, history_hash=None):
    # Load only the actual helper definitions and the actual StageOnly output
    # block. Git, wheel staging, install, processes and runtime assets stay out.
    script = tmp_path / "probe.ps1"
    script.write_text(
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version Latest\n"
        f". {_quote(ROOT / '.agent-bridge/bin/BridgeLogReader.ps1')}\n"
        "$tokens=$null;$errors=$null\n"
        f"$ast=[Management.Automation.Language.Parser]::ParseFile({_quote(DEPLOY)},[ref]$tokens,[ref]$errors)\n"
        "if($errors.Count){throw 'PARSE_FAILED'}\n"
        "$defs=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.FunctionDefinitionAst]},$true))\n"
        "$required=@('Resolve-FullPath','Assert-WdPathWithoutReparse','Read-WdMindRuntimeDescriptorSet','Add-WdMindRuntimeDescriptorFiles')\n"
        "foreach($name in $required){if(@($defs|Where-Object {$_.Name -ceq $name}).Count -ne 1){throw ('HELPER_MISSING:'+ $name)}}\n"
        "foreach($def in $defs){if($def.Name -in $required -or $def.Name -match '^(Read|Assert|ConvertFrom)-WdMindRuntime'){\n"
        " $body=$def.Extent.Text\n" +
        (" if($def.Name -ceq 'Read-WdMindRuntimeFileSnapshot'){"
         "$needle='[IO.File]::Open($full, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)';"
         "if(-not $body.Contains($needle)){throw 'INJECTION_NOT_EXACT'};"
         "$body=$body.Replace($needle," + _quote("[IO.File]::Open(" + _quote(tmp_path / "other.json") +
         ", [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)") + ")}\n" if redirect else "") +
        (" if($def.Name -ceq 'Read-WdMindRuntimeDirectorySnapshot'){"
         "$needle='[WaggleDance.WdMindLocationV1]::Snapshot($full)';"
         "if(-not $body.Contains($needle)){throw 'DIRECTORY_INJECTION_NOT_EXACT'};"
         "$body=$body.Replace($needle," + _quote("[WaggleDance.WdMindLocationV1]::Snapshot(" +
         _quote(tmp_path / "synthetic-interpreter") + ")") + ")}\n" if redirect_root else "") +
        " . ([scriptblock]::Create($body))\n}}\n"
        "$hashes=[ordered]@{};$paths=[ordered]@{}\n"
        f"$stage={_quote(tmp_path / ('mind-runtime-descriptors' if main else 'staged-descriptors'))}\n"
        "try {\n"
        + (f" $head='{COMMIT}';$MindRuntimeDescriptorSetPath={_quote('' if omit else path)}\n"
           f" $toolsBootstrapSource={_quote(ROOT / '.agent-bridge/bin')};$materializationRoot={_quote(tmp_path)}\n"
           f" $hashes['tools-bootstrap/tools/wd_mind_e5_worker.py']='{WORKER.upper()}'\n"
           + (f" $hashes['{HISTORY_CODE}']={_quote(history_hash)}\n" if history_hash else "") +
           " $sourceHashes=$hashes;$sourcePaths=$paths;$mindRuntimeDescriptors=$null\n"
           " $entry=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.IfStatementAst] -and $n.Extent.Text.StartsWith(\"if (`$MindRuntimeDescriptorSetPath -cne '')\")},$true))\n"
           " if($entry.Count -ne 1){throw 'MAIN_READ_MISSING'};. ([scriptblock]::Create($entry[0].Extent.Text))\n"
           " $set=$mindRuntimeDescriptors\n" if main else
           f" $set=Read-WdMindRuntimeDescriptorSet -Path {_quote('' if omit else path)} -SourceCommit '{COMMIT}' -WorkerSha256 '{WORKER}'\n") +
        mutate + "\n"
        + (" $entry=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.CommandAst] -and $n.GetCommandName() -ceq 'Add-WdMindRuntimeDescriptorFiles'},$true))\n"
           " if($entry.Count -ne 1){throw 'MAIN_ADD_MISSING'};. ([scriptblock]::Create($entry[0].Extent.Text))\n" if main else
           " Add-WdMindRuntimeDescriptorFiles -Set $set -SourceHashes $hashes -SourcePaths $paths -StagingRoot $stage\n") +
        " $head='" + COMMIT + "';$targetRoot=$stage\n"
        " $branch='synthetic';$upstream='synthetic';$sourceHashes=$hashes\n"
        " $bridgeCodeDefinition=@{schema='synthetic'};$bridgeCodePackage=@{Hash=('A'*64)}\n"
        " $bridgePython=@{Path='inert';Sha256=('B'*64)};$bridgePythonStage=@{Wheels=@{};Site=@{}}\n"
        " $entry=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Left.Extent.Text -ceq '$manifestObject'},$true))\n"
        " if($entry.Count -ne 1){throw 'MANIFEST_ASSIGNMENT_MISSING'};. ([scriptblock]::Create($entry[0].Extent.Text));$manifest=$manifestObject\n" +
        " $manifestBytes=[Text.Encoding]::UTF8.GetBytes(($manifest|ConvertTo-Json -Depth 8))\n"
        " $sha=[Security.Cryptography.SHA256]::Create();try{$installedManifestHash=[BitConverter]::ToString($sha.ComputeHash($manifestBytes)).Replace('-','')}finally{$sha.Dispose()}\n"
        " $out=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.IfStatementAst] -and $n.Extent.Text.StartsWith('if ($StageOnly)') -and $n.Extent.Text.Contains('STAGE ONLY:')},$true))\n"
        " if($out.Count -ne 1){throw 'STAGE_ONLY_BLOCK_MISSING'}\n"
        " $hostStage=$null;$StageOnly=$true;& ([scriptblock]::Create($out[0].Extent.Text))\n"
        " [ordered]@{accepted=$true;hashes=$hashes;paths=$paths;manifest_sha256=$installedManifestHash;manifest=$manifest}|ConvertTo-Json -Compress -Depth 8\n"
        "} catch { [ordered]@{accepted=$false;reason=$_.Exception.Message;stage_exists=(Test-Path -LiteralPath $stage)}|ConvertTo-Json -Compress;exit 23 }\n",
        encoding="utf-8")
    run = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                         capture_output=True, text=True, timeout=45)
    assert "HELPER_MISSING" not in run.stderr, run.stderr
    assert run.stdout.strip(), run.stderr
    return run, json.loads(run.stdout.strip().splitlines()[-1])


def test_runtime_descriptor_stage_only_exact_bytes_and_final_pair(tmp_path):
    path = _fixture(tmp_path)
    run, result = _probe(tmp_path, path)
    assert run.returncode == 0, result
    assert result["accepted"] and set(result["hashes"]) == {RUNTIME, IDENTITY, ENCODER}
    for name, digest in result["hashes"].items():
        assert Path(result["paths"][name]).read_bytes() == (tmp_path / name).read_bytes()
        assert digest == hashlib.sha256((tmp_path / name).read_bytes()).hexdigest().upper()
    assert f"-ExpectedFinalCommit {COMMIT} -ExpectedFinalManifestHash {result['manifest_sha256']}" in run.stdout
    assert "operator input, not a signature" in run.stdout


def test_runtime_descriptor_default_off_creates_nothing(tmp_path):
    run, result = _probe(tmp_path, "", omit=True)
    assert run.returncode == 0 and result["hashes"] == {}
    assert not (tmp_path / "staged-descriptors").exists()


@pytest.mark.parametrize('fault', ['none', 'off', 'missing_ref', 'missing_path', 'bad_ref', 'bom', 'invalid_json', 'changed', 'collision'])
def test_operator_policy_descriptor_binds_hash_without_staging_private_bytes(tmp_path, fault):
    policy = tmp_path / 'synthetic-policy.json'
    private_bytes = b'{"schema":"synthetic-private-policy","identifiers":["synthetic-secret-marker"]}'
    if fault == 'bom': private_bytes = b'\xef\xbb\xbf' + private_bytes
    if fault == 'invalid_json': private_bytes = b'{invalid'
    policy.write_bytes(private_bytes)
    stage = tmp_path / 'staged'
    stage.mkdir()
    script = tmp_path / 'policy-probe.ps1'
    script.write_text(
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version Latest\n"
        f". {_quote(ROOT / '.agent-bridge/bin/BridgeLogReader.ps1')}\n"
        "$tokens=$null;$errors=$null\n"
        f"$ast=[Management.Automation.Language.Parser]::ParseFile({_quote(DEPLOY)},[ref]$tokens,[ref]$errors)\n"
        "if($errors.Count){throw 'PARSE_FAILED'}\n"
        "$names=@('Resolve-FullPath','Assert-WdPathWithoutReparse','Read-WdMindRuntimeFileSnapshot',"
        "'New-WdMindPolicyApprovalDescriptor','Assert-WdMindPolicyApprovalInput','Add-WdMindPolicyApprovalDescriptor')\n"
        "foreach($name in $names){$f=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq $name},$true));"
        "if($f.Count -ne 1){throw 'HELPER_MISSING'};. ([scriptblock]::Create($f[0].Extent.Text))}\n"
        "$hashes=[ordered]@{};$paths=[ordered]@{}\n"
        + ("$hashes['wd-mind-identifier-policy-approval.json']='occupied'\n" if fault == 'collision' else '')
        + "try {\n"
        + f" $approval=New-WdMindPolicyApprovalDescriptor -PolicyPath {_quote('' if fault in ('off','missing_path') else policy)} "
        + f"-ApprovalReferenceSha256 {_quote('' if fault in ('off','missing_ref') else ('z'*64 if fault == 'bad_ref' else 'a'*64))}\n"
        + (f" [IO.File]::WriteAllText({_quote(policy)}, '{{}}')\n" if fault == 'changed' else '')
        + f" Add-WdMindPolicyApprovalDescriptor -Approval $approval -SourceHashes $hashes -SourcePaths $paths -StagingRoot {_quote(stage)}\n"
        + f" $head='{COMMIT}';$targetRoot={_quote(stage)};$branch='synthetic';$upstream='synthetic';$sourceHashes=$hashes\n"
        + " $bridgeCodeDefinition=@{schema='synthetic'};$bridgeCodePackage=@{Hash=('A'*64)}\n"
        + " $bridgePython=@{Path='inert';Sha256=('B'*64)};$bridgePythonStage=@{Wheels=@{};Site=@{}}\n"
        + " $entry=@($ast.FindAll({param($n)$n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Left.Extent.Text -ceq '$manifestObject'},$true))\n"
        + " if($entry.Count -ne 1){throw 'MANIFEST_ASSIGNMENT_MISSING'};. ([scriptblock]::Create($entry[0].Extent.Text))\n"
        + " [ordered]@{accepted=$true;hashes=$hashes;paths=$paths;manifest=$manifestObject}|ConvertTo-Json -Compress -Depth 8\n"
        + "} catch { [ordered]@{accepted=$false}|ConvertTo-Json -Compress;exit 23 }\n", encoding='utf-8')
    run = subprocess.run([str(POWERSHELL), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', str(script)],
                         capture_output=True, text=True, timeout=45)
    assert 'synthetic-secret-marker' not in run.stdout + run.stderr
    result = json.loads(run.stdout.strip().splitlines()[-1])
    if fault == 'none':
        assert run.returncode == 0 and result['accepted']
        files = list(stage.iterdir())
        assert len(files) == 1 and private_bytes not in files[0].read_bytes()
        descriptor = json.loads(files[0].read_bytes())
        assert descriptor == {'schema':'wd.mind-identifier-policy-approval.v1',
            'identifier_policy_sha256':hashlib.sha256(private_bytes).hexdigest(), 'approval_reference_sha256':'a'*64}
        assert result['hashes'][files[0].name].lower() == hashlib.sha256(files[0].read_bytes()).hexdigest()
        assert result['manifest']['files'][files[0].name] == result['hashes'][files[0].name]
        assert 'synthetic-secret-marker' not in json.dumps(result['manifest'])
    elif fault == 'off':
        assert run.returncode == 0 and result['accepted'] and not list(stage.iterdir())
    else:
        assert run.returncode != 0 and not result['accepted'] and not list(stage.iterdir())


@pytest.mark.parametrize("case", ["commit", "hash", "extra", "missing", "worker", "revision", "weights", "bool_size", "bad_path", "case_alias", "file_directory", "roles", "policy_type", "duplicate", "nan", "utf16", "oversize"])
def test_runtime_descriptor_refuses_before_materialization(tmp_path, case):
    docs = _documents()
    raw = {}
    changes = None
    if case == "commit": changes = lambda x: x.update(source_commit="0" * 40)
    if case == "hash": changes = lambda x: x["files"][RUNTIME].update(sha256="0" * 64)
    if case == "extra": changes = lambda x: x.update(secret="synthetic rejected key")
    if case == "missing": changes = lambda x: x["files"].pop(IDENTITY)
    if case == "worker": docs[ENCODER]["code_sha256"] = "0" * 64
    if case == "revision": docs[ENCODER]["encoder"]["revision"] = "0" * 40
    if case == "weights": docs[ENCODER]["encoder"]["weights_sha256"] = "0" * 64
    if case == "bool_size": docs[RUNTIME]["files"][0]["size"] = True
    if case == "bad_path": docs[RUNTIME]["files"][0]["path"] = "model/../secret"
    if case == "case_alias": docs[RUNTIME]["files"].append(dict(docs[RUNTIME]["files"][1], path="SITE/other.py"))
    if case == "file_directory": docs[RUNTIME]["files"].append(dict(docs[RUNTIME]["files"][1], path="site/synthetic.py/child"))
    if case == "roles": docs[IDENTITY]["files"][2]["role"] = "stdlib"
    if case == "policy_type": docs[ENCODER]["query_policy"]["normalize"] = 1
    if case == "duplicate": raw[RUNTIME] = json.dumps(docs[RUNTIME]).replace('"generation":', '"schema":"ignored","generation":').encode()
    if case == "nan": raw[RUNTIME] = json.dumps(docs[RUNTIME]).replace('"size": 1', '"size": NaN').encode()
    if case == "utf16": raw[RUNTIME] = json.dumps(docs[RUNTIME]).encode("utf-16-le")
    if case == "oversize": raw[ENCODER] = b" " * 65537
    path = _fixture(tmp_path, docs, raw, changes)
    run, result = _probe(tmp_path, path)
    assert run.returncode == 23 and not result["accepted"], result
    assert not result["stage_exists"]


@pytest.mark.parametrize("name", ["descriptor-set.json", RUNTIME, IDENTITY, ENCODER])
def test_runtime_descriptor_input_mutation_refuses_before_write(tmp_path, name):
    path = _fixture(tmp_path)
    mutate = " [IO.File]::AppendAllText(" + _quote(tmp_path / name) + ", ' ')"
    run, result = _probe(tmp_path, path, mutate=mutate)
    assert run.returncode == 23 and not result["stage_exists"], result


def test_runtime_descriptor_redirected_open_is_refused(tmp_path):
    path = _fixture(tmp_path)
    (tmp_path / "other.json").write_bytes(path.read_bytes())
    run, result = _probe(tmp_path, path, redirect=True)
    assert run.returncode == 23 and not result["stage_exists"], result


@pytest.mark.parametrize("omit", [False, True])
def test_runtime_descriptor_actual_main_admission_and_manifest(tmp_path, omit):
    path = _fixture(tmp_path)
    run, result = _probe(tmp_path, path, main=True, omit=omit)
    assert run.returncode == 0, result
    assert set(result["hashes"]) == ({"tools-bootstrap/tools/wd_mind_e5_worker.py"} |
                                      (set() if omit else {RUNTIME, IDENTITY, ENCODER}))
    assert (tmp_path / "mind-runtime-descriptors").exists() is not omit


def test_runtime_descriptor_refuses_existing_source_member(tmp_path):
    path = _fixture(tmp_path)
    run, result = _probe(tmp_path, path, mutate=f" $hashes['{RUNTIME}']='existing-source-pin'")
    assert run.returncode == 23 and not result["stage_exists"], result


def test_runtime_descriptor_refuses_reparse_ancestor(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    _fixture(real)
    alias = tmp_path / "alias"
    create = subprocess.run([str(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command",
                             f"$ErrorActionPreference='Stop';New-Item -ItemType Junction -Path {_quote(alias)} -Target {_quote(real)}|Out-Null"],
                            capture_output=True, text=True, timeout=15)
    assert create.returncode == 0, create.stderr
    run, result = _probe(tmp_path, alias / "descriptor-set.json")
    assert run.returncode == 23 and not result["stage_exists"], result


@pytest.mark.parametrize("field", ["schema", "source_commit", "payload_schema", "pin_schema", "code_sha256", "model", "revision", "weights_sha256", "prefix", "dtype", "digest_newline"])
def test_runtime_descriptor_native_string_contract(tmp_path, field):
    docs = _documents()
    change = None
    if field in {"schema", "source_commit"}:
        change = lambda x: x.update({field: [x[field]]})
    elif field == "payload_schema": docs[ENCODER]["schema"] = [docs[ENCODER]["schema"]]
    elif field == "pin_schema": change = lambda x: x["files"][ENCODER].update(schema=[docs[ENCODER]["schema"]])
    elif field == "code_sha256": docs[ENCODER][field] = [docs[ENCODER][field]]
    elif field in {"model", "revision", "weights_sha256"}: docs[ENCODER]["encoder"][field] = [docs[ENCODER]["encoder"][field]]
    elif field == "digest_newline": docs[IDENTITY]["files"][0]["sha256"] += "\n"
    else: docs[ENCODER]["query_policy"][field] = [docs[ENCODER]["query_policy"][field]]
    path = _fixture(tmp_path, docs, outer_change=change)
    run, result = _probe(tmp_path, path)
    assert run.returncode == 23 and not result["stage_exists"], result


@pytest.mark.parametrize("last_length,accepted", [(249, True), (250, False)])
def test_runtime_descriptor_interpreter_path_budget_matches_runtime_parser(tmp_path, last_length, accepted):
    from tools import wd_mind_interpreter_identity as identity

    docs = _documents()
    docs[IDENTITY]["files"][0]["path"] = "/".join(["a" * 255] * 15 + ["b" * last_length])
    data = json.dumps(docs[IDENTITY]).encode()
    if accepted:
        identity.parse_pinned_interpreter_descriptor(data, hashlib.sha256(data).hexdigest())
    else:
        with pytest.raises(identity.IdentityRefused):
            identity.parse_pinned_interpreter_descriptor(data, hashlib.sha256(data).hexdigest())
    path = _fixture(tmp_path, docs)
    run, result = _probe(tmp_path, path)
    assert result["accepted"] is accepted, result
    assert run.returncode == (0 if accepted else 23)


def _location_documents(tmp_path):
    docs = _documents()
    docs[MESSAGE_POLICY] = {
        "schema": "wd.mind-content-policy.v3", "lanes": ["codex-lead-1", "codex-tools-1", "fable-5"],
        "types": ["message", "done", "decision"], "task_scope": "all_tasks",
        "removed_source_refs": ["1" * 64], "max_message_chars": 4096, "max_chunk_chars": 300,
    }
    runtime_root = tmp_path / "synthetic-runtime"
    interpreter_root = tmp_path / "synthetic-interpreter"
    runtime_root.mkdir()
    interpreter_root.mkdir()
    docs[LOCATION] = {
        "schema": "wd.mind-runtime-location.v1", "source_commit": COMMIT,
        "runtime_root": str(runtime_root), "interpreter_root": str(interpreter_root),
        "runtime_manifest_sha256": hashlib.sha256(json.dumps(docs[RUNTIME]).encode()).hexdigest(),
        "interpreter_identity_sha256": hashlib.sha256(json.dumps(docs[IDENTITY]).encode()).hexdigest(),
        "encoder_binding_sha256": hashlib.sha256(json.dumps(docs[ENCODER]).encode()).hexdigest(),
    }
    return docs


@pytest.mark.parametrize("shell", [POWERSHELL, shutil.which("pwsh")], ids=["windows-powershell", "pwsh"])
def test_runtime_location_v2_exact_bytes_no_asset_copy(tmp_path, shell):
    if not shell:
        pytest.skip("PowerShell Core is unavailable")
    docs = _location_documents(tmp_path)
    path = _fixture(tmp_path, docs, version=2)
    run, result = _probe(tmp_path, path, main=True, shell=shell)
    assert run.returncode == 0, result
    assert set(result["hashes"]) == {RUNTIME, IDENTITY, ENCODER, LOCATION, MESSAGE_POLICY, "tools-bootstrap/tools/wd_mind_e5_worker.py"}
    assert Path(result["paths"][LOCATION]).read_bytes() == (tmp_path / LOCATION).read_bytes()
    assert Path(result["paths"][MESSAGE_POLICY]).read_bytes() == (tmp_path / MESSAGE_POLICY).read_bytes()
    assert json.loads(Path(result["paths"][MESSAGE_POLICY]).read_bytes())["removed_source_refs"] == ["1" * 64]
    assert list((tmp_path / "synthetic-runtime").iterdir()) == []
    assert list((tmp_path / "synthetic-interpreter").iterdir()) == []


@pytest.mark.parametrize("case", ["v1_five", "v2_missing_location", "commit", "runtime_pin", "identity_pin", "encoder_pin", "extra", "relative", "unc", "drive_relative", "ads", "dotdot", "trailing_dot", "missing_root", "same_roots", "nested_roots", "array_root", "array_digest", "newline_digest"])
def test_runtime_location_v2_refuses_bad_binding_before_write(tmp_path, case):
    docs = _location_documents(tmp_path)
    loc = docs[LOCATION]
    version = 1 if case == "v1_five" else 2
    if case == "v2_missing_location": docs.pop(LOCATION)
    if case == "commit": loc["source_commit"] = "0" * 40
    if case == "runtime_pin": loc["runtime_manifest_sha256"] = "0" * 64
    if case == "identity_pin": loc["interpreter_identity_sha256"] = "0" * 64
    if case == "encoder_pin": loc["encoder_binding_sha256"] = "0" * 64
    if case == "extra": loc["hmac_key"] = "synthetic-rejected"
    if case == "relative": loc["runtime_root"] = "synthetic-runtime"
    if case == "unc": loc["runtime_root"] = r"\\localhost\C$\synthetic-runtime"
    if case == "drive_relative": loc["runtime_root"] = "C:synthetic-runtime"
    if case == "ads": loc["runtime_root"] += ":stream"
    if case == "dotdot": loc["runtime_root"] += "\\..\\synthetic-runtime"
    if case == "trailing_dot": loc["runtime_root"] += "."
    if case == "missing_root": loc["runtime_root"] += "-absent"
    if case == "same_roots": loc["interpreter_root"] = loc["runtime_root"]
    if case == "nested_roots":
        nested = Path(loc["runtime_root"]) / "interpreter"
        nested.mkdir()
        loc["interpreter_root"] = str(nested)
    if case == "array_root": loc["runtime_root"] = [loc["runtime_root"]]
    if case == "array_digest": loc["runtime_manifest_sha256"] = [loc["runtime_manifest_sha256"]]
    if case == "newline_digest": loc["runtime_manifest_sha256"] += "\n"
    path = _fixture(tmp_path, docs, version=version)
    run, result = _probe(tmp_path, path)
    assert run.returncode == 23 and not result["stage_exists"], result


@pytest.mark.parametrize("case", ["missing", "v1_schema", "missing_removals", "bad_ref", "duplicate_ref", "rco_lane", "unknown_type", "scope", "bool_budget", "small_chunk", "large_message", "extra", "object_refs"])
def test_runtime_location_v2_policy_refuses_before_write(tmp_path, case):
    docs = _location_documents(tmp_path)
    policy = docs[MESSAGE_POLICY]
    if case == "missing": docs.pop(MESSAGE_POLICY)
    if case == "v1_schema": policy["schema"] = "wd.mind-content-policy.v1"
    if case == "missing_removals": policy.pop("removed_source_refs")
    if case == "bad_ref": policy["removed_source_refs"] = ["not-a-ref"]
    if case == "duplicate_ref": policy["removed_source_refs"] *= 2
    if case == "rco_lane": policy["lanes"][0] = "claude-rco-1"
    if case == "unknown_type": policy["types"] = ["imaginary"]
    if case == "scope": policy["task_scope"] = "anything"
    if case == "bool_budget": policy["max_message_chars"] = True
    if case == "small_chunk": policy["max_chunk_chars"] = 15
    if case == "large_message": policy["max_message_chars"] = 4097
    if case == "extra": policy["extra"] = "not-allowed"
    if case == "object_refs": policy["removed_source_refs"] = {}
    path = _fixture(tmp_path, docs, version=2)
    run, result = _probe(tmp_path, path)
    assert run.returncode == 23 and not result["stage_exists"], result


@pytest.mark.parametrize("after_capture", [False, True])
def test_runtime_location_v2_reparse_root_is_refused(tmp_path, after_capture):
    docs = _location_documents(tmp_path)
    alias = tmp_path / "root-alias"
    script = f"New-Item -ItemType Junction -Path {_quote(alias)} -Target {_quote(tmp_path / 'synthetic-runtime')}|Out-Null"
    if after_capture:
        # The pathname switches after capture; no live root or source is touched.
        alias.mkdir()
        mutation = f"[IO.Directory]::Delete({_quote(alias)});" + script
    else:
        create = subprocess.run([str(POWERSHELL), "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, timeout=15)
        assert create.returncode == 0, create.stderr
        mutation = ""
    docs[LOCATION]["runtime_root"] = str(alias)
    path = _fixture(tmp_path, docs, version=2)
    run, result = _probe(tmp_path, path, mutate=mutation)
    assert run.returncode == 23 and not result["stage_exists"], result


def test_runtime_location_v2_opened_directory_must_match_path(tmp_path):
    path = _fixture(tmp_path, _location_documents(tmp_path), version=2)
    run, result = _probe(tmp_path, path, redirect_root=True)
    assert run.returncode == 23 and not result["stage_exists"], result
    assert "directory handle differs" in result["reason"]


def test_runtime_location_v2_replaced_directory_refuses_before_write(tmp_path):
    docs = _location_documents(tmp_path)
    path = _fixture(tmp_path, docs, version=2)
    root = tmp_path / "synthetic-runtime"
    moved = tmp_path / "retained-original-runtime"
    mutate = (f"[IO.Directory]::Move({_quote(root)}, {_quote(moved)});"
              f"[IO.Directory]::CreateDirectory({_quote(root)})|Out-Null")
    run, result = _probe(tmp_path, path, mutate=mutate)
    assert run.returncode == 23 and not result["stage_exists"], result
    assert "directory changed" in result["reason"]


@pytest.mark.parametrize("name", [LOCATION, MESSAGE_POLICY])
def test_runtime_location_v2_input_mutation_refuses_before_write(tmp_path, name):
    path = _fixture(tmp_path, _location_documents(tmp_path), version=2)
    mutate = f"[IO.File]::AppendAllText({_quote(tmp_path / name)}, ' ')"
    run, result = _probe(tmp_path, path, mutate=mutate)
    assert run.returncode == 23 and not result["stage_exists"], result


def test_runtime_location_v2_preserves_explicit_policy_allowlist(tmp_path):
    docs = _location_documents(tmp_path)
    docs[MESSAGE_POLICY]["approved_source_refs"] = ["2" * 64]
    path = _fixture(tmp_path, docs, version=2)
    run, result = _probe(tmp_path, path)
    assert run.returncode == 0, result
    policy = json.loads(Path(result["paths"][MESSAGE_POLICY]).read_bytes())
    assert policy["removed_source_refs"] == ["1" * 64]
    assert policy["approved_source_refs"] == ["2" * 64]


def _history_documents(tmp_path):
    docs = _location_documents(tmp_path)
    docs[HISTORY] = {
        "schema": "wd.mind-history-prefix.v1", "offset": 10,
        "generation": "wd-history-v1-9-10-" + "c" * 64,
        "file_identity": "windows-v1:00b88d3a:0000000000000001", "prefix_sha256": "c" * 64,
    }
    return docs


def _reader_hash():
    # The bundle archives Git blobs, independent of checkout line endings.
    module = ROOT / HISTORY_CODE.removeprefix("tools-bootstrap/")
    return hashlib.sha256(module.read_bytes().replace(b"\r\n", b"\n")).hexdigest().upper()


@pytest.mark.parametrize("shell", [POWERSHELL, shutil.which("pwsh")], ids=["windows-powershell", "pwsh"])
def test_history_descriptor_stage(tmp_path, shell):
    if not shell:
        pytest.skip("PowerShell Core is unavailable")
    docs = _history_documents(tmp_path)
    path = _fixture(tmp_path, docs, version=3)
    run, result = _probe(tmp_path, path, main=True, shell=shell, history_hash=_reader_hash())
    assert run.returncode == 0, result
    raw = (tmp_path / HISTORY).read_bytes()
    assert Path(result["paths"][HISTORY]).read_bytes() == raw
    assert result["manifest"]["files"][HISTORY] == hashlib.sha256(raw).hexdigest().upper()
    assert set(result["hashes"]) == {*docs, HISTORY_CODE, "tools-bootstrap/tools/wd_mind_e5_worker.py"}


@pytest.mark.parametrize("offset", [2, 9, 11])
def test_history_offset_independent_of_split(tmp_path, offset):
    docs = _history_documents(tmp_path)
    docs[HISTORY].update(offset=offset, prefix_sha256="b" * 64)
    path = _fixture(tmp_path, docs, version=3)
    run, result = _probe(tmp_path, path, main=True, history_hash=_reader_hash())
    assert run.returncode == 0, result


@pytest.mark.parametrize("shell", [POWERSHELL, shutil.which("pwsh")], ids=["windows-powershell", "pwsh"])
@pytest.mark.parametrize("fault", [
    "bool", "float", "string", "zero", "huge", "digest_list", "upper", "newline", "identity",
    "cut", "extent", "seal", "array", "duplicate", "extra", "too_large", "missing", "legacy",
    "wrong_location", "missing_reader", "wrong_reader", "changed", "bad_hash", "collision",
])
def test_history_refused_before_staging(tmp_path, shell, fault):
    if not shell:
        pytest.skip("PowerShell Core is unavailable")
    docs = _history_documents(tmp_path)
    doc = docs[HISTORY]
    reader = _reader_hash()
    raw = {}
    mutate = ""
    if fault in ("bool", "float", "string", "zero", "huge"):
        doc["offset"] = {"bool": True, "float": 10.0, "string": "10", "zero": 0, "huge": 640 * 1024**2 + 1}[fault]
    elif fault == "digest_list":
        doc["prefix_sha256"] = [doc["prefix_sha256"]]
    elif fault == "upper":
        doc["prefix_sha256"] = "C" * 64
    elif fault == "newline":
        doc["prefix_sha256"] += "\n"
    elif fault == "identity":
        doc["file_identity"] = "windows-v1:1:2"
    elif fault in ("cut", "extent"):
        doc["generation"] = "wd-history-v1-" + ("10-9-" if fault == "cut" else "9-671088641-") + "c" * 64
    elif fault == "seal":
        doc["prefix_sha256"] = "b" * 64
    elif fault == "array":
        raw[HISTORY] = json.dumps([doc]).encode()
    elif fault == "duplicate":
        raw[HISTORY] = b'{"offset":2,' + json.dumps(doc).encode()[1:]
    elif fault == "extra":
        doc["path"] = "untrusted"
    elif fault == "too_large":
        raw[HISTORY] = json.dumps(doc).encode().ljust(4097)
    elif fault == "missing":
        del docs[HISTORY]
    elif fault == "wrong_location":
        docs[LOCATION]["source_commit"] = "b" * 40
    elif fault in ("missing_reader", "wrong_reader"):
        reader = None if fault == "missing_reader" else "a" * 64
    elif fault == "changed":
        mutate = f"[IO.File]::AppendAllText({_quote(tmp_path / HISTORY)}, ' ')"
    elif fault == "collision":
        mutate = f"$hashes['{HISTORY}']='existing'"
    path = _fixture(tmp_path, docs, raw=raw, version=2 if fault == "legacy" else 3)
    if fault == "bad_hash":
        (tmp_path / HISTORY).write_bytes(b"{}")
    run, result = _probe(tmp_path, path, main=True, shell=shell, history_hash=reader, mutate=mutate)
    assert run.returncode == 23 and not result["stage_exists"], result
    assert "Mind " in result["reason"], result
