"""Fixture-only checks for the host layout reader. No launcher or deploy code runs."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest


REBOOT = Path(__file__).resolve().parents[2] / "ops" / "windows" / "reboot"
POWERSHELL = shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(
    os.name != "nt" or not POWERSHELL or REBOOT.drive.lower() != "c:",
    reason="The host layout resolver targets Windows on the persistent C drive.",
)

READ_LAYOUT = r"""
$ErrorActionPreference = 'Stop'
$src = $env:WD_TEST_HOST_REBOOT
. (Join-Path $src 'WdHostPaths.ps1')
$fleet = [IO.File]::ReadAllText((Join-Path $src 'wd-fleet.json')) | ConvertFrom-Json
$supervisor = [IO.File]::ReadAllText((Join-Path $src 'wd_supervisor_loop.json')) | ConvertFrom-Json
$layout = Resolve-WdHostPaths -LegacyFleet $fleet -LegacySupervisor $supervisor -HostConfigPath $env:WD_TEST_HOST_JSON
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$layout | ConvertTo-Json -Depth 5 -Compress
"""


def run_host_test(path, script, **overrides):
    return subprocess.run(
        [
            POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
            "RemoteSigned", "-Command", script,
        ],
        env={
            **os.environ,
            "WD_TEST_HOST_REBOOT": str(REBOOT),
            "WD_TEST_HOST_JSON": str(path),
            **overrides,
            "PSMODULEPATH": str(Path(POWERSHELL).parent / "Modules"),
        },
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )


def read_layout(path):
    return run_host_test(path, READ_LAYOUT)


@pytest.fixture
def config_path(tmp_path):
    # Some test runners put their default base on a non-C drive.
    if tmp_path.drive.lower() == "c:":
        yield tmp_path / "wd-host.json"
    else:
        with tempfile.TemporaryDirectory(dir=REBOOT.parents[2]) as work:
            yield Path(work) / "wd-host.json"


def example():
    return json.loads((REBOOT / "wd-host.example.json").read_text(encoding="utf-8"))


def test_host_fixture_loads_hash_command_from_windows_modules(config_path, monkeypatch):
    native_modules = Path(POWERSHELL).parent / "Modules"
    foreign_modules = config_path.parent / "PowerShell 7" / "Modules"
    monkeypatch.setenv("PSMODULEPATH", os.pathsep.join(map(str, (foreign_modules, native_modules))))
    command = r"""
