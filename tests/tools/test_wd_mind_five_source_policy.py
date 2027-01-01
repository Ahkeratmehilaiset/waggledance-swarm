"""Synthetic check for the enrolled Mind worker source set.

The deployer is parsed and the message-policy function is called on a
constructed object. Nothing is built, deployed, or read from a live file.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "ops" / "windows" / "reboot" / "Deploy-WdRebootBundle.ps1"
CORE = ("codex-lead-1", "codex-tools-1", "fable-5")
FIVE = CORE + ("grok-build-1", "gemini-build-1")
SET_MESSAGE = "Mind enrolled worker package requires all five builder sources"


def _shells() -> list[str]:
    return [shell for shell in (shutil.which("powershell.exe"), shutil.which("pwsh")) if shell]


def _run(shell: str, enrolled: bool, lanes: tuple[str, ...]) -> str:
    lane_list = ",".join(f"'{lane}'" for lane in lanes)
    command = textwrap.dedent(f"""
        $ErrorActionPreference = 'Stop'
        $tokens = $errors = $null
        $ast = [Management.Automation.Language.Parser]::ParseFile($env:WD_TEST_DEPLOY, [ref]$tokens, [ref]$errors)
        if ($errors) {{ throw $errors[0] }}
        foreach ($name in 'Assert-WdMindRuntimeKeys','Assert-WdMindRuntimeMessagePolicy') {{
            $fn = $ast.Find({{param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name}}, $true)
            . ([scriptblock]::Create($fn.Extent.Text))
        }}
        $policy = [pscustomobject]@{{
            schema = 'wd.mind-content-policy.v3'
            lanes = @({lane_list})
            types = @('message')
            task_scope = 'all_tasks'
            removed_source_refs = @()
            max_message_chars = 256
            max_chunk_chars = 64
        }}
        try {{
            Assert-WdMindRuntimeMessagePolicy $policy -WithMindWorkers:${str(enrolled).lower()}
            'ok'
        }} catch {{ $_.Exception.Message }}
        """)
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("WD_") and not key.startswith("AGENT_BRIDGE_")
    }
    env["WD_TEST_DEPLOY"] = str(DEPLOY)
    run = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", command],
        env=env, capture_output=True, text=True, check=False, timeout=30,
    )
    assert run.returncode == 0, run.stderr
    return run.stdout.strip()


@pytest.mark.parametrize("shell", _shells())
def test_legacy_core_sources_stay_accepted_and_enrolled_workers_require_five(shell: str) -> None:
    assert _run(shell, False, CORE) == "ok"
    assert _run(shell, False, FIVE) == "Mind message policy lane differs"
    assert _run(shell, True, CORE) == SET_MESSAGE
    assert _run(shell, True, FIVE) == "ok"
    assert _run(shell, True, CORE + ("grok-build-1",)) == SET_MESSAGE
