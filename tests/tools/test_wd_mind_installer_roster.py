"""From a worker roster to the installer's verdict on a Mind message policy.

The installer decides in two production steps whether a message policy must
name three or five builder sources: the roster helper lists the enrolled Mind
workers, and the message-policy validator is called with a switch that is on
when that list is not empty. Other tests call the validator with the switch
set by hand. This one runs both production functions in the installer's own
order, so a roster decides the switch.

The two functions are cut out of their source files with the PowerShell
parser and called on synthetic objects. The installer is not run, nothing is
built or deployed, and no live file is read. One case reads the two tracked
roster files of this checkout.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REBOOT = ROOT / "ops" / "windows" / "reboot"
DEPLOY = REBOOT / "Deploy-WdRebootBundle.ps1"
STARTUP = REBOOT / "Invoke-WdMindStartupRead.ps1"

CORE = ("codex-lead-1", "codex-tools-1", "fable-5")
WORKERS = ("grok-build-1", "gemini-build-1")
FIVE = CORE + WORKERS
NEEDS_FIVE = "Mind enrolled worker package requires all five builder sources"
NEEDS_THREE = "Mind full runtime policy requires the three core sources"
NOT_A_SOURCE = "Mind message policy lane differs"
PARTIAL = "partial Mind worker roster"

# The installer's own two lines between the roster and the validator.
_INSTALLER_LINK = (
    "$mindWorkers = @(Get-WdMindEnrolledWorkerNames -Config $workerConfig -Fleet $materializedFleet)",
    "$withMindWorkers = $mindWorkers.Count -gt 0",
    "-WithMindWorkers:$withMindWorkers",
    "Assert-WdMindRuntimeMessagePolicy $parsed['wd-mind-message-policy.json'] -WithMindWorkers:$WithMindWorkers",
)

_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$wanted = @(
    @($env:WD_TEST_STARTUP, 'Get-WdMindEnrolledWorkerNames'),
    @($env:WD_TEST_DEPLOY, 'Assert-WdMindRuntimeKeys'),
    @($env:WD_TEST_DEPLOY, 'Assert-WdMindRuntimeMessagePolicy'))
foreach ($pair in $wanted) {
    $tokens = $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile($pair[0], [ref]$tokens, [ref]$errors)
    if ($errors) { throw $errors[0] }
    $name = $pair[1]
    $fn = $ast.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name}, $true)
    if ($null -eq $fn) { throw ('function not found: ' + $name) }
    . ([scriptblock]::Create($fn.Extent.Text))
}
$workerConfig = Get-Content -Raw -LiteralPath $env:WD_TEST_WORKERS | ConvertFrom-Json
$fleet = Get-Content -Raw -LiteralPath $env:WD_TEST_FLEET | ConvertFrom-Json
$policy = Get-Content -Raw -LiteralPath $env:WD_TEST_POLICY | ConvertFrom-Json
try {
    $mindWorkers = @(Get-WdMindEnrolledWorkerNames -Config $workerConfig -Fleet $fleet)
    $withMindWorkers = $mindWorkers.Count -gt 0
    Assert-WdMindRuntimeMessagePolicy $policy -WithMindWorkers:$withMindWorkers
    'ok enrolled=' + $mindWorkers.Count
} catch { $_.Exception.Message }
"""


def _shells() -> list[str]:
    return [shell for shell in (shutil.which("powershell.exe"), shutil.which("pwsh")) if shell]


def _uuid(index: int) -> str:
    return "00000000-0000-4000-8000-%012d" % index


def _fleet() -> dict:
    """Only the part of a fleet file the roster helper reads: four lanes and the tools supervisor."""
    lanes = ("codex-lead-1", "claude-rco-1", "claude-rco-2", "fable-5")
    return {"lanes": [{"agent": agent, "agent_uuid": _uuid(index)} for index, agent in enumerate(lanes, 1)],
            "tools_supervisor": {"agent": "codex-tools-1", "agent_uuid": _uuid(9)}}


def _roster(mind_readers: tuple[str, ...], enabled: bool = True) -> dict:
    return {"schema": "wd.worker-lanes.v1", "enabled": enabled,
            "lanes": [{"agent": agent, "role": "worker", "agent_uuid": _uuid(index),
                       "capabilities": ["mind_read"] if agent in mind_readers else []}
                      for index, agent in enumerate(WORKERS, 20)]}


def _policy(lanes: tuple[str, ...]) -> dict:
    return {"schema": "wd.mind-content-policy.v3", "lanes": list(lanes), "types": ["message"],
            "task_scope": "all_tasks", "removed_source_refs": [],
            "max_message_chars": 256, "max_chunk_chars": 64}