$ErrorActionPreference = 'Stop'
$hash = Get-Command Get-FileHash -ErrorAction Stop
$hash.Module.Path
$env:PSModulePath
"""
    result = run_host_test(config_path, command)

    assert result.returncode == 0, result.stderr
    module_path, search_path = result.stdout.strip().splitlines()
    assert Path(module_path).is_relative_to(native_modules)
    assert str(foreign_modules) not in search_path.split(os.pathsep)


def test_missing_config_returns_exact_legacy_values_without_writing(config_path):
    fleet = json.loads((REBOOT / "wd-fleet.json").read_text(encoding="utf-8-sig"))
    supervisor = json.loads((REBOOT / "wd_supervisor_loop.json").read_text(encoding="utf-8-sig"))
    lead = next(lane for lane in fleet["lanes"] if lane["agent"] == "codex-lead-1")
    result = read_layout(config_path)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "ConfigSha256": None,
        "Paths": {
            "machine_root": r"C:\Python",
            "primary_repo_root": fleet["primary_repo_root"],
            "bridge_runtime_root": fleet["runtime_root"],
            "bundle_store": supervisor["bundle_store"],
            "handshake_root": fleet["handshake_root"],
            "lane_worktrees_root": str(Path(fleet["tools_supervisor"]["worktree"]).parent),
            "git_executable": fleet["git_executable"],
            "bridge_python_executable": fleet["bridge_python"]["executable"],
            "codex_config_path": lead["conversation_config_baseline"]["path"],
        },
    }
    assert not config_path.exists()


def test_config_paths_with_spaces_and_unicode_and_byte_hash(config_path):
    values = example()
    values["machine_root"] = r"C:\WaggleDance Test\Työ"
    raw = json.dumps(values, ensure_ascii=False).encode("utf-8")
    config_path.write_bytes(raw)
    result = read_layout(config_path)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "ConfigSha256": hashlib.sha256(raw).hexdigest(),
        "Paths": {key: value for key, value in values.items() if key != "schema"},
    }
    assert config_path.read_bytes() == raw


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        ("schema", "wd.host-paths.v2", "schema is unsupported"),
        ("expected_manifest_sha256", "example", "unknown, duplicate, or non-string"),
        ("git_executable", ["git"], "unknown, duplicate, or non-string"),
        ("git_executable", None, "unknown, duplicate, or non-string"),
        ("primary_repo_root", "repo", "absolute local C:"),
        ("primary_repo_root", r"C:repo", "absolute local C:"),
        ("primary_repo_root", r"U:\repo", "absolute local C:"),
        ("primary_repo_root", r"R:\repo", "absolute local C:"),
        ("primary_repo_root", r"\\host\share\repo", "absolute local C:"),
        ("primary_repo_root", r"C:\WaggleDance\..\repo", "not canonical"),
        ("primary_repo_root", r"C:\WaggleDance\NUL.txt", "not canonical"),
        ("primary_repo_root", r"C:\WaggleDance\repo:stream", "absolute local C:"),
        ("primary_repo_root", r"C:\WaggleDance\repo.zip\repo", "archive extraction"),
    ],
)
def test_invalid_config_paths_and_schema_fail_closed(config_path, field, value, detail):
    values = example()
    values[field] = value
    config_path.write_text(json.dumps(values), encoding="utf-8")
    result = read_layout(config_path)

    assert result.returncode != 0
    assert detail in result.stderr


def test_duplicate_key_and_missing_key_fail_closed(config_path):
    values = example()
    duplicate = '{"machine_root":"C:\\\\Other",' + json.dumps(values)[1:]
    config_path.write_text(duplicate, encoding="utf-8")
    result = read_layout(config_path)
    assert result.returncode != 0
    assert "unknown, duplicate, or non-string" in result.stderr

    del values["primary_repo_root"]
    config_path.write_text(json.dumps(values), encoding="utf-8")
    result = read_layout(config_path)
    assert result.returncode != 0
    assert "missing 'primary_repo_root'" in result.stderr


def test_root_below_temp_is_refused(config_path):
    temp_root = Path(tempfile.gettempdir())
    if temp_root.drive.lower() != "c:":
        pytest.skip("TEMP uses a non-C drive, which would be refused earlier.")
    values = example()
    values["primary_repo_root"] = str(temp_root / "unused-host-repo")
    config_path.write_text(json.dumps(values), encoding="utf-8")
    result = read_layout(config_path)

    assert result.returncode != 0
    assert "temporary directory" in result.stderr


def test_config_path_beneath_junction_is_refused(config_path):
    junction = config_path.parent / "link"
    target = config_path.parent / "target"
    target.mkdir()
    result = subprocess.run(
        [
            POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "New-Item -ItemType Junction -Path $env:WD_TEST_HOST_LINK "
            "-Target $env:WD_TEST_HOST_TARGET | Out-Null",
        ],
        env={
            **os.environ,
            "WD_TEST_HOST_LINK": str(junction),
            "WD_TEST_HOST_TARGET": str(target),
            "PSMODULEPATH": str(Path(POWERSHELL).parent / "Modules"),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode:
        pytest.skip("The runner could not create a fixture junction.")
    try:
        (target / "wd-host.json").write_text(json.dumps(example()), encoding="utf-8")
        lookup = read_layout(junction / "wd-host.json")
        assert lookup.returncode != 0
        assert "contains a reparse point" in lookup.stderr
    finally:
        junction.rmdir()

RENDER_BUNDLE = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$src = $env:WD_TEST_HOST_REBOOT
. (Join-Path $src 'WdHostPaths.ps1')
$fleetPath = Join-Path $src 'wd-fleet.json'
if ($env:WD_TEST_HOST_FLEET_TEMPLATE) { $fleetPath = $env:WD_TEST_HOST_FLEET_TEMPLATE }
$supervisorPath = Join-Path $src 'wd_supervisor_loop.json'
if ($env:WD_TEST_HOST_SUPERVISOR_TEMPLATE) {
    $supervisorPath = $env:WD_TEST_HOST_SUPERVISOR_TEMPLATE
}
$templates = @{
    FleetBytes = [IO.File]::ReadAllBytes($fleetPath)
    SupervisorBytes = [IO.File]::ReadAllBytes($supervisorPath)
}
if ($env:WD_TEST_HOST_IMPLICIT_OFF_DRIVE -ceq '1') {
    $drive = [IO.DriveInfo]::GetDrives() | Where-Object {
        $_.Name -notin @('C:\', 'R:\', 'U:\') -and
            $_.DriveType -eq [IO.DriveType]::Fixed -and $_.IsReady
    } | Select-Object -First 1
    if ($null -eq $drive) {
        Write-Output 'no off-C fixed drive'
        return
    }
    $fixtureProfile = Join-Path $drive.Name ('wd-missing-profile-' + [Guid]::NewGuid().ToString('N'))
    if (Test-Path -LiteralPath $fixtureProfile) { throw 'Fixture profile must be absent.' }
    function Get-WdDefaultHostConfigPath { Join-Path $fixtureProfile 'WaggleDance\wd-host.json' }
    $result = ConvertTo-WdHostBundleFiles @templates
} else {
    $result = ConvertTo-WdHostBundleFiles @templates -HostConfigPath $env:WD_TEST_HOST_JSON
}

# Exercise the deployer's actual hash calculation against scratch files only.
$tokens = $null
$errors = $null
$deploy = [Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $src 'Deploy-WdRebootBundle.ps1'), [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'Deployment script did not parse.' }
$hashMap = $deploy.Find({
    param($statement)
    $statement -is [Management.Automation.Language.FunctionDefinitionAst] -and
        $statement.Name -ceq 'Get-RelativeFileHashMap'
}, $true)
. ([scriptblock]::Create($hashMap.Extent.Text))
$root = $env:WD_TEST_HOST_STAGE
[IO.File]::WriteAllBytes((Join-Path $root 'wd-fleet.json'), $result.FleetBytes)
[IO.File]::WriteAllBytes((Join-Path $root 'wd_supervisor_loop.json'), $result.SupervisorBytes)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[ordered]@{ ConfigSha256 = $result.ConfigSha256; Files = Get-RelativeFileHashMap $root } |
    ConvertTo-Json -Depth 5 -Compress
"""


