"""The worker lane launcher opens nothing it cannot verify, and never starts a vendor program here.

Every test builds a throwaway installed package (a deployment manifest pinning the real library,
entry script, configuration, fleet manifest and role files) and drives the library through fake
ports: no Windows Terminal tab, no bridge bootstrap and no Grok or Antigravity process is started.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REBOOT = ROOT / "ops/windows/reboot"
BIN = ROOT / ".agent-bridge/bin"
LIBRARY = REBOOT / "WdWorkerLanes.ps1"
ENTRY = REBOOT / "start-wd-worker-lane.ps1"
SHELLS = sorted({p for p in (shutil.which("powershell.exe"), shutil.which("pwsh")) if p})
needs_powershell = pytest.mark.skipif(not SHELLS, reason="PowerShell required")
GROK, GEMINI = "grok-build-1", "gemini-build-1"
BIN_PREFIX = "tools-bootstrap/.agent-bridge/bin/"
REGISTRY = "tools-bootstrap/configs/bridge_identity_registry.json"

FAKE_CONTEXT = r"""
function Initialize-WdBridgeCodeContext {
    param($BundleRoot, $Deployment, $DefinitionPath, $PythonExecutable, $Generation, $RuntimeRoot)
    $global:context = [ordered]@{
        BundleRoot = $BundleRoot; DefinitionPath = $DefinitionPath; PythonExecutable = $PythonExecutable
        Generation = $Generation; RuntimeRoot = $RuntimeRoot
    }
}
"""
FAKE_SESSION = r"""
param($Agent, $RuntimeRoot, $RepoRoot, $RunId, $Role, $AgentUuid, $Capabilities, $PrimaryRepoRoot,
    [switch] $SkipBridgeRead, [switch] $SkipLiveness, [switch] $SkipWakeWatcher,
    [switch] $SkipHeartbeatJob, [switch] $RequireDedicatedWorktree)
