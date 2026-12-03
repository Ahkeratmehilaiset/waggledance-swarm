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
import sys
import time
import uuid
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
    $global:fakeOwnerState = if ($env:WD_TEST_OWNER_STOP_STATE) { $env:WD_TEST_OWNER_STOP_STATE } else { 'STOPPED' }
    [pscustomobject]@{ state = $global:fakeOwnerState }
}
function Get-WdMindManualOwnerCloseDiagnostic { param($Owner) [pscustomobject]@{ reason = 'fake' } }
"""


def own_window_name() -> str:
    # Each test window holds its own name, never the real Mind owner window's of this computer.
    return "Local\\WaggleDanceMindOwnerTest-" + uuid.uuid4().hex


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

    def reseal(self, *, python: str, python_sha: str, **more: str) -> None:
        self.python = python
        manifest = json.dumps({"schema_version": 1, "files": self.files, **more,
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
          child_policy: str | None = "RemoteSigned", close_request: Path | None = None):
    # child_policy fixes the window's policy preflight, so a synthetic case does not depend on this
    # machine's execution policy; None reads the machine's real policy.
    call = package.root.parent / "owner-call.json"
    arguments = ["-ExpectedManifestHash", anchor or package.anchor,
                 "-OperatorPolicyPath", str(policy or package.policy),
                 "-StatusIntervalSeconds", "1", "-MaxStatusChecks", str(checks)]
    if child_policy is not None:
        arguments += ["-ChildExecutionPolicyForTest", child_policy]
    if close_request is not None:
        arguments += ["-CloseRequestPathForTest", str(close_request)]
    arguments += ["-OwnerWindowNameForTest", own_window_name()]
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


def run_ordinary(folder: Path, command: list[str], *, wait: bool = True, seconds: float = 60,
                 **variables: str) -> SimpleNamespace:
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
    if not wait:
        return SimpleNamespace(returncode=None, stdout="", stderr="")
    deadline = time.monotonic() + seconds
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


# The operator's close key (Q, then Y) and what a closed window does to the owner's child. The
# confirmed request is given through the window's test-only file switch, since a test has no
# keyboard; everything after the request is the window's real code.

def confirmed_close(tmp_path: Path) -> Path:
    path = tmp_path / "close-requested.txt"
    path.write_text("y", encoding="ascii")
    return path


@needs_ordinary
def test_a_confirmed_close_request_stops_the_owner_once_and_the_window_reports_the_clean_end(tmp_path, shell):
    package = Package(tmp_path)
    result, call = entry(shell, package, checks=30, close_request=confirmed_close(tmp_path))
    assert call is not None and result.returncode == 2, (result.stdout, result.stderr)
    assert "Mind owner: closing at your request (cooperative; no process is terminated)." in result.stdout
    assert "Mind owner: closed at your request (STOPPED). This window can be closed now." in result.stdout
    assert "NOT running" not in result.stdout
    assert (package.root.parent / "owner-call.json.stop").read_text(encoding="utf-8").split() == ["stop"]


@needs_ordinary
def test_a_close_request_that_ends_in_a_failed_owner_is_printed_as_not_running(tmp_path, shell):
    package = Package(tmp_path)
    result, call = entry(shell, package, checks=30, close_request=confirmed_close(tmp_path),
                         extra={"WD_TEST_OWNER_STOP_STATE": "FAILED"})
    assert call is not None and result.returncode == 1
    assert "Mind owner: closing at your request" in result.stdout
    assert "closed at your request" not in result.stdout
    assert "Mind owner: NOT running. the Mind owner ended (FAILED)" in result.stdout
    assert 'close diagnostic: {"reason":"fake"}' in result.stdout


@needs_ordinary
def test_a_refused_start_that_is_already_closing_is_not_relabelled_by_a_close_request(tmp_path, shell):
    package = Package(tmp_path)
    result, call = entry(shell, package, state="HOLD", diagnostic="POLICY", checks=30,
                         close_request=confirmed_close(tmp_path))
    assert call is not None and result.returncode == 1
    assert "The Mind owner refused its start; asking it to close" in result.stdout
    assert "at your request" not in result.stdout
    assert "Mind owner: NOT running. the Mind owner ended (STOPPED)" in result.stdout
    assert (package.root.parent / "owner-call.json.stop").read_text(encoding="utf-8").split() == ["stop"]


@needs_ordinary
@pytest.mark.parametrize("sign", ["folder", "manifest"])
@pytest.mark.parametrize("switch", ["close", "name"])
def test_the_close_test_switches_are_refused_in_an_installed_bundle(tmp_path, shell, switch, sign):
    # An installed bundle's manifest names its source commit and its folder is named by that
    # commit. With either sign the file switch (a close with no confirmation) and a second window
    # name are refused before anything starts; the manifest sign holds on any path to the package.
    package = Package(tmp_path)
    commit = "0123456789abcdef0123456789abcdef01234567"
    if sign == "folder":
        installed = package.root.with_name(commit)
        package.root.rename(installed)
        package.root = installed
    else:
        package.reseal(python=package.python, python_sha=PYTHON_SHA, source_commit=commit)
    command = [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(package.root / "start-wd-mind-owner.ps1"),
               "-ExpectedManifestHash", package.anchor, "-OperatorPolicyPath", str(package.policy),
               "-StatusIntervalSeconds", "1", "-MaxStatusChecks", "1", "-ChildExecutionPolicyForTest", "RemoteSigned"]
    command += (["-CloseRequestPathForTest", str(confirmed_close(tmp_path))] if switch == "close"
                else ["-OwnerWindowNameForTest", own_window_name()])
    call = tmp_path / "owner-call.json"
    variables = {"WD_TEST_OWNER_CALL": str(call), "WD_TEST_OWNER_STATE": "STARTING"}
    if elevated():
        result = run_ordinary(tmp_path, command, **variables)
    else:
        result = subprocess.run(command, env=clean_env(**variables), capture_output=True, text=True, timeout=120)
    assert result.returncode == 1 and not call.exists()
    assert "Mind owner: NOT running. the test-only switches are refused in an installed bundle" in result.stdout


@needs_ordinary
def test_without_a_close_request_the_owner_is_never_asked_to_stop(tmp_path, shell):
    package = Package(tmp_path)
    absent = tmp_path / "close-requested.txt"
    result, call = entry(shell, package, checks=3, close_request=absent)
    assert call is not None and result.returncode == 0
    assert "closing at your request" not in result.stdout
    assert not (package.root.parent / "owner-call.json.stop").exists()


def test_the_close_key_asks_for_a_confirmation_and_ctrl_c_is_a_key_not_an_end():
    # Static: the keyboard route cannot run without a console, so its shape is pinned here.
    source = (REBOOT / "start-wd-mind-owner.ps1").read_text(encoding="utf-8")
    assert "[Console]::TreatControlCAsInput = $true" in source
    assert "[ConsoleKey]::Q" in source and "[ConsoleModifiers]::Control" in source
    ask = source.index("Close the Mind owner? Press Y within 30 seconds")
    confirm = source.index("$answer.Key -eq [ConsoleKey]::Y", ask)
    assert confirm < source.index("The Mind owner keeps running.", ask)
    # A console error switches the key off and keeps the window (and so the owner) running.
    failed = source.index("The close key stopped working in this window. The Mind owner keeps running.", confirm)
    assert source.index("$script:WdMindOwnerKeyboard = $false", confirm) < failed
    assert "[Console]::TreatControlCAsInput = $false" in source[source.rindex("finally {"):]
    # Exactly two cooperative close calls exist: the refused start and the operator's request.
    assert source.count("Stop-WdMindManualOwner -Owner $owner") == 2
    assert "Stop-Process" not in source and ".Kill(" not in source


# Stands in for the pinned bridge Python wrapper as the owner's child: it speaks the owner status
# lines that the real Start-WdMindManualOwner accepts, then waits on its control pipe as the real
# child does (wd_mind_runtime_child.py read_stop: one read, end of input is a close request).
PROTOCOL_WRAPPER = r"""
$manifest = $env:WD_REBOOT_EXPECTED_MANIFEST_HASH.ToLowerInvariant()
$stdout = [Console]::OpenStandardOutput()
function Send-State([string] $State) {
    $line = '{"authority":"none","caller_authentication":"UNKNOWN","index_refresh":"NOT_SCHEDULED",' +
        '"manifest_sha256":"' + $manifest + '","schema":"wd.mind-local-owner-status.v1",' +
        '"source_authentication":"UNKNOWN","state":"' + $State + '"}' + "`n"
    $bytes = [Text.Encoding]::ASCII.GetBytes($line)
    $stdout.Write($bytes, 0, $bytes.Length)
    $stdout.Flush()
}
Send-State 'STARTING'
$self = [string]$PID + ' ' + (Get-Process -Id $PID).StartTime.ToFileTimeUtc()
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'child-started.txt'), $self)
$buffer = New-Object byte[] 1
$count = [Console]::OpenStandardInput().Read($buffer, 0, 1)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'child-control-read.txt'), [string]$count)
try { Send-State 'STOPPED'; $reported = 'reported' } catch { $reported = 'status-pipe-closed' }
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'child-end.txt'), $reported)
exit 0
"""


def protocol_package(tmp_path: Path) -> Package:
    package = Package(tmp_path, helper=(REBOOT / "Start-WdMindManualOwner.ps1").read_text(encoding="utf-8"))
    policy_bytes = b'{"synthetic": true}'
    package.policy.write_bytes(policy_bytes)
    python = tmp_path / "python.exe"
    python.write_bytes(b"synthetic python")
    package.put("Invoke-WdBridgePython.ps1", PROTOCOL_WRAPPER.encode("utf-8"))
    (package.root / "tools-bootstrap" / "tools").mkdir(parents=True)
    package.put("tools-bootstrap/tools/wd_mind_runtime_child.py", b"# inert\n")
    descriptor = json.dumps({"approval_reference_sha256": APPROVAL_SHA,
                             "identifier_policy_sha256": hashlib.sha256(policy_bytes).hexdigest(),
                             "schema": "wd.mind-identifier-policy-approval.v1"}, separators=(",", ":"))
    package.put("wd-mind-identifier-policy-approval.json", descriptor.encode("utf-8"))
    package.reseal(python=str(python), python_sha=sha(python.read_bytes()))
    return package


def wait_for(path: Path, seconds: float, why: str) -> str:
    deadline = time.monotonic() + seconds
    while not path.is_file():
        assert time.monotonic() < deadline, why
        time.sleep(0.2)
    time.sleep(0.2)
    return path.read_text(encoding="utf-8")


@needs_ordinary
def test_the_close_key_reaches_the_real_owner_child_as_end_of_input_and_its_end_is_reported(tmp_path, shell):
    # The real pinned helper and its real pipes: the request closes the child's control pipe, the
    # child reads end of input, reports STOPPED, and the window prints the clean end.
    if child_policy(shell) in {"Restricted", "AllSigned"}:
        pytest.skip("this machine's execution policy blocks the owner's child shell")
    package = protocol_package(tmp_path)
    result, _ = entry(shell, package, checks=60, child_policy=None, close_request=confirmed_close(tmp_path))
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert (package.root / "child-control-read.txt").read_text(encoding="utf-8") == "0"
    assert (package.root / "child-end.txt").read_text(encoding="utf-8") == "reported"
    assert "Mind owner: closed at your request (STOPPED)." in result.stdout


def end_leftover_child(package: Package) -> None:
    # Only this test's own stand-in child, and only if it never ended. It wrote its process id and
    # its start time itself. A handle is taken first, so the id cannot pass to another process
    # while it is checked; the live process must then have that start time. An id that was reused
    # by another process has another start time and is left alone.
    started, ended = package.root / "child-started.txt", package.root / "child-end.txt"
    if not started.is_file() or ended.is_file():
        return
    pid, _, start = started.read_text(encoding="utf-8").strip().partition(" ")
    if not (pid.isdigit() and start.isdigit()):
        return
    probe = ("$p = Get-Process -Id ([int]$env:WD_TEST_PID) -ErrorAction SilentlyContinue; "
             "if ($p) { $null = $p.Handle; "
             "if ($p.StartTime.ToFileTimeUtc() -eq [long]$env:WD_TEST_START) { $p.Kill() } }")
    subprocess.run([SHELLS[0], "-NoProfile", "-NonInteractive", "-Command", probe],
                   env={**os.environ, "WD_TEST_PID": pid, "WD_TEST_START": start},
                   capture_output=True, timeout=60, check=False)


# Runs the window inside a real pseudo console, the same thing a Windows Terminal tab gives it: the
# window sees a keyboard, keys arrive as a person's key presses, and closing the pseudo console is
# what closing the tab does (the console close event, not a process end from outside). It runs as
# its own Python process so that an elevated test run can start it with an ordinary user token.
CONSOLE_DRIVER = r"""
import ctypes, json, re, sys, threading, time
from ctypes import wintypes
from pathlib import Path