def read_staged_bundle(
    path, staging, fleet_template="", supervisor_template="", *, implicit_off_drive=False
):
    return run_host_test(
        path,
        RENDER_BUNDLE,
        WD_TEST_HOST_STAGE=str(staging),
        WD_TEST_HOST_FLEET_TEMPLATE=str(fleet_template),
        WD_TEST_HOST_SUPERVISOR_TEMPLATE=str(supervisor_template),
        WD_TEST_HOST_IMPLICIT_OFF_DRIVE="1" if implicit_off_drive else "0",
    )


def committed_bundle_bytes():
    return {
        name: (REBOOT / name).read_bytes()
        for name in ("wd-fleet.json", "wd_supervisor_loop.json")
    }


def test_no_config_keeps_both_committed_documents_byte_identical(config_path):
    staging = config_path.parent / "stage"
    staging.mkdir()
    result = read_staged_bundle(config_path, staging)

    assert result.returncode == 0, result.stderr
    files = committed_bundle_bytes()
    assert json.loads(result.stdout) == {
        "ConfigSha256": None,
        "Files": {name: hashlib.sha256(raw).hexdigest().upper() for name, raw in files.items()},
    }
    assert {name: (staging / name).read_bytes() for name in files} == files


def test_missing_implicit_off_drive_config_keeps_both_templates(config_path):
    staging = config_path.parent / "stage"
    staging.mkdir()
    result = read_staged_bundle(config_path, staging, implicit_off_drive=True)

    assert result.returncode == 0, result.stderr
    if result.stdout.strip() == "no off-C fixed drive":
        pytest.skip("The runner has no second ready fixed drive.")
    assert json.loads(result.stdout)["ConfigSha256"] is None
    assert {path.name: path.read_bytes() for path in staging.iterdir()} == (
        committed_bundle_bytes()
    )


def test_missing_explicit_off_drive_config_is_rejected():
    result = read_layout(r"D:\wd-fixture-profile\WaggleDance\wd-host.json")

    assert result.returncode != 0
    assert "host config' must be an absolute local C:" in result.stderr


