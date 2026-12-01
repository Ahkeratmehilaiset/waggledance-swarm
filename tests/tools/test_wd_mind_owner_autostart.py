"""The Mind owner starts itself at boot (the operator's decision of 2026-12-01: no manual steps).

Open-WdMindOwner (WdWorkerLanes.ps1) asks Windows Terminal for one tab that runs the installed
start-wd-mind-owner.ps1; that window starts the Mind owner with the inputs the installed package
names. Fakes stand in for the terminal and for Start-WdMindManualOwner, so no Mind process,
window or model is started here.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
REBOOT = REPO / "ops" / "windows" / "reboot"
SHELLS = sorted({p for p in (shutil.which("powershell.exe"), shutil.which("pwsh")) if p})
POLICY_SHA = "a" * 64
APPROVAL_SHA = "b" * 64
PYTHON_SHA = "C" * 64

# Stands in for the pinned Start-WdMindManualOwner.ps1: records how it was called and reports the
# state named by WD_TEST_OWNER_STATE.
FAKE_HELPER = r"""
function Start-WdMindManualOwner {
    param([switch] $Enabled, $BundleRoot, $ExpectedManifestHash, $OperatorPolicyPath, $OperatorPolicySha256,
          $OperatorApprovalReferenceSha256, $BridgePythonPath, $BridgePythonSha256, [switch] $IncludeStartupDiagnostics)
    $call = [ordered]@{
        Enabled = [bool]$Enabled; BundleRoot = $BundleRoot; ExpectedManifestHash = $ExpectedManifestHash
        OperatorPolicyPath = $OperatorPolicyPath; OperatorPolicySha256 = $OperatorPolicySha256
        OperatorApprovalReferenceSha256 = $OperatorApprovalReferenceSha256
        BridgePythonPath = $BridgePythonPath; BridgePythonSha256 = $BridgePythonSha256
        IncludeStartupDiagnostics = [bool]$IncludeStartupDiagnostics
    }
    [IO.File]::WriteAllText($env:WD_TEST_OWNER_CALL, ($call | ConvertTo-Json -Compress))
    return [pscustomobject]@{ Token = 'fake' }
}
$global:fakeOwnerState = $env:WD_TEST_OWNER_STATE
function Get-WdMindManualOwnerStatus { param($Owner) [pscustomobject]@{ state = $global:fakeOwnerState } }
function Get-WdMindManualOwnerStartDiagnostic {
    param($Owner)
    if ($env:WD_TEST_OWNER_DIAGNOSTIC) { return [pscustomobject]@{ stage = $env:WD_TEST_OWNER_DIAGNOSTIC } }
    return $null
}
function Stop-WdMindManualOwner {
    param($Owner)
    [IO.File]::AppendAllText($env:WD_TEST_OWNER_CALL + '.stop', "stop`n")
    $global:fakeOwnerState = 'STOPPED'
    [pscustomobject]@{ state = 'STOPPED' }
}
function Get-WdMindManualOwnerCloseDiagnostic { param($Owner) [pscustomobject]@{ reason = 'fake' } }
"""


def elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def clean_env(**extra: str) -> dict:
    blocked = ("AGENT_BRIDGE_", "WD_", "GIT_AUTHOR_", "GIT_COMMITTER_", "GROK_")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(blocked)}
    env.update(extra)
    return env


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


class Package:
    def __init__(self, root: Path, *, helper: str = FAKE_HELPER, pin_entry: bool = True) -> None:
        self.root = root / "bundle"
        self.root.mkdir(parents=True)
        self.files: dict[str, str] = {}
        self.put("start-wd-mind-owner.ps1", (REBOOT / "start-wd-mind-owner.ps1").read_bytes(), pin=pin_entry)
        self.put("WdWorkerLanes.ps1", (REBOOT / "WdWorkerLanes.ps1").read_bytes())
        self.put("Start-WdMindManualOwner.ps1", helper.encode("utf-8"))
        descriptor = json.dumps({"approval_reference_sha256": APPROVAL_SHA, "identifier_policy_sha256": POLICY_SHA,
                                 "schema": "wd.mind-identifier-policy-approval.v1"}, separators=(",", ":"))
        self.put("wd-mind-identifier-policy-approval.json", descriptor.encode("utf-8"))
        self.policy = root / "policy" / "wd-mind-identifier-policy.json"
        self.policy.parent.mkdir()
        self.policy.write_text("{}", encoding="utf-8")
        self.python = str(root / "python.exe")
        manifest = json.dumps({"schema_version": 1, "files": self.files,
                               "bridge_code_package": {"python_executable": self.python,
                                                       "python_executable_sha256": PYTHON_SHA}})
        (self.root / "deployment-manifest.json").write_bytes(manifest.encode("utf-8"))
        self.anchor = sha(manifest.encode("utf-8"))

    def put(self, name: str, data: bytes, *, pin: bool = True) -> None:
        (self.root / name).write_bytes(data)
        if pin:
            self.files[name] = sha(data)

    def reseal(self, *, python: str, python_sha: str) -> None:
        self.python = python
        manifest = json.dumps({"schema_version": 1, "files": self.files,
                               "bridge_code_package": {"python_executable": python,
                                                       "python_executable_sha256": python_sha}})
        (self.root / "deployment-manifest.json").write_bytes(manifest.encode("utf-8"))
        self.anchor = sha(manifest.encode("utf-8"))


@pytest.fixture(params=SHELLS or [None], ids=lambda value: Path(value).stem if value else "none")
def shell(request):
    if request.param is None:
        pytest.skip("PowerShell required")
    return request.param


def open_owner(shell: str, package: Package, anchor: str, *, opened=False, terminal=True, dry_run=False):
    script = f"""