config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
result = {"exit_code": None, "error": "", "text": "", "steps": []}
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
HANDLE, DWORD, VOIDP = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR), ("dwX", DWORD), ("dwY", DWORD), ("dwXSize", DWORD),
                ("dwYSize", DWORD), ("dwXCountChars", DWORD), ("dwYCountChars", DWORD),
                ("dwFillAttribute", DWORD), ("dwFlags", DWORD), ("wShowWindow", wintypes.WORD),
                ("cbReserved2", wintypes.WORD), ("lpReserved2", VOIDP), ("hStdInput", HANDLE),
                ("hStdOutput", HANDLE), ("hStdError", HANDLE)]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", VOIDP)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", HANDLE), ("hThread", HANDLE), ("dwProcessId", DWORD), ("dwThreadId", DWORD)]


def api(name, restype, *argtypes):
    function = getattr(k32, name)
    function.restype, function.argtypes = restype, argtypes
    return function


CreatePipe = api("CreatePipe", wintypes.BOOL, ctypes.POINTER(HANDLE), ctypes.POINTER(HANDLE), VOIDP, DWORD)
CreatePseudoConsole = api("CreatePseudoConsole", ctypes.c_long, COORD, HANDLE, HANDLE, DWORD, ctypes.POINTER(HANDLE))
ClosePseudoConsole = api("ClosePseudoConsole", None, HANDLE)
InitializeList = api("InitializeProcThreadAttributeList", wintypes.BOOL, VOIDP, DWORD, DWORD,
                     ctypes.POINTER(ctypes.c_size_t))
