"""Capacity instructions on the task-taking paths. No live lane or provider is started."""

import json
from pathlib import Path

import pytest

from test_wd_reboot_bundle import LANE_TEST_SHELLS, _run_powershell
from test_wd_startup_recovery import load


REBOOT = Path(__file__).resolve().parents[2] / "ops/windows/reboot"
READER = r"powershell -NoProfile -NonInteractive -File C:\Python\Get-WdCapacityStatus.ps1 -View Lanes"


def read(name):
    return (REBOOT / name).read_text(encoding="utf-8")


def test_fleet_and_tools_launch_prompts_scope_the_task_read():
    fleet = json.loads(read("wd-fleet.json"))
    assert {lane["agent"] for lane in fleet["lanes"]} == {
        "codex-lead-1", "claude-rco-1", "claude-rco-2", "fable-5",
    }
    assert READER + " -Agent $Agent -Json" in read("start-wd-agent.ps1")
    tools = fleet["tools_supervisor"]["agent"]
    assert READER + f" -Agent {tools} -Json" in read("start-wd-tools-consumer.ps1")


@pytest.mark.parametrize("agent", ["grok-build-1", "gemini-build-1"])
def test_worker_command_is_in_the_role_its_cli_reads(agent):
    worker = next(lane for lane in json.loads(read("wd-worker-lanes.json"))["lanes"] if lane["agent"] == agent)
    assert "WD_AGENT_PROMPT_FILE" in " ".join(worker["arguments"])
    assert READER + f" -Agent {agent} -Json" in read(worker["role_file"])


@pytest.mark.parametrize("agent,procedure", [("codex-lead-1", "LEAD"), ("codex-tools-1", "TOOLS")])
def test_native_wake_procedure_keeps_capacity_after_consumption_receipt(agent, procedure):
    text = read(f"WAKE_PROCEDURE_{procedure}.md")
    command = READER + f" -Agent {agent} -Json"
    assert command in text
    assert text.index("Write-BridgeStageObservation") < text.index(command)


@pytest.mark.parametrize("ps", LANE_TEST_SHELLS, ids=lambda shell: Path(shell).stem)
def test_degraded_native_wake_renders_each_bound_lane(ps):
    script = load(REBOOT / "start-wd-tools-consumer.ps1", "Get-WdInlineNativeWakeMessage") + """
    $messages = foreach ($agent in 'codex-lead-1', 'codex-tools-1') {
        Get-WdInlineNativeWakeMessage -Agent $agent -DeliveryId ('a' * 32)
    }
    ConvertTo-Json -InputObject $messages
    """
    messages = json.loads(_run_powershell(script, executable=ps).stdout)
    for agent, message in zip(("codex-lead-1", "codex-tools-1"), messages, strict=True):
        assert READER + f" -Agent {agent} -Json" in message
        assert "Missing, stale or failed evidence means unknown capacity" in message