$ErrorActionPreference = 'Stop'
. '{package.root / "WdWorkerLanes.ps1"}'
$global:tabs = New-Object 'System.Collections.Generic.List[string]'
$ports = @{{
    ResolveApplication = {{ param($Name) if ($Name -ceq 'wt.exe' -and {'$true' if terminal else '$false'}) {{ return 'fake-wt.exe' }}; return '' }}
    TestMindOwnerOpen  = {{ return {'$true' if opened else '$false'} }}
    StartTab           = {{ param($Terminal, $CommandLine) $global:tabs.Add($Terminal + '|' + $CommandLine) }}
}}
$line = Open-WdMindOwner -BundleRoot '{package.root}' -ExpectedManifestHash '{anchor}' -HostPath 'fake-host' -Ports $ports{' -DryRun' if dry_run else ''}
'LINE:' + $line
foreach ($tab in $global:tabs) {{ 'TAB:' + $tab }}
"""
    path = package.root.parent / "open.ps1"
    path.write_text(script, encoding="utf-8-sig")
    result = subprocess.run([shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", str(path)], env=clean_env(), capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, (result.stdout, result.stderr)
    lines = [line[5:] for line in result.stdout.splitlines() if line.startswith("LINE:")]
    tabs = [line[4:] for line in result.stdout.splitlines() if line.startswith("TAB:")]
    assert len(lines) == 1
    return lines[0], tabs


def test_open_asks_terminal_for_one_owner_tab_that_runs_the_installed_entry(tmp_path, shell):
    package = Package(tmp_path)
    line, tabs = open_owner(shell, package, package.anchor)
    assert line == "Mind owner: window requested; it checks the package and then starts the Mind owner itself."
    entry = package.root / "start-wd-mind-owner.ps1"
    assert tabs == [
        f"fake-wt.exe|-w wd-mind new-tab --title wd-mind-owner --suppressApplicationTitle -d {package.root} "
        f"fake-host -NoProfile -ExecutionPolicy Bypass -File {entry} -ExpectedManifestHash {package.anchor}"
    ]
    assert "--inheritEnvironment" not in tabs[0]


@pytest.mark.parametrize("case", ["unanchored", "unpinned_entry", "no_terminal", "already_open", "dry_run"])
def test_open_names_every_reason_in_one_line_and_never_throws(tmp_path, shell, case):
    package = Package(tmp_path, pin_entry=case != "unpinned_entry")
    anchor = "D" * 64 if case == "unanchored" else package.anchor
    line, tabs = open_owner(shell, package, anchor, opened=case == "already_open",
                            terminal=case != "no_terminal", dry_run=case == "dry_run")
    assert tabs == []
    assert line == {
        "unanchored": "Mind owner: NOT opened; the deployment manifest is not externally anchored.",
        "unpinned_entry": "Mind owner: NOT opened; worker lane bundle does not pin: start-wd-mind-owner.ps1.",
        "no_terminal": "Mind owner: NOT opened; Windows Terminal (wt.exe) was not found.",
        "already_open": "Mind owner: already open.",
        "dry_run": "Mind owner: would open (dry run; nothing was started).",
    }[case]


def entry(shell: str, package: Package, *, anchor: str | None = None, policy: Path | None = None,
          state: str = "STARTING", diagnostic: str = "", checks: int = 1, extra: dict | None = None,
          child_policy: str | None = "RemoteSigned"):
    # child_policy fixes the window's policy preflight, so a synthetic case does not depend on this
    # machine's execution policy; None reads the machine's real policy.
    call = package.root.parent / "owner-call.json"
    arguments = ["-ExpectedManifestHash", anchor or package.anchor,
                 "-OperatorPolicyPath", str(policy or package.policy),
                 "-StatusIntervalSeconds", "1", "-MaxStatusChecks", str(checks)]
    if child_policy is not None:
        arguments += ["-ChildExecutionPolicyForTest", child_policy]
    variables = {"WD_TEST_OWNER_CALL": str(call), "WD_TEST_OWNER_STATE": state}
    if diagnostic:
        variables["WD_TEST_OWNER_DIAGNOSTIC"] = diagnostic
    variables.update(extra or {})
    command = [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(package.root / "start-wd-mind-owner.ps1"), *arguments]
    if elevated():
        result = run_ordinary(package.root.parent, command, **variables)
    else:
        result = subprocess.run(command, env=clean_env(**variables),
                                capture_output=True, text=True, timeout=120)
    return result, (json.loads(call.read_text(encoding="utf-8")) if call.is_file() else None)


def run_ordinary(folder: Path, command: list[str], **variables: str) -> SimpleNamespace:
    """The owner window refuses an elevated session, so from an elevated test run the window runs
    with an ordinary user token (runas /trustlevel:0x20000) and reports through files. That token
    may not read a folder an elevated run created, so this case's own folder (and nothing above or
    beside it) is first opened to the current user's own account."""
    user = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                          timeout=60, check=True).stdout.strip().split(",")[-1].strip('"')
    assert user.startswith("S-1-5-21-"), user
    grant = subprocess.run(["icacls", str(folder), "/grant", f"*{user}:(OI)(CI)M", "/T", "/Q"],
                           capture_output=True, text=True, timeout=60, check=False)
    assert grant.returncode == 0, grant.stdout + grant.stderr
    out, code, script = folder / "ordinary-out.txt", folder / "ordinary-code.txt", folder / "ordinary.cmd"
    lines = ["@echo off", *(f"set {name}={value}" for name, value in variables.items()),
             " ".join(f'"{part}"' for part in command) + f' > "{out}" 2>&1',
             f'>"{code}" echo %ERRORLEVEL%']
    script.write_bytes(("\r\n".join(lines) + "\r\n").encode("ascii"))
    started = subprocess.run(["runas", "/trustlevel:0x20000", str(script)], capture_output=True, text=True,
                             timeout=60, check=False)
    assert started.returncode == 0, started.stdout + started.stderr
    deadline = time.monotonic() + 60
    while not (code.is_file() and code.read_text(encoding="ascii").strip()):
        assert time.monotonic() < deadline, (
            "the ordinary-token run did not finish: " + (out.read_text(errors="replace") if out.is_file() else "no output"))
        time.sleep(0.25)
    time.sleep(0.25)
    return SimpleNamespace(returncode=int(code.read_text(encoding="ascii").strip()),
                           stdout=out.read_text(encoding="utf-8", errors="replace"), stderr="")