def test_explicit_layout_relocates_paths_preserving_authority_fields(config_path):
    values = example()
    values["machine_root"] = r"C:\WaggleDance User\Työ"
    raw = json.dumps(values, ensure_ascii=False).encode("utf-8")
    config_path.write_bytes(raw)
    staging = config_path.parent / "stage"
    staging.mkdir()
    second_stage = config_path.parent / "stage-again"
    second_stage.mkdir()

    result = read_staged_bundle(config_path, staging)
    repeat = read_staged_bundle(config_path, second_stage)
    assert result.returncode == 0, result.stderr
    assert repeat.returncode == 0, repeat.stderr
    before = committed_bundle_bytes()
    rendered = {name: (staging / name).read_bytes() for name in before}
    assert rendered == {name: (second_stage / name).read_bytes() for name in before}
    assert json.loads(result.stdout) == json.loads(repeat.stdout) == {
        "ConfigSha256": hashlib.sha256(raw).hexdigest(),
        "Files": {
            name: hashlib.sha256(content).hexdigest().upper()
            for name, content in rendered.items()
        },
    }
    assert all(rendered[name] != before[name] for name in before)
    for name, content in rendered.items():
        text = content.decode("utf-8").casefold()
        for old_path in (r"c:\\python", r"s:\\", r"\\users\\"):
            assert old_path not in text, name

    fleet = json.loads(rendered["wd-fleet.json"])
    baseline_fleet = json.loads(before["wd-fleet.json"])
    supervisor = json.loads(rendered["wd_supervisor_loop.json"])
    baseline_supervisor = json.loads(before["wd_supervisor_loop.json"])
    assert fleet["runtime_root"] == supervisor["runtime_root"] == values["bridge_runtime_root"]
    assert fleet["repo_common_git_dir"] == supervisor["tools_consumer"]["expected_common_git_dir"]
    assert fleet["repo_common_git_dir"] == values["primary_repo_root"] + r"\.git"
    assert supervisor["bundle_store"] == values["bundle_store"]
    assert fleet["handshake_root"] == values["handshake_root"]
    recovery = Path(values["handshake_root"]).parent
    assert supervisor["recovery_state_root"] == str(recovery)
    for field in ("readiness_path", "replacement_conflict_path"):
        expected = str(recovery / Path(baseline_fleet["tools_supervisor"][field]).name)
        assert fleet["tools_supervisor"][field] == supervisor["tools_consumer"][field] == expected
    assert fleet["grok_output_directory"] == values["machine_root"]
    for key in ("target_state", "parallel_policy", "deployment"):
        assert fleet[key] == baseline_fleet[key]
    assert baseline_fleet["external_native_runners"]
    assert fleet["external_native_runners"] == []
    assert fleet["bridge_python"] == {
        **baseline_fleet["bridge_python"], "executable": values["bridge_python_executable"]
    }
    for lane, previous in zip(fleet["lanes"], baseline_fleet["lanes"], strict=True):
        expected = dict(previous)
        root = values["lane_worktrees_root"]
        for field in ("prompt", "handoff"):
            expected[field] = values["machine_root"] + previous[field].removeprefix(r"C:\Python")
        if lane["agent"] == "codex-lead-1":
            expected["worktree"] = values["primary_repo_root"]
            expected["conversation_config_baseline"] = {
                **previous["conversation_config_baseline"], "path": values["codex_config_path"]
            }
        else:
            expected["worktree"] = str(Path(root) / Path(previous["worktree"]).name)
        assert lane == expected
    for key in ("target_state", "parallel_policy"):
        assert supervisor[key] == baseline_supervisor[key]
    for key in (
        "sandbox", "approval_policy", "agent_uuid", "expected_head", "expected_branch",
    ):
        assert supervisor["tools_consumer"][key] == baseline_supervisor["tools_consumer"][key]
    tools = supervisor["tools_consumer"]
    prior_tools = baseline_supervisor["tools_consumer"]
    report_path = str(Path(values["machine_root"]) / "grok-scout-reports")
    assert tools["conversation_permissions"] == {
        **prior_tools["conversation_permissions"],
        "additional_writable_roots": [report_path],
    }
    assert prior_tools["prompt"].count(r"C:\Python" + "\\") == 7
    assert tools["prompt"] == prior_tools["prompt"].replace(
        r"C:\Python" + "\\", values["machine_root"] + "\\"
    )