def _verdict(shell: str, folder: Path, roster, fleet, lanes: tuple[str, ...]) -> str:
    """Run the two production functions in the installer's order; a Path stands for a tracked file."""
    paths = {}
    for name, value in (("WORKERS", roster), ("FLEET", fleet), ("POLICY", _policy(lanes))):
        if isinstance(value, Path):
            paths[name] = value
            continue
        paths[name] = folder / (name.lower() + ".json")
        paths[name].write_text(json.dumps(value), encoding="ascii")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("WD_") and not key.startswith("AGENT_BRIDGE_")}
    env.update(WD_TEST_DEPLOY=str(DEPLOY), WD_TEST_STARTUP=str(STARTUP))
    env.update({"WD_TEST_" + name: str(path) for name, path in paths.items()})
    run = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", _HARNESS],
                         env=env, capture_output=True, text=True, check=False, timeout=60)
    assert run.returncode == 0, run.stderr
    return run.stdout.strip()


def test_the_harness_repeats_the_installers_own_link_between_roster_and_validator() -> None:
    deploy = DEPLOY.read_text(encoding="utf-8-sig")
    for line in _INSTALLER_LINK:
        assert line in deploy, line
    assert "function Get-WdMindEnrolledWorkerNames {" in STARTUP.read_text(encoding="utf-8-sig")
    assert "$mindWorkers = @(Get-WdMindEnrolledWorkerNames -Config $workerConfig -Fleet $fleet)" in _HARNESS
    assert _INSTALLER_LINK[1] in _HARNESS and _INSTALLER_LINK[2] in _HARNESS


@pytest.mark.parametrize("shell", _shells())
@pytest.mark.parametrize("name,lanes,expected", [
    ("complete", FIVE, "ok enrolled=2"),
    ("complete_other_order", tuple(reversed(FIVE)), "ok enrolled=2"),
    ("core_only", CORE, NEEDS_FIVE),
    ("one_worker_missing", CORE + ("grok-build-1",), NEEDS_FIVE),
    ("other_worker_missing", CORE + ("gemini-build-1",), NEEDS_FIVE),
    ("one_core_missing", ("codex-lead-1", "fable-5") + WORKERS, NEEDS_FIVE),
    ("workers_only", WORKERS, NEEDS_FIVE),
    ("empty", (), NEEDS_FIVE),
    ("a_reviewer_added", FIVE + ("claude-rco-1",), NOT_A_SOURCE),
])
def test_an_enrolled_roster_takes_only_the_complete_five_source_policy(shell, tmp_path, name, lanes, expected) -> None:
    assert _verdict(shell, tmp_path, _roster(WORKERS), _fleet(), lanes) == expected


@pytest.mark.parametrize("shell", _shells())
@pytest.mark.parametrize("name,roster", [
    ("no_worker_reads_mind", _roster(())),
    ("roster_switched_off", _roster(WORKERS, enabled=False)),
    ("switched_off_and_no_reader", _roster((), enabled=False)),
])
@pytest.mark.parametrize("lanes,expected", [
    (CORE, "ok enrolled=0"),
    (("codex-lead-1", "fable-5"), NEEDS_THREE),
    ((), NEEDS_THREE),
    (FIVE, NOT_A_SOURCE),
    (CORE + ("grok-build-1",), NOT_A_SOURCE),
])
def test_a_roster_without_enrolled_workers_takes_only_the_three_core_sources(
        shell, tmp_path, name, roster, lanes, expected) -> None:
    assert _verdict(shell, tmp_path, roster, _fleet(), lanes) == expected


@pytest.mark.parametrize("shell", _shells())
@pytest.mark.parametrize("reader", WORKERS)
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("lanes", [CORE, FIVE])
def test_a_roster_with_one_enrolled_worker_is_refused_before_any_policy_is_judged(
        shell, tmp_path, reader, enabled, lanes) -> None:
    assert _verdict(shell, tmp_path, _roster((reader,), enabled=enabled), _fleet(), lanes) == PARTIAL


@pytest.mark.parametrize("shell", _shells())
def test_the_tracked_roster_of_this_checkout_requires_the_five_source_policy(shell, tmp_path) -> None:
    roster, fleet = REBOOT / "wd-worker-lanes.json", REBOOT / "wd-fleet.json"
    tracked = json.loads(roster.read_text(encoding="utf-8-sig"))
    readers = sorted(row["agent"] for row in tracked["lanes"] if "mind_read" in row["capabilities"])
    # The expectation below holds for this roster; a changed roster must change this test knowingly.
    assert tracked["enabled"] is True and readers == sorted(WORKERS)
    assert _verdict(shell, tmp_path, roster, fleet, FIVE) == "ok enrolled=2"
    assert _verdict(shell, tmp_path, roster, fleet, CORE) == NEEDS_FIVE