UpdateList = api("UpdateProcThreadAttribute", wintypes.BOOL, VOIDP, DWORD, ctypes.c_size_t, VOIDP,
                 ctypes.c_size_t, VOIDP, VOIDP)
CreateProcessW = api("CreateProcessW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR, VOIDP, VOIDP,
                     wintypes.BOOL, DWORD, VOIDP, wintypes.LPCWSTR, ctypes.POINTER(STARTUPINFOEXW),
                     ctypes.POINTER(PROCESS_INFORMATION))
WaitForSingleObject = api("WaitForSingleObject", DWORD, HANDLE, DWORD)
GetExitCodeProcess = api("GetExitCodeProcess", wintypes.BOOL, HANDLE, ctypes.POINTER(DWORD))
TerminateProcess = api("TerminateProcess", wintypes.BOOL, HANDLE, wintypes.UINT)
ReadFile = api("ReadFile", wintypes.BOOL, HANDLE, VOIDP, DWORD, ctypes.POINTER(DWORD), VOIDP)
WriteFile = api("WriteFile", wintypes.BOOL, HANDLE, VOIDP, DWORD, ctypes.POINTER(DWORD), VOIDP)
CloseHandle = api("CloseHandle", wintypes.BOOL, HANDLE)


def need(ok, what):
    if not ok:
        raise OSError(what + " failed: " + str(ctypes.get_last_error()))