@pytest.mark.parametrize("drift", ["writable_root", "prompt_path"])
def test_host_render_rejects_template_policy_drift(config_path, drift):
    config_path.write_text(json.dumps(example()), encoding="utf-8")
    staging = config_path.parent / "stage"
    staging.mkdir()
    modified = config_path.parent / "supervisor-template.json"
    supervisor = json.loads(committed_bundle_bytes()["wd_supervisor_loop.json"])
    tools = supervisor["tools_consumer"]
    if drift == "writable_root":
        tools["conversation_permissions"]["additional_writable_roots"].append(r"C:\Other")
    else:
        tools["prompt"] = tools["prompt"].replace(
            "WD_REBOOT_STATE_CURRENT.md", "UNEXPECTED_FILE.md"
        )
    modified.write_text(json.dumps(supervisor), encoding="utf-8")

    result = read_staged_bundle(config_path, staging, supervisor_template=modified)

    assert result.returncode != 0
    assert "portable relocation contract" in result.stderr
    assert list(staging.iterdir()) == []


def test_unexpected_template_path_fails_before_staging(config_path):
    config_path.write_text(json.dumps(example()), encoding="utf-8")
    staging = config_path.parent / "stage"
    staging.mkdir()
    modified = config_path.parent / "fleet-template.json"
    original = json.loads(committed_bundle_bytes()["wd-fleet.json"])
    original["tools_supervisor"]["launcher_script"] = r"C:\Other\start-wd-codex-tools.ps1"
    modified.write_text(json.dumps(original), encoding="utf-8")

    result = read_staged_bundle(config_path, staging, modified)

    assert result.returncode != 0
    assert "does not use its expected source root" in result.stderr
    assert list(staging.iterdir()) == []


STAGE_BUNDLE = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$src = $env:WD_TEST_HOST_REBOOT
. (Join-Path $src 'WdHostPaths.ps1')
$tokens = $null
$errors = $null
$deploy = [Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $src 'Deploy-WdRebootBundle.ps1'), [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'Deployment script did not parse.' }
foreach ($name in @('Resolve-FullPath', 'Assert-WdPathWithoutReparse',
        'Read-WdManualExecutionApprovalText', 'Read-WdHostStageTrust', 'Open-WdHostStageExecutable',
        'Initialize-WdHostBundleStage', 'Assert-WdHostConfigManifestBinding',
        'Get-RelativeFileHashMap')) {
    $definition = $deploy.Find({
        param($statement)
        $statement -is [Management.Automation.Language.FunctionDefinitionAst] -and
            $statement.Name -ceq $name
    }, $true)
    . ([scriptblock]::Create($definition.Extent.Text))
}

# Executable fixtures are ordinary data files. No interpreter is run.
function Resolve-WdBridgePythonExecutable {
    param([Parameter(Mandatory)] [string] $ConfiguredPath)
    $file = Assert-WdPathWithoutReparse -Path $ConfiguredPath -TrustedRoot 'C:\' -ExpectedType Leaf
    [pscustomobject]@{ Path = $file; Sha256 = (Get-FileHash -LiteralPath $file).Hash }
}