$global:session = [ordered]@{}
foreach ($key in @($PSBoundParameters.Keys | Sort-Object)) { $global:session[$key] = $PSBoundParameters[$key] }
"""

FAKE_READER = r"""
function Read-BridgeIncrementalState {
    param($StatePath)
    $global:calls.Add('cursor-read|' + $StatePath)
    return [pscustomobject]@{ status = $env:FAKE_CURSOR_STATUS; cursor = $null }
}
function Read-BridgeEventTail {
    param($Path, $MaxLines)
    $global:calls.Add('log-end|' + $Path + '|' + $MaxLines)
    return [pscustomobject]@{ status = 'OK'; candidate_cursor = 'end-cursor' }
}
function Write-BridgeIncrementalState {
    param($StatePath, $Cursor, $Metadata)
    $global:calls.Add('cursor-pin|' + $StatePath + '|' + $Cursor + '|session-published=' + ($null -ne $global:session) + '|' + $Metadata.delivery_scope)
}
"""

FAKE_MIND_STARTUP = r"""
function Invoke-WdMindStartupRead {
    param($BundleRoot, $ExpectedManifestHash, $Lane, $Worktree)
    $global:mindStartup = $PSBoundParameters
    return [pscustomobject]@{outcome = 'success'; reason = 'synthetic'}
}
"""

HARNESS = r"""
$ErrorActionPreference = 'Stop'
. __LIBRARY__
$global:calls = New-Object 'System.Collections.Generic.List[string]'
$global:missing = @(__MISSING__)
$global:open = @(__OPEN__)
$global:tabFails = __TAB_FAILS__
$global:programExit = __EXIT__
$global:context = $null
$global:session = $null
$global:mindStartup = $null
$ports = @{
    ResolveApplication = {
        param($Name)
        if ($global:missing -contains $Name) { return '' }
        return ('fake-' + $Name)
    }
    TestLaneOpen       = { param($Agent) return ($global:open -contains $Agent) }
    HoldLane           = {
        param($Agent)
        $global:calls.Add('hold|' + $Agent)
        return (-not ($global:open -contains $Agent))
    }
    StartTab           = {
        param($Terminal, $CommandLine)
        if ($global:tabFails) { throw 'fake terminal failure' }
        $global:calls.Add('tab|' + $Terminal + '|' + $CommandLine)
    }
    InitializeBridge   = { param($Bundle, $Lane, $RunId) $global:calls.Add('bridge|' + [string]$Lane.agent + '|' + $RunId) }
    InvokeProgram      = {
        param($Path, $Arguments)
        $global:calls.Add((@('program', $Path) + @($Arguments)) -join '|')
        $global:LASTEXITCODE = $global:programExit
    }
}
$bundle = __BUNDLE__
$anchor = __ANCHOR__
$failure = $null
$value = $null
try {
    $value = & {
__BODY__
    }
}
catch {
    $failure = $_.Exception.Message
}
$observed = [ordered]@{}
foreach ($name in @('WD_AGENT_PROMPT_FILE', 'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME',
        'GIT_COMMITTER_EMAIL', 'GROK_CLAUDE_HOOKS_ENABLED', 'GROK_CLAUDE_MCPS_ENABLED',
        'WD_REBOOT_EXPECTED_MANIFEST_HASH')) {
    $observed[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
$report = [ordered]@{
    error   = $failure
    value   = @($value | Where-Object { $null -ne $_ })
    calls   = @($global:calls)
    env     = $observed
    context = $global:context
    session = $global:session
    mind_startup = $global:mindStartup
}
'RESULT:' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($report | ConvertTo-Json -Compress -Depth 6)))
"""


def quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def clean_env() -> dict:
    """The lane that runs these tests has a bridge identity; the child must not inherit it."""
    blocked = ("AGENT_BRIDGE_", "WD_", "GIT_AUTHOR_", "GIT_COMMITTER_", "GROK_")
    return {key: value for key, value in os.environ.items() if not key.upper().startswith(blocked)}


class Package:
    """A throwaway installed package under tmp_path."""

    def __init__(self, tmp_path: Path, *, enabled: bool = True, edit=None, with_bridge: bool = False):
        self.root = tmp_path / "bundle"
        self.root.mkdir()
        self.worktrees = tmp_path / "worktrees"
        self.files: dict[str, str] = {}
        self.config = json.loads((REBOOT / "wd-worker-lanes.json").read_text(encoding="utf-8"))
        self.config["enabled"] = enabled
        for lane in self.config["lanes"]:
            lane["worktree"] = str(self.worktrees / lane["agent"])
            (self.worktrees / lane["agent"] / ".git").mkdir(parents=True)
        if edit:
            edit(self.config)
        self.put("WdWorkerLanes.ps1", LIBRARY.read_bytes())
        self.put("WdWakeFleetRoster.ps1", (REBOOT / "WdWakeFleetRoster.ps1").read_bytes())
        self.put("start-wd-worker-lane.ps1", ENTRY.read_bytes())
        self.put("wd-worker-lanes.json", json.dumps(self.config).encode("utf-8"))
        self.put("wd-fleet.json", (REBOOT / "wd-fleet.json").read_bytes())
        for agent in (GROK, GEMINI):
            name = f"wd-worker-role-{agent}.md"
            self.put(name, (REBOOT / name).read_bytes())
        if with_bridge:
            registry = {"identities": {lane["agent"]: lane["agent_uuid"] for lane in self.config["lanes"]}}
            self.put("BridgeCodeContext.ps1", FAKE_CONTEXT.encode("utf-8"))
            self.put("Invoke-WdMindStartupRead.ps1", FAKE_MIND_STARTUP.encode("utf-8"))
            self.put("bridge-code-files.json", b"{}")
            self.put("Invoke-WdBridgePython.ps1", b"# fake\n")
            self.put(BIN_PREFIX + "Start-AgentBridgeSession.ps1", FAKE_SESSION.encode("utf-8"))
            self.put(BIN_PREFIX + "Write-AgentEvent.ps1", b"# fake\n")
            self.put(BIN_PREFIX + "BridgeIncrementalReader.ps1", FAKE_READER.encode("utf-8"))
            self.put(REGISTRY, json.dumps(registry).encode("utf-8"))
        self.seal()

    def put(self, name: str, data: bytes) -> None:
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.files[name] = sha(data)

    def seal(self) -> None:
        manifest = json.dumps({"schema_version": 1, "source_commit": "AB" * 20, "files": self.files})
        (self.root / "deployment-manifest.json").write_bytes(manifest.encode("utf-8"))
        self.anchor = sha(manifest.encode("utf-8"))

    def change(self, name: str) -> None:
        """Change an installed file after the manifest was written."""
        with (self.root / name).open("ab") as stream:
            stream.write(b"\n")

    def lane(self, agent: str) -> dict:
        return next(lane for lane in self.config["lanes"] if lane["agent"] == agent)


def run(shell: str, package: Package, body: str, *, missing=(), opened=(), tab_fails=False, extra_env=None,
        program_exit=0):
    script = (
        HARNESS.replace("__LIBRARY__", quote(package.root / "WdWorkerLanes.ps1"))
        .replace("__MISSING__", ", ".join(quote(name) for name in missing))
        .replace("__OPEN__", ", ".join(quote(name) for name in opened))
        .replace("__TAB_FAILS__", "$true" if tab_fails else "$false")
        .replace("__EXIT__", str(int(program_exit)))
        .replace("__BUNDLE__", quote(package.root))
        .replace("__ANCHOR__", quote(package.anchor))
        .replace("__BODY__", body)
    )
    path = package.root.parent / "harness.ps1"
    path.write_text(script, encoding="utf-8-sig")
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)],
        cwd=package.root.parent, env={**clean_env(), **(extra_env or {})},
        capture_output=True, text=True, timeout=120, check=False,
    )
    marked = [line for line in result.stdout.splitlines() if line.startswith("RESULT:")]
    assert result.returncode == 0 and len(marked) == 1, (result.stdout, result.stderr)
    report = json.loads(base64.b64decode(marked[0][len("RESULT:"):]))
    report["calls"] = [call.split("|") for call in report["calls"]]
    report["stdout"] = result.stdout
    return report


OPEN = "Open-WdWorkerLanes -BundleRoot $bundle -ExpectedManifestHash $anchor -HostPath 'fake-host' -Ports $ports"
START = "Start-WdWorkerLane -BundleRoot $bundle -ExpectedManifestHash $anchor -Agent '{0}' -PassThru -Ports $ports"


def kinds(report) -> list[str]:
    return [call[0] for call in report["calls"]]


@pytest.fixture(params=SHELLS or [None], ids=lambda value: Path(value).stem if value else "none")
def shell(request):
    if request.param is None:
        pytest.skip("PowerShell required")
    return request.param


def test_dormant_package_opens_no_window_and_prepares_no_lane(tmp_path, shell):
    package = Package(tmp_path, enabled=False)
    opened = run(shell, package, OPEN)
    assert opened["error"] is None
    assert opened["value"] == ["Worker lanes: not enabled in this installed package; none opened."]
    assert opened["calls"] == []
    for agent in (GROK, GEMINI):
        started = run(shell, package, START.format(agent))
        assert started["error"] == "worker lanes are not enabled in this installed package"
        assert started["calls"] == [] and started["env"]["WD_AGENT_PROMPT_FILE"] is None


def test_the_tracked_configuration_ships_enabled():
    # Enabled since PR 2222.
    assert json.loads((REBOOT / "wd-worker-lanes.json").read_text(encoding="utf-8"))["enabled"] is True


def test_the_tracked_configuration_passes_the_launchers_own_checks_unchanged(tmp_path, shell):
    package = Package(tmp_path)
    tracked = (REBOOT / "wd-worker-lanes.json").read_bytes()
    package.put("wd-worker-lanes.json", tracked)
    package.seal()
    body = ("$read = Get-WdWorkerLaneBundle -BundleRoot $bundle -ExpectedManifestHash $anchor\n"
            "        @($read.lanes | ForEach-Object { [string]$_.agent + '=' + [string]$_.worktree }) + [string]$read.enabled")
    report = run(shell, package, body)
    assert report["error"] is None
    assert report["value"] == [
        *(f"{lane['agent']}={lane['worktree']}" for lane in json.loads(tracked)["lanes"]), "True"]


def test_ordinary_restore_opens_one_tab_per_lane_and_each_starts_its_program(tmp_path, shell):
    package = Package(tmp_path)
    report = run(shell, package, OPEN)
    assert report["error"] is None
    assert report["value"] == [
        f"Worker lane {GROK}: window requested; it checks the package and then starts grok.exe itself.",
        f"Worker lane {GEMINI}: window requested; it checks the package and then starts agy itself.",
    ]
    # Only the request to Windows Terminal is known here: no line may call a window opened or a lane ready.
    said = " ".join(report["value"]).lower()
    assert "ready" not in said and "opened" not in said and "prepared window" not in said
    assert kinds(report) == ["tab", "tab"]
    entry = str(package.root / "start-wd-worker-lane.ps1")
    for call, agent in zip(report["calls"], (GROK, GEMINI)):
        worktree = package.lane(agent)["worktree"]
        assert call[1] == "fake-wt.exe"
        assert call[2] == (
            f"-w wd-worker-lanes new-tab --title {agent} --suppressApplicationTitle -d {worktree} fake-host "
            f"-NoProfile -ExecutionPolicy Bypass -File {entry} -Agent {agent} "
            f"-ExpectedManifestHash {package.anchor}"
        )
        # The tab gets a fresh environment: no caller's bridge identity can leak into a worker.
        assert "--inheritEnvironment" not in call[2]


def test_dry_run_opens_no_tab(tmp_path, shell):
    report = run(shell, Package(tmp_path), OPEN + " -DryRun")
    assert report["error"] is None and report["calls"] == []
    assert report["value"] == [
        f"Worker lane {agent}: would open (dry run; nothing was started)." for agent in (GROK, GEMINI)
    ]


@pytest.mark.parametrize("case", ["worktree", "program", "terminal", "already_open", "tab_fails"])
def test_a_worker_that_cannot_open_is_named_and_never_raises(tmp_path, shell, case):
    package = Package(tmp_path)
    options = {}
    if case == "worktree":
        shutil.rmtree(package.worktrees / GROK)
    elif case == "program":
        options["missing"] = ["agy"]
    elif case == "terminal":
        options["missing"] = ["wt.exe"]
    elif case == "already_open":
        options["opened"] = [GROK]
    else:
        options["tab_fails"] = True
    report = run(shell, package, OPEN, **options)
    assert report["error"] is None
    grok, gemini = report["value"]
    if case == "worktree":
        assert grok == f"Worker lane {GROK}: NOT opened; its worktree is missing: {package.lane(GROK)['worktree']}."
        assert "then starts agy itself" in gemini and kinds(report) == ["tab"]
    elif case == "program":
        assert "window requested" in grok and kinds(report) == ["tab"]
        assert gemini == f"Worker lane {GEMINI}: NOT opened; agy was not found."
    elif case == "terminal":
        assert [grok, gemini] == [
            f"Worker lane {agent}: NOT opened; Windows Terminal (wt.exe) was not found." for agent in (GROK, GEMINI)
        ]
        assert report["calls"] == []
    elif case == "already_open":
        assert grok == f"Worker lane {GROK}: already open." and "then starts agy itself" in gemini
        assert kinds(report) == ["tab"] and GEMINI in report["calls"][0][2]
    else:
        assert [grok, gemini] == [
            f"Worker lane {agent}: NOT opened; fake terminal failure." for agent in (GROK, GEMINI)
        ]


CHANGED = ["deployment-manifest.json", "WdWorkerLanes.ps1", "WdWakeFleetRoster.ps1", "start-wd-worker-lane.ps1", "wd-worker-lanes.json",
           "wd-fleet.json", f"wd-worker-role-{GROK}.md", f"wd-worker-role-{GEMINI}.md"]


@pytest.mark.parametrize("name", CHANGED)
def test_a_changed_installed_file_refuses_every_lane(tmp_path, shell, name):
    package = Package(tmp_path)
    package.change(name)
    expected = ("worker lane deployment manifest is not externally anchored"
                if name == "deployment-manifest.json" else f"worker lane bundle integrity mismatch: {name}")
    opened = run(shell, package, OPEN)
    assert opened["error"] == expected and opened["calls"] == [] and opened["value"] == []
    # Preparing a window reads only that lane's own role file.
    for agent in (GROK, GEMINI):
        other_role = name.startswith("wd-worker-role-") and agent not in name
        started = run(shell, package, START.format(agent))
        if other_role:
            assert started["error"] is None
            continue
        assert started["error"] == expected
        assert started["calls"] == [] and started["env"]["WD_AGENT_PROMPT_FILE"] is None


@pytest.mark.parametrize("name", CHANGED[1:])
def test_a_file_the_package_does_not_pin_is_refused(tmp_path, shell, name):
    package = Package(tmp_path)
    del package.files[name]
    package.seal()
    report = run(shell, package, OPEN)
    assert report["error"] == f"worker lane bundle does not pin: {name}" and report["calls"] == []


def test_a_failed_bridge_binding_prepares_nothing(tmp_path, shell):
    package = Package(tmp_path)
    body = "\n".join(["$ports.InitializeBridge = { param($Bundle, $Lane, $RunId) throw 'fake bridge refusal' }",
                      START.format(GROK)])
    report = run(shell, package, body)
    assert report["error"] == "fake bridge refusal" and kinds(report) == ["hold"]
    assert report["env"]["WD_AGENT_PROMPT_FILE"] is None and report["env"]["GIT_AUTHOR_NAME"] is None


@pytest.mark.skipif(os.name != "nt", reason="the window probe is a Windows kernel object")
def test_a_window_that_failed_to_bind_does_not_keep_the_lane_marked_as_open(tmp_path, shell):
    # The real hold and the real probe, under a lane name no real window can have.
    probe = "zz-probe-" + os.urandom(6).hex()

    def rename(config: dict) -> None:
        lane = config["lanes"][0]
        lane.update(agent=probe, role_file=f"wd-worker-role-{probe}.md",
                    worktree=str(Path(lane["worktree"]).with_name(probe)))

    package = Package(tmp_path, edit=rename)
    package.put(f"wd-worker-role-{probe}.md", b"# probe role\n")
    package.seal()
    body = "\n".join([
        "$real = Get-WdWorkerLanePorts",
        "$own = @{",
        "    ResolveApplication = $ports.ResolveApplication",
        "    InitializeBridge   = { param($Bundle, $Lane, $RunId) throw 'fake bridge refusal' }",
        "    InvokeProgram      = $ports.InvokeProgram",
        "}",
        "$message = ''",
        f"try {{ Start-WdWorkerLane -BundleRoot $bundle -ExpectedManifestHash $anchor -Agent '{probe}' -Ports $own }}",
        "catch { $message = $_.Exception.Message }",
        f"('{{0}}|{{1}}' -f $message, (& $real.TestLaneOpen '{probe}'))",
    ])
    report = run(shell, package, body)
    assert report["error"] is None and report["value"] == ["fake bridge refusal|False"]


def test_a_hand_enabled_configuration_is_a_changed_file(tmp_path, shell):
    package = Package(tmp_path, enabled=False)
    enabled = dict(package.config, enabled=True)
    (package.root / "wd-worker-lanes.json").write_bytes(json.dumps(enabled).encode("utf-8"))
    report = run(shell, package, OPEN)
    assert report["error"] == "worker lane bundle integrity mismatch: wd-worker-lanes.json"
    assert report["calls"] == []


def test_missing_anchor_or_missing_package_refuses(tmp_path, shell):
    package = Package(tmp_path)
    body = "Open-WdWorkerLanes -BundleRoot $bundle -ExpectedManifestHash '' -HostPath 'fake-host' -Ports $ports"
    assert run(shell, package, body)["error"] == "worker lane deployment manifest is not externally anchored"
    (package.root / "deployment-manifest.json").unlink()
    report = run(shell, package, OPEN)
    assert report["error"] == (
        "worker lanes start only from an installed package: deployment-manifest.json is missing"
    )
    assert report["calls"] == []


def test_the_role_comes_from_the_installed_file_and_a_checkout_copy_is_never_a_fallback(tmp_path, shell):
    # The lane's checkout carries a role file with other bytes than the installed one.
    package = Package(tmp_path)
    name = f"wd-worker-role-{GROK}.md"
    installed = package.root / name
    checkout = Path(package.lane(GROK)["worktree"]) / "ops/windows/reboot" / name
    checkout.parent.mkdir(parents=True)
    checkout.write_bytes(b"# a role text from a checkout that nobody reviewed\n")
    report = run(shell, package, START.format(GROK))
    assert report["error"] is None
    assert report["env"]["WD_AGENT_PROMPT_FILE"] == str(installed)
    assert installed.read_bytes() == (REBOOT / name).read_bytes() != checkout.read_bytes()

    # Now the installed file no longer matches its pin while the checkout holds the pinned bytes.
    checkout.write_bytes((REBOOT / name).read_bytes())
    package.change(name)
    refused = run(shell, package, START.format(GROK))
    assert refused["error"] == f"worker lane bundle integrity mismatch: {name}"
    assert refused["calls"] == [] and refused["env"]["WD_AGENT_PROMPT_FILE"] is None


def test_launcher_started_lane_prepares_the_window_and_then_runs_its_program(tmp_path, shell):
    package = Package(tmp_path)
    report = run(shell, package, START.format(GROK) + " -RunId 'run-7'")
    assert report["error"] is None
    assert kinds(report) == ["hold", "bridge", "program"]
    assert report["calls"][1] == ["bridge", GROK, "run-7"]
    invocation = report["calls"][2]
    assert invocation[:3] == ["program", "fake-grok.exe", "--session-id"]
    session_id = uuid.UUID(invocation[3])
    assert session_id.version == 4 and str(session_id) == invocation[3]
    assert invocation[4:] == package.lane(GROK)["arguments"][2:]
    again = run(shell, package, START.format(GROK) + " -RunId 'run-7'")
    assert uuid.UUID(again["calls"][2][3]) != session_id
    assert report["env"] == {
        "WD_AGENT_PROMPT_FILE": str(package.root / f"wd-worker-role-{GROK}.md"),
        "GIT_AUTHOR_NAME": GROK, "GIT_COMMITTER_NAME": GROK,
        "GIT_AUTHOR_EMAIL": GROK + "@waggledance.invalid", "GIT_COMMITTER_EMAIL": GROK + "@waggledance.invalid",
        "GROK_CLAUDE_HOOKS_ENABLED": "false", "GROK_CLAUDE_MCPS_ENABLED": "false",
        "WD_REBOOT_EXPECTED_MANIFEST_HASH": None,
    }
    assert report["value"][0]["state"] == "ended" and report["value"][0]["run_id"] == "run-7"


def test_no_worker_lane_waits_for_a_hand_typed_command(tmp_path, shell):
    # The operator's decision of 2026-12-01: no manual steps. The Gemini window starts agy itself,
    # with the same first message as the Grok lane, and a lane that asks to wait is refused.
    package = Package(tmp_path)
    report = run(shell, package, START.format(GEMINI))
    assert report["error"] is None
    assert report["value"][0]["state"] == "ended"
    assert report["env"]["WD_AGENT_PROMPT_FILE"] == str(package.root / f"wd-worker-role-{GEMINI}.md")
    assert "WAITING" not in report["stdout"] and "NOT running yet" not in report["stdout"]
    assert kinds(report) == ["hold", "bridge", "program"]
    assert report["calls"][2] == ["program", "fake-agy", *package.lane(GEMINI)["arguments"]]
    assert report["calls"][2][-1] == package.lane(GROK)["arguments"][-1]


def test_a_window_of_another_lane_or_a_second_window_of_the_same_lane_is_refused(tmp_path, shell):
    package = Package(tmp_path)
    other = run(shell, package, START.format(GROK), extra_env={"AGENT_BRIDGE_AGENT": "fable-5"})
    assert other["error"] == "this window already belongs to lane 'fable-5'" and other["calls"] == []
    second = run(shell, package, START.format(GROK), opened=[GROK])
    assert second["error"] == f"worker lane '{GROK}' already has an open window"
    assert kinds(second) == ["hold"] and second["env"]["WD_AGENT_PROMPT_FILE"] is None
    missing = run(shell, package, START.format(GROK), missing=["grok.exe"])
    assert missing["error"] == "grok.exe was not found" and missing["calls"] == []
    unknown = run(shell, package, START.format("claude-rco-1"))
    assert unknown["error"] == "'claude-rco-1' is not a worker lane of this installed package"
    assert unknown["calls"] == []


def _edit(agent: str, **fields):
    def apply(config: dict) -> None:
        next(lane for lane in config["lanes"] if lane["agent"] == agent).update(fields)
    return apply


def _rename_to_fleet_lane(config: dict) -> None:
    lane = config["lanes"][0]
    lane.update(agent="fable-5", role_file="wd-worker-role-fable-5.md",
                worktree=str(Path(lane["worktree"]).with_name("fable-5")))


def _repeat_a_lane(config: dict) -> None:
    config["lanes"].append(dict(config["lanes"][0]))


REFUSED_CONFIGS = {
    "fleet_lane_name": (_rename_to_fleet_lane, "worker lane name belongs to a fleet lane: fable-5"),
    "repeated_lane": (_repeat_a_lane, f"malformed or repeated lane name: {GROK}"),
    "other_role": (_edit(GROK, role="rco-security"), f"worker lane configuration is malformed for {GROK}"),
    "other_start": (_edit(GROK, start="supervisor"), f"worker lane configuration is malformed for {GROK}"),
    "program_path": (_edit(GROK, cli="..\\grok.exe"), f"worker lane configuration is malformed for {GROK}"),
    "role_file_of_another_lane": (_edit(GROK, role_file=f"wd-worker-role-{GEMINI}.md"),
                                  f"worker lane configuration is malformed for {GROK}"),
    "worktree_of_another_lane": (_edit(GROK, worktree="C:\\Python\\waggledance-agent-worktrees\\fable-5"),
                                 f"worker lane configuration is malformed for {GROK}"),
    "relative_worktree": (_edit(GROK, worktree=GROK), f"worker lane configuration is malformed for {GROK}"),
    "bridge_variable": (_edit(GROK, environment={"AGENT_BRIDGE_AGENT": "claude-rco-1"}),
                        f"sets a refused variable for {GROK}"),
    "launcher_variable": (_edit(GROK, environment={"WD_AGENT_PROMPT_FILE": "x"}),
                          f"sets a refused variable for {GROK}"),
    "git_variable": (_edit(GROK, environment={"GIT_AUTHOR_NAME": "codex-lead-1"}),
                     f"sets a refused variable for {GROK}"),
    "quoted_argument": (_edit(GROK, arguments=["--rules", 'say "yes"']),
                        f"refused program argument for {GROK}"),
    # Windows PowerShell 5.1 would drop the first and let the second swallow its closing quote.
    "empty_argument": (_edit(GROK, arguments=["--rules", ""]), f"refused program argument for {GROK}"),
    "argument_ending_in_backslash": (_edit(GROK, arguments=["--add-dir", "C:\\some folder\\"]),
                                     f"refused program argument for {GROK}"),
    # Every worker lane starts its program itself; a lane that would wait for a typed command is refused.
    "start_by_operator": (_edit(GEMINI, start="operator"), f"worker lane configuration is malformed for {GEMINI}"),
    "schema": (lambda config: config.update(schema="wd.worker-lanes.v2"),
               "unsupported worker lane configuration"),
    "enabled_not_boolean": (lambda config: config.update(enabled="true"),
                            "unsupported worker lane configuration"),
    "no_lane": (lambda config: config.update(lanes=[]), "worker lane configuration names no lane"),
}


@pytest.mark.parametrize("case", sorted(REFUSED_CONFIGS))
def test_a_configuration_that_reaches_for_more_than_a_worker_lane_is_refused(tmp_path, shell, case):
    edit, message = REFUSED_CONFIGS[case]
    report = run(shell, Package(tmp_path, edit=edit), OPEN)
    assert report["error"] is not None and message in report["error"], report["error"]
    assert report["calls"] == []


def bind_bridge(agent=GROK):
    return (
        "$loaded = Get-WdWorkerLaneBundle -BundleRoot $bundle -ExpectedManifestHash $anchor\n"
        f"$lane = $loaded.lanes | Where-Object agent -CEQ {quote(agent)}\n"
        "Initialize-WdWorkerLaneBridge -Bundle $loaded -Lane $lane -RunId 'run-9'"
    )


BRIDGE = bind_bridge()


def test_bridge_binding_uses_the_pinned_package_and_publishes_the_live_session_without_watcher_or_heartbeat(tmp_path, shell):
    package = Package(tmp_path, with_bridge=True)
    fleet = json.loads((REBOOT / "wd-fleet.json").read_text(encoding="utf-8"))
    lane = package.lane(GROK)
    report = run(shell, package, BRIDGE)
    assert report["error"] is None
    assert report["session"] == {
        "Agent": GROK, "AgentUuid": lane["agent_uuid"], "Capabilities": lane["capabilities"],
        "PrimaryRepoRoot": fleet["primary_repo_root"], "RepoRoot": lane["worktree"], "Role": "worker",
        "RunId": "run-9", "RuntimeRoot": fleet["runtime_root"],
        "RequireDedicatedWorktree": {"IsPresent": True}, "SkipBridgeRead": {"IsPresent": True},
        "SkipHeartbeatJob": {"IsPresent": True},
        "SkipWakeWatcher": {"IsPresent": True},
    }
    assert report["context"] == {
        "BundleRoot": str(package.root), "DefinitionPath": str(package.root / "bridge-code-files.json"),
        "PythonExecutable": fleet["bridge_python"]["executable"], "Generation": "ab" * 20,
        "RuntimeRoot": fleet["runtime_root"],
    }
    assert report["env"]["WD_REBOOT_EXPECTED_MANIFEST_HASH"] == package.anchor


@pytest.mark.parametrize("status,pinned", [("MISSING", True), ("OK", False), ("LEGACY", False)])
def test_a_first_start_pins_the_inbox_cursor_before_the_session_is_published(tmp_path, shell, status, pinned):
    # Worker wake (operator 2026-12-07): a request written between the session start and the
    # lane's first monitor must not be skipped, so the cursor is pinned before the liveness row.
    package = Package(tmp_path, with_bridge=True)
    fleet = json.loads((REBOOT / "wd-fleet.json").read_text(encoding="utf-8"))
    # The launcher joins with the platform separator (Path.Combine), like os.path.join here.
    shared = os.path.join(fleet["runtime_root"], "shared")
    state = os.path.join(shared, "monitor_" + GROK + ".cursor.json")
    report = run(shell, package, BRIDGE, extra_env={"FAKE_CURSOR_STATUS": status})
    assert report["error"] is None
    cursor_calls = [call for call in report["calls"] if call[0] in ("cursor-read", "log-end", "cursor-pin")]
    if pinned:
        assert cursor_calls == [
            ["cursor-read", state],
            ["log-end", os.path.join(shared, "events.jsonl"), "1"],
            ["cursor-pin", state, "end-cursor", "session-published=False", "agent_inbox"],
        ]
    else:
        # A cursor the lane already has is kept: what came while it was away is still delivered.
        assert cursor_calls == [["cursor-read", state]]
    assert report["session"]["Agent"] == GROK


@pytest.mark.parametrize("agent", [GROK, GEMINI])
def test_enrolled_worker_reads_mind_through_the_pinned_helper(tmp_path, shell, agent):
    package = Package(tmp_path, with_bridge=True)
    lane = package.lane(agent)
    assert "mind_read" in lane["capabilities"]
    report = run(shell, package, bind_bridge(agent))
    assert report["error"] is None
    assert report["mind_startup"] == {
        "BundleRoot": str(package.root),
        "ExpectedManifestHash": package.anchor,
        "Lane": agent,
        "Worktree": lane["worktree"],
    }


@pytest.mark.parametrize("case", ["changed", "unpinned", "throws", "parse_error", "not_enrolled"])
def test_worker_mind_startup_requires_enrollment_and_a_pinned_helper(tmp_path, shell, case):
    package = Package(tmp_path, with_bridge=True)
    helper = "Invoke-WdMindStartupRead.ps1"
    if case == "changed":
        package.change(helper)
        expected = "helper_verification"
    elif case == "unpinned":
        del package.files[helper]
        package.seal()
        expected = "helper_verification"
    elif case in {"throws", "parse_error"}:
        body = b"function Invoke-WdMindStartupRead { throw 'synthetic read failure' }"
        package.put(helper, body if case == "throws" else b"function {")
        package.seal()
        expected = "startup_read" if case == "throws" else "helper_load"
    else:
        package.lane(GROK)["capabilities"].remove("mind_read")
        package.put("wd-worker-lanes.json", json.dumps(package.config).encode("utf-8"))
        package.seal()
        expected = None
    report = run(shell, package, BRIDGE)
    assert report["error"] is None
    assert report["session"]["Agent"] == GROK
    if expected:
        assert f"Mind startup status for {GROK}: refused ({expected})" in report["stdout"]
    else:
        assert "Mind startup status" not in report["stdout"]
    assert report["mind_startup"] is None


@pytest.mark.parametrize("case", ["changed_script", "extra_script", "hidden_extra_script", "starter_not_pinned",
                                  "other_identity", "unregistered", "context"])
def test_bridge_binding_refuses_a_package_that_does_not_verify(tmp_path, shell, case):
    package = Package(tmp_path, with_bridge=True)
    if case == "changed_script":
        package.change(BIN_PREFIX + "Write-AgentEvent.ps1")
        expected = "worker lane bundle integrity mismatch: " + BIN_PREFIX + "Write-AgentEvent.ps1"
    elif case == "extra_script":
        (package.root / BIN_PREFIX / "Unlisted.ps1").write_bytes(b"# not in the package\n")
        expected = "worker lane bridge bootstrap folder does not match the installed package"
    elif case == "hidden_extra_script":
        hidden = package.root / BIN_PREFIX / ".Unlisted.ps1"
        hidden.write_bytes(b"# not in the package\n")
        if os.name == "nt":
            subprocess.run(["attrib", "+h", str(hidden)], check=True)
        expected = "worker lane bridge bootstrap folder does not match the installed package"
    elif case == "starter_not_pinned":
        # Two pinned entries and two files in the folder: a count alone would let the starter run unpinned.
        starter = BIN_PREFIX + "Start-AgentBridgeSession.ps1"
        del package.files[starter]
        package.put(BIN_PREFIX + "nested/Other.ps1", b"# pinned, but it is not the starter\n")
        package.seal()
        expected = "worker lane bundle does not pin: " + starter
    elif case in {"other_identity", "unregistered"}:
        identities = {} if case == "unregistered" else {GROK: package.lane(GEMINI)["agent_uuid"]}
        package.put(REGISTRY, json.dumps({"identities": identities}).encode("utf-8"))
        package.seal()
        expected = f"worker lane is not registered with this identity in the installed package: {GROK}"
    else:
        package.change("BridgeCodeContext.ps1")
        expected = "worker lane bundle integrity mismatch: BridgeCodeContext.ps1"
    report = run(shell, package, BRIDGE)
    assert report["error"] == expected
    assert report["session"] is None and report["env"]["WD_REBOOT_EXPECTED_MANIFEST_HASH"] is None


def entry(shell: str, root: Path, *arguments: str):
    return subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
         str(root / "start-wd-worker-lane.ps1"), *arguments],
        cwd=root, env=clean_env(), capture_output=True, text=True, timeout=120, check=False,
    )


@pytest.mark.parametrize("agent", [GROK, GEMINI])
def test_a_program_that_fails_is_reported_and_its_status_is_not_lost(tmp_path, shell, agent):
    # A lane program that ends with a nonzero status is a failed start, never "ended".
    package = Package(tmp_path)
    report = run(shell, package, START.format(agent), program_exit=23)
    assert kinds(report) == ["hold", "bridge", "program"]
    assert report["error"] == (
        f"worker lane program ended with exit code 23: {package.lane(agent)['cli']}")
    assert report["value"] == []
    clean = run(shell, package, START.format(agent))
    assert clean["error"] is None and clean["value"][0]["state"] == "ended"


def test_entry_script_hands_a_failed_program_status_on_as_the_window_status(tmp_path, shell):
    package = Package(tmp_path)
    # A sealed stand-in library whose lane start reports what the real one reports when the
    # program ends with status 23.
    package.put("WdWorkerLanes.ps1", (
        "function Start-WdWorkerLane { param($BundleRoot, $ExpectedManifestHash, $Agent, $RunId) "
        "throw 'worker lane program ended with exit code 23: agy' }\n").encode("utf-8"))
    package.seal()
    failed = entry(shell, package.root, "-Agent", GEMINI, "-ExpectedManifestHash", package.anchor)
    assert failed.returncode == 23
    assert f"Worker lane {GEMINI}: worker lane program ended with exit code 23: agy" in failed.stdout
    assert "NOT prepared" not in failed.stdout


def test_entry_script_refuses_outside_an_installed_package_and_on_a_changed_library(tmp_path, shell):
    # From a repository checkout there is no deployment manifest at all.
    checkout = entry(shell, REBOOT, "-Agent", GROK, "-ExpectedManifestHash", "A" * 64)
    assert checkout.returncode == 1
    assert f"Worker lane {GROK}: this window is NOT prepared." in checkout.stdout
    assert "not externally anchored" in checkout.stdout
    assert "Start no agent program in this window." in checkout.stdout

    package = Package(tmp_path, enabled=False)
    unanchored = entry(shell, package.root, "-Agent", GROK)
    assert unanchored.returncode == 1 and "not externally anchored" in unanchored.stdout
    other_anchor = entry(shell, package.root, "-Agent", GROK, "-ExpectedManifestHash", "B" * 64)
    assert other_anchor.returncode == 1 and "not externally anchored" in other_anchor.stdout
    assert "not enabled" not in other_anchor.stdout
    dormant = entry(shell, package.root, "-Agent", GROK, "-ExpectedManifestHash", package.anchor)
    assert dormant.returncode == 1
    assert "worker lanes are not enabled in this installed package" in dormant.stdout
    # A changed library would leave a mark if a single line of it ran. The library also checks itself
    # once it is loaded, so only the mark tells "refused before loading" from "refused after".
    mark = tmp_path / "changed-library-ran.txt"
    with (package.root / "WdWorkerLanes.ps1").open("ab") as stream:
        stream.write(f"\nSet-Content -LiteralPath {quote(mark)} -Value ran\n".encode("utf-8"))
    changed = entry(shell, package.root, "-Agent", GROK, "-ExpectedManifestHash", package.anchor)
    assert changed.returncode == 1
    assert "worker lane bundle integrity mismatch: WdWorkerLanes.ps1" in changed.stdout
    assert not mark.exists()

    # The same when the manifest was rewritten to pin the changed library: the caller's anchor decides
    # before anything the manifest names is loaded.
    anchor_before = package.anchor
    package.put("WdWorkerLanes.ps1", (package.root / "WdWorkerLanes.ps1").read_bytes())
    package.seal()
    assert package.anchor != anchor_before
    repinned = entry(shell, package.root, "-Agent", GROK, "-ExpectedManifestHash", anchor_before)
    assert repinned.returncode == 1 and "not externally anchored" in repinned.stdout
    assert not mark.exists()


def _powershell_7_module_folder():
    pwsh = shutil.which("pwsh")
    if not pwsh:
        return None
    # Ask PowerShell 7 for its own home: a Store install resolves "pwsh" to an alias whose folder
    # has no Modules.
    home = subprocess.run([pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "$PSHOME"],
                          capture_output=True, text=True, timeout=120, check=False).stdout.strip()
    modules = Path(home) / "Modules" if home else None
    return modules if modules is not None and modules.is_dir() else None


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1 exists only on Windows")
def test_entry_script_checks_both_hashes_in_a_window_that_inherits_a_powershell_7_module_path(
    tmp_path, monkeypatch,
):
    # A lane started by PowerShell 7 hands its module path to every child. Windows PowerShell 5.1
    # cannot load its script-module commands through that path, and its file hash command is one
    # of them. The entry script decides whether a window is prepared, so it must not need them.
    desktop = shutil.which("powershell.exe")
    modules = _powershell_7_module_folder()
    if not desktop or modules is None:
        pytest.skip("needs Windows PowerShell 5.1 and the module folder of an installed PowerShell 7")
    monkeypatch.setenv("PSModulePath", str(modules))
    control = subprocess.run(
        [desktop, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
         "(Get-FileHash -LiteralPath $env:ComSpec -Algorithm SHA256).Hash"],
        env=clean_env(), capture_output=True, text=True, timeout=120, check=False,
    )
    if control.returncode == 0:
        pytest.skip("this host loads the file hash command through a PowerShell 7 module path")
    assert "Get-FileHash" in control.stderr

    package = Package(tmp_path, enabled=False)
    # The right anchor passes both hash checks: the answer is the library's own, from past them.
    dormant = entry(desktop, package.root, "-Agent", GROK, "-ExpectedManifestHash", package.anchor)
    assert dormant.returncode == 1
    assert "worker lanes are not enabled in this installed package" in dormant.stdout
    assert "Get-FileHash" not in dormant.stdout + dormant.stderr
    # The manifest hash check still decides.
    other_anchor = entry(desktop, package.root, "-Agent", GROK, "-ExpectedManifestHash", "B" * 64)
    assert other_anchor.returncode == 1 and "not externally anchored" in other_anchor.stdout
    assert "not enabled" not in other_anchor.stdout
    # The library hash check still decides, before a line of a changed library runs.
    mark = tmp_path / "changed-library-ran.txt"
    with (package.root / "WdWorkerLanes.ps1").open("ab") as stream:
        stream.write(f"\nSet-Content -LiteralPath {quote(mark)} -Value ran\n".encode("utf-8"))
    changed = entry(desktop, package.root, "-Agent", GROK, "-ExpectedManifestHash", package.anchor)
    assert changed.returncode == 1
    assert "worker lane bundle integrity mismatch: WdWorkerLanes.ps1" in changed.stdout
    assert not mark.exists()


def test_worker_scripts_call_no_command_that_windows_powershell_loads_through_a_module_path():
    # In Windows PowerShell 5.1 these are script-module functions, found through the module path.
    # A window that inherits the path of PowerShell 7 does not have them (see the test above).
    names = ("Get-FileHash", "New-Guid", "New-TemporaryFile", "Format-Hex", "Import-PowerShellDataFile",
             "ConvertFrom-SddlString")
    for path in (LIBRARY, ENTRY):
        text = path.read_text(encoding="utf-8")
        assert [name for name in names if name.lower() in text.lower()] == [], path.name


@pytest.mark.skipif(os.name != "nt", reason="the window probe is a Windows kernel object")
def test_the_real_window_probe_sees_a_held_lane_only_while_it_is_held(tmp_path, shell):
    body = r"""
        $real = Get-WdWorkerLanePorts
        $name = 'zz-probe-' + [Guid]::NewGuid().ToString('N').Substring(0, 12)
        $before = & $real.TestLaneOpen $name
        $first = & $real.HoldLane $name
        $during = & $real.TestLaneOpen $name
        $second = & $real.HoldLane $name
        $global:WdWorkerLaneHold.Dispose()
        $after = & $real.TestLaneOpen $name
        ('{0}|{1}|{2}|{3}|{4}' -f $before, $first, $during, $second, $after)
    """
    report = run(shell, Package(tmp_path), body)
    assert report["error"] is None and report["value"] == ["False|True|True|False|False"]


CONSOLE_PROBE = ("import sys; open(sys.argv[1], 'w').write("
                 "' '.join(str(stream.isatty()) for stream in (sys.stdin, sys.stdout, sys.stderr)))")


@pytest.mark.skipif(os.name != "nt", reason="needs a Windows console")
def test_the_lanes_program_gets_the_console_itself_and_not_a_pipe(tmp_path, shell):
    """A terminal program needs the real console; PowerShell keeps it away from any program whose output it captures.

    The window script below calls Start-WdWorkerLane the way start-wd-worker-lane.ps1 does, with the real
    program port, in a hidden console of its own. The program is this Python, which records what it was given.
    """
    seen = tmp_path / "console.txt"
    package = Package(tmp_path, edit=_edit(GROK, arguments=["-I", "-B", "-c", CONSOLE_PROBE, str(seen)]))
    window = tmp_path / "window.ps1"
    window.write_text("\n".join([
        "$ErrorActionPreference = 'Stop'",
        ". " + quote(package.root / "WdWorkerLanes.ps1"),
        "$ports = @{",
        "    ResolveApplication = { param($Name) return " + quote(sys.executable) + " }",
        "    HoldLane           = { param($Agent) return $true }",
        "    InitializeBridge   = { param($Bundle, $Lane, $RunId) }",
        "}",
        f"Start-WdWorkerLane -BundleRoot {quote(package.root)} -ExpectedManifestHash {quote(package.anchor)} "
        f"-Agent {quote(GROK)} -Ports $ports",
    ]), encoding="utf-8-sig")
    hidden = subprocess.STARTUPINFO()
    hidden.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    hidden.wShowWindow = 0
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(window)],
        cwd=tmp_path, env=clean_env(), creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden,
        timeout=120, check=False,
    )
    assert result.returncode == 0
    assert seen.read_text(encoding="utf-8") == "True True True"


ARGV_PROBE = "import sys, json; open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps(sys.argv[2:]))"


def test_the_tracked_launch_line_reaches_the_program_argument_for_argument(tmp_path, shell):
    """The rules text and the first message hold spaces, and each must arrive as the one argument it is.

    The real program port runs this Python in place of Grok Build, and Python records what it was given.
    """
    tracked = json.loads((REBOOT / "wd-worker-lanes.json").read_text(encoding="utf-8"))["lanes"][0]["arguments"]
    assert len([text for text in tracked if " " in text]) == 2
    seen = tmp_path / "argv.json"
    package = Package(tmp_path, edit=_edit(GROK, arguments=["-I", "-B", "-c", ARGV_PROBE, str(seen), *tracked]))
    window = tmp_path / "window.ps1"
    window.write_text("\n".join([
        "$ErrorActionPreference = 'Stop'",
        ". " + quote(package.root / "WdWorkerLanes.ps1"),
        "$ports = @{",
        "    ResolveApplication = { param($Name) return " + quote(sys.executable) + " }",
        "    HoldLane           = { param($Agent) return $true }",
        "    InitializeBridge   = { param($Bundle, $Lane, $RunId) }",
        "}",
        f"Start-WdWorkerLane -BundleRoot {quote(package.root)} -ExpectedManifestHash {quote(package.anchor)} "
        f"-Agent {quote(GROK)} -Ports $ports",
    ]), encoding="utf-8-sig")
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(window)],
        cwd=tmp_path, env=clean_env(), capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    observed = json.loads(seen.read_text(encoding="utf-8"))
    assert observed[0] == "--session-id" and uuid.UUID(observed[1]).version == 4
    assert observed[2:] == tracked[2:]


def test_the_entry_script_runs_the_lane_as_a_plain_statement():
    # Assigning or piping this call would capture the program's output and take the console from it.
    text = ENTRY.read_text(encoding="utf-8")
    code = text[text.index("#>"):]
    calls = [line for line in code.splitlines()
             if "Start-WdWorkerLane" in line and not line.lstrip().startswith("#")]
    assert calls == [
        "  Start-WdWorkerLane -BundleRoot $PSScriptRoot -ExpectedManifestHash $anchor -Agent $Agent -RunId $RunId"
    ]


def test_an_unknown_port_name_is_refused(tmp_path, shell):
    report = run(shell, Package(tmp_path), "Get-WdWorkerLanePorts -Override @{ StartAnything = { } } | Out-Null")
    assert report["error"] == "unknown worker lane port: StartAnything"


# ---- static checks: these run without PowerShell ----

def _function_body(text: str, name: str) -> list[str]:
    start = text.index("function " + name)
    block = text[start:text.index("return ($quoted -join ' ')", start)]
    lines = [line.strip() for line in block.splitlines()[1:]]
    return [line for line in lines if line and not line.startswith("# Same quoting as")]


def test_terminal_quoting_is_the_fleet_launchers_own():
    fleet = _function_body((REBOOT / "start-wd-all.ps1").read_text(encoding="utf-8"), "Join-WdTerminalArguments")
    worker = _function_body(LIBRARY.read_text(encoding="utf-8"), "Join-WdWorkerTerminalArguments")
    assert worker == fleet and len(worker) > 6


@pytest.mark.parametrize("path", [LIBRARY, ENTRY], ids=lambda value: value.name)
def test_worker_scripts_are_plain_ascii_without_a_byte_order_mark(path):
    # Windows PowerShell reads a script without a byte order mark in the ANSI code page.
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    raw.decode("ascii")


@needs_powershell
def test_the_library_only_defines_functions(tmp_path):
    # The fleet launcher dot-sources it: a parameter or a statement would write into that scope.
    script = tmp_path / "shape.ps1"
    script.write_text(
        "$tokens = $null; $errors = $null\n"
        f"$ast = [Management.Automation.Language.Parser]::ParseFile({quote(LIBRARY)}, [ref]$tokens, [ref]$errors)\n"
        "$other = @($ast.EndBlock.Statements | Where-Object {\n"
        "    $_ -isnot [Management.Automation.Language.FunctionDefinitionAst] })\n"
        "'{0}|{1}|{2}|{3}' -f $errors.Count, ($null -eq $ast.ParamBlock), $other.Count, "
        "@($ast.EndBlock.Statements).Count\n",
        encoding="utf-8-sig",
    )
    result = subprocess.run([SHELLS[0], "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                             str(script)], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    errors, no_parameters, other, functions = result.stdout.strip().split("|")
    assert (errors, no_parameters, other) == ("0", "True", "0") and int(functions) >= 10


@needs_powershell
def test_fleet_roster_helper_contains_only_read_only_validation_functions():
    helper = REBOOT / "WdWakeFleetRoster.ps1"
    script = f"""
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile({quote(helper)}, [ref]$tokens, [ref]$errors)
$other = @($ast.EndBlock.Statements | Where-Object {{ $_ -isnot [Management.Automation.Language.FunctionDefinitionAst] }})
$functions = @($ast.EndBlock.Statements | ForEach-Object {{ $_.Name }} | Sort-Object)
$commands = @($ast.FindAll({{ param($n) $n -is [Management.Automation.Language.CommandAst] }}, $true) |
    ForEach-Object {{ $_.GetCommandName() }} | Sort-Object -Unique)