screen, gate = bytearray(), threading.Lock()


def drain(handle):
    buffer, count = ctypes.create_string_buffer(65536), DWORD()
    while ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None) and count.value:
        with gate:
            screen.extend(buffer.raw[:count.value])


def text():
    with gate:
        raw = bytes(screen)
    return re.sub(rb"\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[=>]", b"", raw).decode("utf-8", "replace")


def shown(needle):
    return re.sub(r"\s+", "", needle) in re.sub(r"\s+", "", text())


def running(process):
    return WaitForSingleObject(process, 0) != 0


process = console = None
closed = False
try:
    in_read, in_write, out_read, out_write = HANDLE(), HANDLE(), HANDLE(), HANDLE()
    need(CreatePipe(ctypes.byref(in_read), ctypes.byref(in_write), None, 0), "input pipe")
    need(CreatePipe(ctypes.byref(out_read), ctypes.byref(out_write), None, 0), "output pipe")
    console = HANDLE()
    need(CreatePseudoConsole(COORD(250, 50), in_read, out_write, 0, ctypes.byref(console)) == 0, "pseudo console")
    CloseHandle(in_read)
    CloseHandle(out_write)
    threading.Thread(target=drain, args=(out_read,), daemon=True).start()
    size = ctypes.c_size_t()
    InitializeList(None, 1, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    need(InitializeList(attributes, 1, 0, ctypes.byref(size)), "attribute list")
    need(UpdateList(attributes, 0, 0x00020016, console, ctypes.sizeof(HANDLE), None, None), "console attribute")
    startup = STARTUPINFOEXW()
    startup.StartupInfo.cb = ctypes.sizeof(startup)
    # Empty standard handles on purpose: otherwise the window inherits this driver's redirected
    # output and prints past the pseudo console.
    startup.StartupInfo.dwFlags = 0x00000100
    startup.lpAttributeList = ctypes.cast(attributes, VOIDP)
    information = PROCESS_INFORMATION()
    command = ctypes.create_unicode_buffer(config["command_line"])
    need(CreateProcessW(None, command, None, None, False, 0x00080000, None, None, ctypes.byref(startup),
                        ctypes.byref(information)), "window start")
    process = information.hProcess
    for step in config["steps"]:
        kind, value = step
        deadline = time.monotonic() + 60
        if kind == "file":
            while not Path(value).is_file():
                if time.monotonic() > deadline or not running(process):
                    raise TimeoutError("no file " + Path(value).name)
                time.sleep(0.1)
        elif kind == "shown":
            while not shown(value):
                if time.monotonic() > deadline or not running(process):
                    raise TimeoutError("not shown: " + value)
                time.sleep(0.1)
        elif kind == "wait":
            time.sleep(float(value))
        elif kind == "absent":
            time.sleep(1.5)
            if Path(value).exists():
                raise AssertionError("already there: " + Path(value).name)
        elif kind == "key":
            data, count = value.encode("ascii"), DWORD()
            need(WriteFile(in_write, data, len(data), ctypes.byref(count), None), "key")
        elif kind == "close_console":
            closed = True
            threading.Thread(target=ClosePseudoConsole, args=(console,), daemon=True).start()
        elif kind == "exit":
            if WaitForSingleObject(process, 120000) != 0:
                raise TimeoutError("the window did not end")
        else:
            raise ValueError(kind)
        result["steps"].append(kind)
except BaseException as error:
    result["error"] = type(error).__name__ + ": " + str(error)
finally:
    if process is not None:
        if running(process) and not closed:
            closed = True
            threading.Thread(target=ClosePseudoConsole, args=(console,), daemon=True).start()
        if WaitForSingleObject(process, 20000) != 0:
            result["error"] += " | the window had to be ended by this driver"
            TerminateProcess(process, 9)
            WaitForSingleObject(process, 10000)
        code = DWORD()
        if GetExitCodeProcess(process, ctypes.byref(code)):
            result["exit_code"] = code.value
    time.sleep(0.5)
    result["text"] = text()
    Path(config["result"]).write_text(json.dumps(result), encoding="utf-8")
"""


def in_console(tmp_path: Path, shell: str, package: Package, steps: list, **variables: str) -> dict:
    """The window in a pseudo console, started exactly as the Windows Terminal tab starts it."""
    folder = package.root.parent
    command = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", str(package.root / "start-wd-mind-owner.ps1"),
               "-ExpectedManifestHash", package.anchor, "-OperatorPolicyPath", str(package.policy),
               "-StatusIntervalSeconds", "1", "-OwnerWindowNameForTest", own_window_name()]
    driver, config, result = folder / "console-driver.py", folder / "console-config.json", folder / "console-result.json"
    driver.write_text(CONSOLE_DRIVER, encoding="utf-8")
    config.write_text(json.dumps({"command_line": subprocess.list2cmdline(command), "steps": steps,
                                  "result": str(result)}), encoding="utf-8")
    try:
        if elevated():
            run_ordinary(folder, [sys.executable, str(driver), str(config)], seconds=420, **variables)
        else:
            subprocess.run([sys.executable, str(driver), str(config)], env=clean_env(**variables), capture_output=True,
                           text=True, timeout=420, check=False)
        assert result.is_file(), "the console driver left no result"
        return json.loads(result.read_text(encoding="utf-8"))
    finally:
        end_leftover_child(package)


def needs_child_shell(shell: str) -> None:
    if child_policy(shell) in {"Restricted", "AllSigned"}:
        pytest.skip("this machine's execution policy blocks the owner's child shell")


KEY_HINT = "To close the Mind owner, press Q here and confirm with Y."
ASK = "Close the Mind owner? Press Y within 30 seconds"


@needs_ordinary
@pytest.mark.parametrize("first", ["q", "\x03"], ids=["q", "ctrl-c"])
def test_in_a_real_console_the_key_and_y_close_the_real_owner_child_and_the_tab_keeps_the_result(tmp_path, shell, first):
    # Real keyboard, real pinned helper, real pipes. Ctrl+C is read as a key: it asks, it does not
    # end the window under the owner. The Y is pressed the moment the question is on screen and
    # is not lost: one Y is enough.
    needs_child_shell(shell)
    package = protocol_package(tmp_path)
    started = str(package.root / "child-started.txt")
    got = in_console(tmp_path, shell, package, [["file", started], ["shown", KEY_HINT], ["key", first],
                                                 ["shown", ASK], ["key", "y"], ["exit", ""]])
    assert got["error"] == "" and got["exit_code"] == 2, got
    assert (package.root / "child-control-read.txt").read_text(encoding="utf-8") == "0"
    assert (package.root / "child-end.txt").is_file()
    shown_text = "".join(got["text"].split())
    for line in ("Mind owner: closing at your request (cooperative; no process is terminated).",
                 "While the owner is closing its state reads HOLD. That is normal, not a fault.",
                 "Mind owner: STOPPED",
                 "Mind owner: closed at your request (STOPPED). This window can be closed now."):
        assert "".join(line.split()) in shown_text, got["text"]
    assert "NOTrunning" not in shown_text


@needs_ordinary
def test_in_a_real_console_any_other_answer_keeps_the_owner_running(tmp_path, shell):
    needs_child_shell(shell)
    package = protocol_package(tmp_path)
    started = str(package.root / "child-started.txt")
    # Other keys are ignored; Q then N is a declined request. The owner's child has read nothing
    # from its control pipe at that point (the driver then closes the console to end the case).
    got = in_console(tmp_path, shell, package, [["file", started], ["shown", KEY_HINT], ["key", "x"], ["key", "y"],
                                                 ["key", "q"], ["shown", ASK], ["key", "n"],
                                                 ["shown", "The Mind owner keeps running."],
                                                 ["absent", str(package.root / "child-control-read.txt")]])
    assert got["error"] == "", got
    assert "closingatyourrequest" not in "".join(got["text"].split()), got["text"]


@needs_ordinary
def test_in_a_real_console_keys_that_arrive_with_the_request_are_not_its_confirmation(tmp_path, shell):
    # A paste or a held key delivers Q and Y together. Those Y keys travelled with the request,
    # before the question was on screen, so they are dropped; a Y pressed after it closes the owner.
    needs_child_shell(shell)
    package = protocol_package(tmp_path)
    started = str(package.root / "child-started.txt")
    got = in_console(tmp_path, shell, package, [["file", started], ["shown", KEY_HINT], ["key", "qyyy"],
                                                 ["shown", ASK],
                                                 ["absent", str(package.root / "child-control-read.txt")],
                                                 ["key", "y"], ["exit", ""]])
    assert got["error"] == "" and got["exit_code"] == 2, got
    assert got["text"].count("Close the Mind owner?") == 1, got["text"]


@needs_ordinary
def test_in_a_real_console_the_key_after_a_refused_start_only_says_the_close_is_under_way(tmp_path, shell):
    # The window asked a refused start to close and the owner has not ended yet. Q does not ask
    # again and sends nothing more; it says that the close was already requested.
    needs_child_shell(shell)
    package = Package(tmp_path)
    call = tmp_path / "owner-call.json"
    got = in_console(tmp_path, shell, package,
                     [["shown", KEY_HINT], ["shown", "The Mind owner refused its start; asking it to close"],
                      ["key", "q"], ["shown", "The close was already requested."], ["key", "y"], ["wait", "2"]],
                     WD_TEST_OWNER_CALL=str(call), WD_TEST_OWNER_STATE="HOLD", WD_TEST_OWNER_DIAGNOSTIC="POLICY",
                     WD_TEST_OWNER_STOP_STATE="HOLD")
    assert got["error"] == "", got
    shown_text = "".join(got["text"].split())
    assert "ClosetheMindowner?" not in shown_text and "atyourrequest" not in shown_text, got["text"]
    assert (tmp_path / "owner-call.json.stop").read_text(encoding="utf-8").split() == ["stop"]


@needs_ordinary
def test_a_closed_tab_gives_the_real_owner_child_end_of_input_and_the_child_ends_by_itself(tmp_path, shell):
    # Closing the pseudo console is what a closed Windows Terminal tab does: the window gets the
    # console close event. The owner's child has no console of its own, so the event does not
    # reach it; it reads end of input on its control pipe and ends by itself. Its last status has
    # no reader any more, which is why the card names the Q key and not the tab's close button.
    needs_child_shell(shell)
    package = protocol_package(tmp_path)
    started = str(package.root / "child-started.txt")
    got = in_console(tmp_path, shell, package, [["file", started], ["shown", KEY_HINT], ["close_console", ""],
                                                 ["file", str(package.root / "child-control-read.txt")],
                                                 ["file", str(package.root / "child-end.txt")]])
    assert got["error"] == "", got
    assert (package.root / "child-control-read.txt").read_text(encoding="utf-8") == "0"
    assert "closingatyourrequest" not in "".join(got["text"].split())


def process_row(pid: int) -> dict | None:
    probe = ("$p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $env:WD_TEST_PID); if ($p) { "
             "@{ name = [string]$p.Name; parent = [int]$p.ParentProcessId; command = [string]$p.CommandLine } | "
             "ConvertTo-Json -Compress }")
    found = subprocess.run([SHELLS[0], "-NoProfile", "-NonInteractive", "-Command", probe],
                           env={**os.environ, "WD_TEST_PID": str(pid)}, capture_output=True, text=True,
                           timeout=60, check=True)
    return json.loads(found.stdout) if found.stdout.strip() else None


@needs_ordinary
def test_a_window_ended_from_outside_gives_the_real_owner_child_end_of_input_and_the_child_ends(tmp_path, shell):
    # The harshest end of the window (no handler of the window runs). The child's control pipe has
    # its only write end in the window, so the child still reads end of input and ends by itself.
    needs_child_shell(shell)
    package = protocol_package(tmp_path)
    script = package.root / "start-wd-mind-owner.ps1"
    command = [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(script), "-ExpectedManifestHash", package.anchor,
               "-OperatorPolicyPath", str(package.policy), "-StatusIntervalSeconds", "1",
               "-OwnerWindowNameForTest", own_window_name()]
    direct = None
    if elevated():
        run_ordinary(package.root.parent, command, wait=False)
    else:
        direct = subprocess.Popen(command, env=clean_env(), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        child = int(wait_for(package.root / "child-started.txt", 120, "the owner's child did not start").split()[0])
        # The window is the child's own parent, and it is this test's window: its script path is
        # unique to this test's folder. Nothing else is ever ended here.
        row = process_row(child)
        assert row is not None
        parent = process_row(row["parent"])
        assert parent is not None and parent["name"].lower() in {"powershell.exe", "pwsh.exe"}
        assert str(script) in parent["command"]
        assert not (package.root / "child-control-read.txt").exists()
        ended = subprocess.run(["taskkill", "/F", "/PID", str(row["parent"])], capture_output=True, text=True,
                               timeout=30, check=False)
        assert ended.returncode == 0, ended.stdout + ended.stderr
        assert wait_for(package.root / "child-control-read.txt", 30,
                        "the child did not read end of input after its window ended") == "0"
        wait_for(package.root / "child-end.txt", 30, "the child did not end")
    finally:
        if direct is not None and direct.poll() is None:
            direct.kill()
        end_leftover_child(package)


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