needs_ordinary = pytest.mark.skipif(os.name != "nt", reason="Windows ordinary-user window")


@needs_ordinary
def test_owner_window_starts_the_owner_with_the_inputs_the_package_names(tmp_path, shell):
    package = Package(tmp_path)
    result, call = entry(shell, package)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert call == {
        "Enabled": True, "BundleRoot": str(package.root), "ExpectedManifestHash": package.anchor,
        "OperatorPolicyPath": str(package.policy), "OperatorPolicySha256": POLICY_SHA,
        "OperatorApprovalReferenceSha256": APPROVAL_SHA, "BridgePythonPath": package.python,
        "BridgePythonSha256": PYTHON_SHA, "IncludeStartupDiagnostics": True,
    }
    assert "Mind owner: STARTING" in result.stdout
    assert "A ready Mind also shows STARTING" in result.stdout


@needs_ordinary
@pytest.mark.parametrize("state", ["FAILED", "STOPPED"])
def test_an_owner_that_ended_is_reported_and_the_window_exits_nonzero(tmp_path, shell, state):
    result, call = entry(shell, Package(tmp_path), state=state)
    assert call is not None and result.returncode == 1
    assert f"Mind owner: NOT running. the Mind owner ended ({state})" in result.stdout


@needs_ordinary
def test_a_hold_with_a_start_diagnostic_asks_the_owner_once_to_close_and_ends_nonzero(tmp_path, shell):
    package = Package(tmp_path)
    result, call = entry(shell, package, state="HOLD", diagnostic="ADMISSION_MISSING", checks=5)
    assert call is not None and result.returncode == 1
    assert 'start diagnostic: {"stage":"ADMISSION_MISSING"}' in result.stdout
    assert "asking it to close (cooperative; no process is terminated)" in result.stdout
    assert "Mind owner: NOT running. the Mind owner ended (STOPPED)" in result.stdout
    stops = package.root.parent / "owner-call.json.stop"
    assert stops.read_text(encoding="utf-8").split() == ["stop"]