@{{ errors=$errors.Count; other=$other.Count; functions=$functions; commands=$commands }} | ConvertTo-Json -Compress
"""
    result = subprocess.run([SHELLS[0], "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, timeout=60, check=True)
    parsed = json.loads(result.stdout)
    assert parsed["errors"] == 0 and parsed["other"] == 0
    assert set(parsed["functions"]) == {"Open-WdWakeRosterAuxiliaryPin", "Get-WdWorkerSha256", "ConvertFrom-WdWorkerJsonBytes",
                                         "Read-WdWorkerPinnedBytes", "Get-WdWakeFleetRoster"}
    assert set(parsed["commands"]) <= {"ConvertFrom-Json", "ForEach-Object", "Get-WdWorkerSha256",
                                       "ConvertFrom-WdWorkerJsonBytes", "Read-WdWorkerPinnedBytes",
                                       "Join-Path", "Test-Path", "Assert-WdFleetPathWithoutReparse"}


def _parameters(path: Path, function: str | None = None) -> set[str]:
    text = path.read_text(encoding="utf-8-sig")
    if function:
        text = text[text.index("function " + function):]
    block = text[text.index("param("):]
    block = block[:re.search(r"^\s*\)\s*$", block, re.M).start()]
    return set(re.findall(r"\$([A-Za-z]+)\s*(?:=|,|$)", block, re.M))


def test_the_bridge_binding_passes_only_parameters_the_pinned_scripts_have():
    library = LIBRARY.read_text(encoding="utf-8")
    binding = library[library.index("function Initialize-WdWorkerLaneBridge"):library.index("function Start-WdWorkerLane")]
    session = set(re.findall(r"^\s{8}([A-Za-z]+)\s+=", binding, re.M))
    assert session == {"Agent", "RuntimeRoot", "RepoRoot", "RunId", "Role", "AgentUuid", "Capabilities",
                       "SkipBridgeRead", "SkipWakeWatcher", "SkipHeartbeatJob",
                       "RequireDedicatedWorktree", "PrimaryRepoRoot"}
    assert session <= _parameters(BIN / "Start-AgentBridgeSession.ps1")
    call = binding[binding.index("[void](Initialize-WdBridgeCodeContext"):binding.index("$env:WD_REBOOT_EXPECTED")]
    context = set(re.findall(r"^\s{12}-([A-Za-z]+) ", call, re.M))
    assert context == {"BundleRoot", "Deployment", "DefinitionPath", "PythonExecutable", "Generation", "RuntimeRoot"}
    assert context <= _parameters(REBOOT / "BridgeCodeContext.ps1", "Initialize-WdBridgeCodeContext")
    for switch in ("SkipBridgeRead", "SkipWakeWatcher", "SkipHeartbeatJob", "RequireDedicatedWorktree"):
        assert re.search(rf"^\s{{8}}{switch}\s+= \$true$", binding, re.M), switch
    # Phase 0 (operator 2026-12-07): the starter publishes the live worker session, so a
    # request binds this session and not an older one. Nothing may switch that off again.
    assert "SkipLiveness" not in binding


def test_worker_lane_code_starts_no_watcher_and_writes_on_the_bridge_only_through_the_session_starter():
    for path in (LIBRARY, ENTRY):
        text = path.read_text(encoding="utf-8")
        for needle in ("Get-WdMindReadConfig", "wd_mind", "Watch-Bridge",
                       "Start-BridgeHeartbeat", "Send-Liveness", "Write-AgentEvent", "Invoke-WdGrok",
                       "wd_supervisor", "--inheritEnvironment", "RunAs", "grok-scout", "hourly"):
            assert needle not in text, (path.name, needle)


def test_only_the_ordinary_user_launcher_opens_worker_lanes_and_only_after_the_core_restore():
    deployer = (REBOOT / "Deploy-WdRebootBundle.ps1").read_text(encoding="utf-8")
    assert deployer.count("Open-WdWorkerLanes") == 1 and deployer.count(". $wdWorkerLanes") == 1
    limited = deployer.index("if ($Auto -and -not (Test-WdWrapperAdministrator)) {")
    elevated_refusal = deployer.index("if ($Auto) {", limited)
    pin = deployer.index("[string]$wdBridgeManifest.files.'WdWorkerLanes.ps1'")
    elevation = deployer.index("-Verb RunAs", limited)
    core_done = deployer.index("Write-Host 'Fleet restore complete: four supervised watchers", limited)
    opened = deployer.index("Open-WdWorkerLanes")
    # Pinned and loaded before the one elevation; opened after the core restore, inside the
    # non-elevated automatic branch, and wrapped so that a failure is only a warning.
    assert limited < pin < deployer.index(". $wdWorkerLanes") < elevation < core_done < opened < elevated_refusal
    tail = deployer[core_done:elevated_refusal]
    assert tail.index("try {") < tail.index("Open-WdWorkerLanes") < tail.index("catch {")
    assert "Write-Warning ('Worker lanes were not opened: ' + $_.Exception.Message)" in tail
    assert "throw" not in tail
    for name in ("WdWorkerLanes.ps1", "start-wd-worker-lane.ps1", "wd-worker-lanes.json"):
        assert deployer.count(f"        '{name}',") == 1, name
    # The elevated restore and the lane launcher never open, name or load a worker lane.
    for name in ("start-wd-all.ps1", "start-wd-agent.ps1", "WdBridgeLimitedBootstrap.ps1", "wd_supervisor.ps1"):
        text = (REBOOT / name).read_text(encoding="utf-8-sig")
        assert "WorkerLane" not in text and "worker-lane" not in text, name
