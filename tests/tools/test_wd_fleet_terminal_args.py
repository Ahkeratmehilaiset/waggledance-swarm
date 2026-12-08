"""Check the fleet lane command line without starting Windows Terminal."""

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


REPO = Path(__file__).resolve().parents[2]
LAUNCHER = REPO / "ops" / "windows" / "reboot" / "start-wd-all.ps1"
POWERSHELL = shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(
    os.name != "nt" or not POWERSHELL,
    reason="Requires Windows PowerShell and the Windows command-line parser.",
)

CAPTURE_LAUNCH = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$case = $env:WD_TEST_FLEET_TERMINAL_CASE | ConvertFrom-Json
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:WD_TEST_FLEET_LAUNCHER, [ref]$tokens, [ref]$parseErrors
)
if ($parseErrors.Count) { throw 'Fleet launcher did not parse' }
$join = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -ceq 'Join-WdTerminalArguments'
}, $true)
if ($null -ne $join) { . ([scriptblock]::Create($join.Extent.Text)) }
$loops = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.ForEachStatementAst] -and
        $node.Condition.Extent.Text -ceq '$laneStates' -and
        $node.Body.Extent.Text.Contains('Start-Process -FilePath $wtPath')
}, $true))
if ($loops.Count -ne 1) { throw 'Expected exactly one lane dispatch loop' }

$script:captures = @()
function Start-Process {
    param([string] $FilePath, [string[]] $ArgumentList, [switch] $PassThru)
    $script:captures += [pscustomobject]@{
        file = $FilePath
        arguments = ($ArgumentList -join ' ')
        pass_thru = [bool]$PassThru
    }
}

$laneStates = @([pscustomobject]@{
    live = @()
    native_lead = [bool]$case.native_lead
    lane = [pscustomobject]@{ agent = $case.agent; worktree = $case.worktree }
})
$expectedSupervisorExecutable = $case.powershell
$agentLauncher = $case.launcher
$ManifestPath = $case.manifest
$RunId = 'wd-fixture'
$handshakeDirectory = $case.handshake
$bundleManifestAnchor = 'A' * 64
$ExternalSessionsPath = $case.external_sessions
$ExternalSessionsHash = 'b' * 64
$launched = @()
# Launcher state set before the dispatch loop. Paired cases turn on the paired
# wake and the native wake pins; the lane gets the pins only as the native lead
# or as a listed native monitor, which the cases keep apart.
$wdLimitedOwnsPublisher = [bool]$case.paired_wake
$manifest = [pscustomobject]@{ lanes = @([pscustomobject]@{ agent = $case.agent }) }
$nativeWakePins = $null
if ($case.paired_wake) {
    $nativeWakePins = @{
        FleetRecordSha256 = 'C' * 64
        LogGeneration = 'd' * 32
        NativeMonitorAgents = @($case.native_monitors)
    }
}
$wtPath = 'inert-fixture-wt.exe'
& ([scriptblock]::Create($loops[0].Extent.Text)) 6>$null
if ($script:captures.Count -ne 1) { throw 'Fixture did not capture one process' }
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$script:captures[0] | ConvertTo-Json -Compress
"""


def parse_windows_command_line(arguments):
    parse = ctypes.WinDLL("shell32", use_last_error=True).CommandLineToArgvW
    parse.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
    parse.restype = ctypes.POINTER(wintypes.LPWSTR)
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = ctypes.c_void_p
    count = ctypes.c_int()
    argv = parse("fixture.exe " + arguments, ctypes.byref(count))
    if not argv:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return [argv[index] for index in range(1, count.value)]
    finally:
        free(ctypes.cast(argv, ctypes.c_void_p))


@pytest.mark.parametrize(
    ("root", "has_external_sessions", "paired_wake", "agent", "native_lead", "native_monitors"),
    [
        (r"C:\WaggleDance", False, False, "codex-tools-1", False, []),
        ("C:\\Fleet Root\\Ty\u00f6", False, False, "codex-tools-1", False, []),
        ("C:\\Fleet Root\\Ty\u00f6; notes", True, False, "codex-tools-1", False, []),
        ("C:\\Fleet Root\\Paired; wake", True, True, "codex-tools-1", False, ["codex-tools-1"]),
        # The native lead gets the pins without being a listed native monitor.
        ("C:\\Fleet Root\\Lead; wake", True, True, "codex-lead-1", True, ["codex-tools-1"]),
        # A paired lane that is neither gets paired control but no pins.
        ("C:\\Fleet Root\\Plain; wake", False, True, "codex-tools-1", False, ["claude-rco-1"]),
        # Without paired wake the native lead gets no pins.
        (r"C:\WaggleDance", False, False, "codex-lead-1", True, []),
    ],
    ids=[
        "ascii-no-spaces",
        "unicode-spaces",
        "literal-semicolon-and-external-sessions",
        "paired-wake-and-native-monitor-pins",
        "paired-wake-and-native-lead-pins",
        "paired-wake-without-pins",
        "native-lead-without-paired-wake",
    ],
)
def test_lane_dispatch_preserves_terminal_argument_boundaries(
    root, has_external_sessions, paired_wake, agent, native_lead, native_monitors
):
    case = {
        "worktree": root + r"\Worktrees\tools",
        "powershell": (
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
            if " " not in root
            else root + r"\System Tools\powershell.exe"
        ),
        "launcher": root + r"\Bundle\start-wd-agent.ps1",
        "manifest": root + r"\Bundle\wd-fleet.json",
        "handshake": root + r"\State\handshakes",
        "external_sessions": (
            root + r"\State\external sessions.json" if has_external_sessions else ""
        ),
        "paired_wake": paired_wake,
        "agent": agent,
        "native_lead": native_lead,
        "native_monitors": native_monitors,
    }
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", CAPTURE_LAUNCH],
        env={
            **os.environ,
            "WD_TEST_FLEET_LAUNCHER": str(LAUNCHER),
            "WD_TEST_FLEET_TERMINAL_CASE": json.dumps(case),
        },
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    captured = json.loads(result.stdout)
    assert captured["file"] == "inert-fixture-wt.exe"
    assert captured["pass_thru"] is True
    wire_args = parse_windows_command_line(captured["arguments"])
    # Terminal's new-tab parser uses an unescaped semicolon as a separator,
    # and removes one backslash when an escaped semicolon is a literal.
    assert all(not re.search(r"(?<!\\);", arg) for arg in wire_args)
    args = [arg.replace(r"\;", ";") for arg in wire_args]
    expected = [
        "-w", "new", "new-tab", "--inheritEnvironment",
        "--title", agent, "--suppressApplicationTitle",
        "-d", case["worktree"], case["powershell"],
        "-STA", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", case["launcher"], "-ManifestPath", case["manifest"],
        "-Agent", agent, "-RunId", "wd-fixture",
        "-HandshakeDirectory", case["handshake"],
        "-ExpectedManifestHash", "A" * 64,
    ]
    if paired_wake:
        expected.append("-PairedWakeControl")
    if paired_wake and (native_lead or agent in native_monitors):
        expected.extend(["-WakeFleetRecordSha256", "C" * 64, "-WakeLogGeneration", "d" * 32])
    if has_external_sessions:
        expected.extend(
            ["-ExternalSessionsPath", case["external_sessions"], "-ExternalSessionsHash", "b" * 64]
        )
    assert args == expected