$root = $env:WD_TEST_HOST_STAGE
$stageInputs = @{
    Root = $root
    HostConfigPath = $env:WD_TEST_HOST_JSON
    MachineRoot = $env:WD_TEST_HOST_MACHINE_ROOT
    BundleStore = $env:WD_TEST_HOST_BUNDLE_STORE
}
$trustSha = ''
if ($env:WD_TEST_HOST_TRUST_PATH) {
    $stageInputs.HostTrust = Read-WdHostStageTrust -Path $env:WD_TEST_HOST_TRUST_PATH -ExpectedSha256 $env:WD_TEST_HOST_TRUST_SHA
    $trustSha = $stageInputs.HostTrust.Sha256
}
$stage = Initialize-WdHostBundleStage @stageInputs
if ($env:WD_TEST_HOST_PREVIOUS_SHA) {
    $saved = [pscustomobject]@{ host_config_sha256 = $env:WD_TEST_HOST_PREVIOUS_SHA }
    if ($env:WD_TEST_HOST_PREVIOUS_TRUST_SHA) {
        $saved | Add-Member -NotePropertyName host_trust_sha256 -NotePropertyValue $env:WD_TEST_HOST_PREVIOUS_TRUST_SHA
    }
    Assert-WdHostConfigManifestBinding -Manifest $saved -ConfigSha256 $stage.ConfigSha256 -TrustSha256 $trustSha
}
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
[ordered]@{
    ConfigSha256 = $stage.ConfigSha256
    BuildPython = $stage.BuildPython.Path
    RuntimePython = $stage.RuntimePython.Path
    Files = Get-RelativeFileHashMap $root
} | ConvertTo-Json -Depth 5 -Compress
"""


@pytest.fixture
def stage_fixture(config_path):
    root = config_path.parent
    stage = root / "stage"
    stage.mkdir()
    source_python = root / "build-python.exe"
    runtime_python = root / "runtime-python.exe"
    source_git = root / "build-git.exe"
    runtime_git = root / "runtime-git.exe"
    for path, content in (
        (source_python, b"python executable fixture"),
        (runtime_python, b"python executable fixture"),
        (source_git, b"git executable fixture"),
        (runtime_git, b"git executable fixture"),
    ):
        path.write_bytes(content)

    files = committed_bundle_bytes()
    fleet = json.loads(files["wd-fleet.json"])
    supervisor = json.loads(files["wd_supervisor_loop.json"])
    fleet["git_executable"] = supervisor["watchers"]["git_executable"] = str(source_git)
    fleet["bridge_python"]["executable"] = str(source_python)
    fleet["tools_supervisor"]["python_executable"] = str(source_python)
    supervisor["tools_consumer"]["python_executable"] = str(source_python)

    values = example()
    values["bridge_python_executable"] = str(runtime_python)
    values["git_executable"] = str(runtime_git)
    config_path.write_text(json.dumps(values), encoding="utf-8")
    for name, data in (("wd-fleet.json", fleet), ("wd_supervisor_loop.json", supervisor)):
        (stage / name).write_text(json.dumps(data), encoding="utf-8")
    return stage, source_python, runtime_python, runtime_git, values


def run_stage_fixture(config_path, stage, values, previous_sha="", *, machine_override=None):
    return run_host_test(
        config_path,
        STAGE_BUNDLE,
        WD_TEST_HOST_STAGE=str(stage),
        WD_TEST_HOST_MACHINE_ROOT=machine_override or values["machine_root"],
        WD_TEST_HOST_BUNDLE_STORE=values["bundle_store"],
        WD_TEST_HOST_PREVIOUS_SHA=previous_sha,
    )


def test_host_staging_uses_committed_build_python_and_hashes_rendered_files(
    config_path, stage_fixture,
):
    stage, build_python, runtime_python, _, values = stage_fixture
    config_sha = hashlib.sha256(config_path.read_bytes()).hexdigest()
    result = run_stage_fixture(config_path, stage, values, config_sha)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "ConfigSha256": config_sha,
        "BuildPython": str(build_python),
        "RuntimePython": str(runtime_python),
        "Files": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest().upper()
            for path in stage.iterdir()
        },
    }
    fleet = json.loads((stage / "wd-fleet.json").read_bytes())
    assert fleet["bridge_python"]["executable"] == str(runtime_python)
    assert fleet["git_executable"] == values["git_executable"]


@pytest.mark.parametrize("entry", ["python", "git", "root"])
def test_host_staging_rejects_unapproved_input_before_changing_templates(
    config_path, stage_fixture, entry,
):
    stage, _, runtime_python, runtime_git, values = stage_fixture
    before = {path.name: path.read_bytes() for path in stage.iterdir()}
    override = None
    if entry == "python":
        runtime_python.write_bytes(b"different python fixture")
        error = "Relocated bridge Python differs"
    elif entry == "git":
        runtime_git.write_bytes(b"different git fixture")
        error = "Relocated Git differs"
    else:
        override = r"C:\Another Machine Root"
        error = "machine root and bundle store must match"

    result = run_stage_fixture(config_path, stage, values, machine_override=override)

    assert result.returncode != 0
    assert error in result.stderr
    assert {path.name: path.read_bytes() for path in stage.iterdir()} == before


def test_host_staging_refuses_configuration_hash_drift(config_path, stage_fixture):
    stage, _, _, _, values = stage_fixture
    before = config_path.read_bytes()
    previous_sha = hashlib.sha256(before).hexdigest()
    config_path.write_bytes(before + b"\n")

    result = run_stage_fixture(config_path, stage, values, previous_sha)

    assert result.returncode != 0
    assert "staged bundle host configuration hash differs" in result.stderr


def test_host_staging_is_explicit_and_precedes_existing_bundle_hash_and_launch():
    source = (REBOOT / "Deploy-WdRebootBundle.ps1").read_text(encoding="utf-8")
    assert source.index("if ($HostConfigPath -cne '' -and -not $StageOnly)") < source.index(
        "$sourceRoot = Resolve-FullPath $PSScriptRoot"
    )
    assert source.index("$hostStage = Initialize-WdHostBundleStage") < source.index(
        "$sourceHashes = Get-RelativeFileHashMap -Root $materializedRebootRoot"
    )
    assert "-PythonExecutable $bridgeBuildPython.Path" in source
    assert source.index("Assert-WdHostConfigManifestBinding -Manifest $installedManifest") < (
        source.index("if ($StageOnly) {\n    Write-Host ''")
    )


@pytest.mark.parametrize("case", ["accepted", "trust_bytes", "git_bytes", "layout_path", "manifest_pin"])
def test_fresh_host_stage_requires_independent_pins(config_path, stage_fixture, case):
    stage, _, runtime_python, runtime_git, values = stage_fixture
    values["primary_repo_root"] = str(REBOOT.parents[2])
    config_path.write_text(json.dumps(values), encoding="utf-8")
    config_sha = hashlib.sha256(config_path.read_bytes()).hexdigest()
    trust_path = config_path.parent / "stage-trust.json"
    trust = {
        "schema": "wd.host-stage-trust.v1",
        "source_commit": "a" * 40,
        "primary_repo_root": values["primary_repo_root"],
        "git_executable": str(runtime_git),
        "git_sha256": hashlib.sha256(runtime_git.read_bytes()).hexdigest(),
        "python_executable": str(runtime_python),
        "python_sha256": hashlib.sha256(runtime_python.read_bytes()).hexdigest(),
    }
    raw = json.dumps(trust).encode("utf-8")
    trust_sha = hashlib.sha256(raw).hexdigest()
    trust_path.write_bytes(raw)
    before = {path.name: path.read_bytes() for path in stage.iterdir()}
    if case == "trust_bytes":
        trust_path.write_bytes(raw + b"\n")
    elif case == "git_bytes":
        runtime_git.write_bytes(b"different data fixture")
    elif case == "layout_path":
        values["git_executable"] = str(runtime_git.with_name("alternate-git.exe"))
        config_path.write_text(json.dumps(values), encoding="utf-8")

    result = run_host_test(
        config_path,
        STAGE_BUNDLE,
        WD_TEST_HOST_STAGE=str(stage),
        WD_TEST_HOST_MACHINE_ROOT=values["machine_root"],
        WD_TEST_HOST_BUNDLE_STORE=values["bundle_store"],
        WD_TEST_HOST_PREVIOUS_SHA=config_sha,
        WD_TEST_HOST_TRUST_PATH=str(trust_path),
        WD_TEST_HOST_TRUST_SHA=trust_sha,
        WD_TEST_HOST_PREVIOUS_TRUST_SHA="b" * 64 if case == "manifest_pin" else trust_sha,
    )

    if case != "accepted":
        assert result.returncode != 0
        assert {
            "trust_bytes": "trust record SHA-256 differs",
            "git_bytes": "executable SHA-256 differs from independent trust",
            "layout_path": "layout does not match independent trust for 'git_executable'",
            "manifest_pin": "staged bundle host trust hash differs",
        }[case] in result.stderr
        if case != "manifest_pin":
            assert {path.name: path.read_bytes() for path in stage.iterdir()} == before
        return

    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["BuildPython"] == observed["RuntimePython"] == str(runtime_python)
    assert observed["ConfigSha256"] == config_sha
    assert observed["Files"]["wd-fleet.json"] == hashlib.sha256(
        (stage / "wd-fleet.json").read_bytes()
    ).hexdigest().upper()


def test_independent_host_stage_trust_precedes_git_and_source_materialization():
    source = (REBOOT / "Deploy-WdRebootBundle.ps1").read_text(encoding="utf-8")
    first_git = source.index("$gitRootProbe = Invoke-GitCapture @gitOptions")
    assert source.index("$hostTrust = Read-WdHostStageTrust") < first_git
    source_pin = source.index("$head -cne $hostTrust.SourceCommit")
    assert first_git < source_pin < source.index("$archiveProbe = Invoke-GitCapture")
    assert source.index("$pythonPin = Open-WdHostStageExecutable") < source.index(
        "$bridgePythonStage = Install-WdBridgePythonSite"
    )