@needs_ordinary
def test_a_hold_without_a_diagnostic_is_only_reported(tmp_path, shell):
    package = Package(tmp_path)
    result, call = entry(shell, package, state="HOLD", checks=2)
    assert call is not None and result.returncode == 0
    assert "Mind owner: HOLD" in result.stdout and "asking it to close" not in result.stdout
    assert not (package.root.parent / "owner-call.json.stop").exists()


@needs_ordinary
@pytest.mark.parametrize("case", ["unanchored", "missing_policy", "relative_policy", "changed_helper"])
def test_owner_window_refuses_before_any_start(tmp_path, shell, case):
    package = Package(tmp_path)
    anchor = "E" * 64 if case == "unanchored" else None
    policy = None
    if case == "missing_policy":
        policy = tmp_path / "policy" / "absent.json"
    elif case == "relative_policy":
        policy = Path("policy.json")
    elif case == "changed_helper":
        with (package.root / "Start-WdMindManualOwner.ps1").open("ab") as stream:
            stream.write(b"\n")
    result, call = entry(shell, package, anchor=anchor, policy=policy)
    assert result.returncode == 1 and call is None
    assert {
        "unanchored": "Mind owner: NOT running. the deployment manifest is not externally anchored",
        "missing_policy": "Mind owner: NOT running. the private identifier policy is missing: ",
        "relative_policy": "Mind owner: NOT running. the policy path must be an absolute .json path",
        "changed_helper": "Mind owner: NOT running. bundle integrity mismatch: Start-WdMindManualOwner.ps1",
    }[case] in result.stdout


# An inert stand-in for the pinned bridge Python wrapper: it records that the real owner child
# reached it, and ends, so the real Start-WdMindManualOwner reports an ended owner.
INERT_WRAPPER = "[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'child-reached.txt'), ($args -join ' '))\r\nexit 0\r\n"


def child_policy(shell: str) -> str:
    probe = ("foreach ($s in 'MachinePolicy','UserPolicy','CurrentUser','LocalMachine') "
             "{ $p = [string](Get-ExecutionPolicy -Scope $s); if ($p -ne 'Undefined') { $p; exit } }; "
             "if ($PSVersionTable.PSEdition -eq 'Core') { 'RemoteSigned' } else { 'Restricted' }")
    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", probe],
                            capture_output=True, text=True, timeout=60, check=True)
    return result.stdout.strip()


@needs_ordinary
def test_the_real_owner_start_reaches_its_child_or_names_the_blocking_policy(tmp_path, shell):
    # The real pinned helper, not a stand-in: its child shell runs the pinned wrapper, here an inert one.
    package = Package(tmp_path, helper=(REBOOT / "Start-WdMindManualOwner.ps1").read_text(encoding="utf-8"))
    policy_bytes = b'{"synthetic": true}'
    package.policy.write_bytes(policy_bytes)
    python = tmp_path / "python.exe"
    python.write_bytes(b"synthetic python")
    package.put("Invoke-WdBridgePython.ps1", INERT_WRAPPER.encode("utf-8"))
    (package.root / "tools-bootstrap" / "tools").mkdir(parents=True)
    package.put("tools-bootstrap/tools/wd_mind_runtime_child.py", b"# inert\n")
    descriptor = json.dumps({"approval_reference_sha256": APPROVAL_SHA,
                             "identifier_policy_sha256": hashlib.sha256(policy_bytes).hexdigest(),
                             "schema": "wd.mind-identifier-policy-approval.v1"}, separators=(",", ":"))
    package.put("wd-mind-identifier-policy-approval.json", descriptor.encode("utf-8"))
    package.reseal(python=str(python), python_sha=sha(python.read_bytes()))
    result, _ = entry(shell, package, checks=20, child_policy=None)
    reached = package.root / "child-reached.txt"
    if child_policy(shell) in {"Restricted", "AllSigned"}:
        assert result.returncode == 1 and not reached.exists()
        assert "so the Mind owner's child cannot run its pinned wrapper script" in result.stdout
    else:
        assert reached.is_file(), result.stdout
        assert reached.read_text(encoding="utf-8").startswith("tools/wd_mind_runtime_child.py -VerifyPackage")
        assert result.returncode == 1 and "Mind owner: NOT running. the Mind owner ended" in result.stdout


def powershell_7_module_folder() -> Path | None:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        return None
    home = subprocess.run([pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "$PSHOME"],
                          capture_output=True, text=True, timeout=120, check=False).stdout.strip()
    modules = Path(home) / "Modules" if home else None
    return modules if modules is not None and modules.is_dir() else None


@needs_ordinary
def test_a_windows_powershell_tab_with_a_powershell_7_module_path_still_reads_the_policy_and_starts(tmp_path):
    # A tab can inherit a PowerShell 7 module path, through which Windows PowerShell 5.1 cannot
    # load its policy command; the window loads it from its own home, so the owner still starts.
    desktop = shutil.which("powershell.exe")
    modules = powershell_7_module_folder()
    if not desktop or modules is None:
        pytest.skip("needs Windows PowerShell 5.1 and the module folder of an installed PowerShell 7")
    control = subprocess.run(
        [desktop, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "Get-ExecutionPolicy -Scope LocalMachine"],
        env=clean_env(PSModulePath=str(modules)), capture_output=True, text=True, timeout=120, check=False)
    if control.returncode == 0 and not control.stderr.strip():
        pytest.skip("this host loads the policy command through a PowerShell 7 module path")
    package = Package(tmp_path)
    result, call = entry(desktop, package, extra={"PSModulePath": str(modules)}, child_policy=None)
    assert "Get-ExecutionPolicy" not in result.stdout + result.stderr
    if child_policy(desktop) in {"Restricted", "AllSigned"}:
        # The command loaded and read this machine's policy, which blocks the child: named, no start.
        assert call is None and result.returncode == 1
        assert "the PowerShell execution policy for a new process is" in result.stdout
    else:
        assert call is not None and result.returncode == 0, result.stdout
        assert "Mind owner: STARTING" in result.stdout


@needs_ordinary
@pytest.mark.parametrize("blocking", ["Restricted", "AllSigned"])
def test_a_blocking_child_policy_is_named_before_any_start(tmp_path, shell, blocking):
    result, call = entry(shell, Package(tmp_path), child_policy=blocking)
    assert call is None and result.returncode == 1
    assert (f"Mind owner: NOT running. the PowerShell execution policy for a new process is {blocking}, "
            "so the Mind owner's child cannot run its pinned wrapper script") in result.stdout


def test_the_bundle_installs_the_owner_window_and_the_auto_wrapper_opens_it_after_the_worker_lanes():
    deploy = (REBOOT / "Deploy-WdRebootBundle.ps1").read_text(encoding="utf-8")
    assert "        'start-wd-mind-owner.ps1',\n" in deploy.replace("\r\n", "\n")
    workers = deploy.index("Open-WdWorkerLanes `")
    owner = deploy.index("Open-WdMindOwner `")
    assert workers < owner < deploy.index("if ($Auto) {", owner)
