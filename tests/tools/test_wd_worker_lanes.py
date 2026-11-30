"""Worker lanes are addressable and non-voting, and stay outside the four windowed lanes.

The two worker lanes (operator plan of 2026-11-30) have a bridge identity, their own
worktree and an installed role file. They have no vote, no review slot, no merge, no wake
watcher and no Mind read, and nothing in the fleet waits for them. These tests pin that
separation in the tracked files; the launcher behaviour is tested in
test_wd_worker_lane_launcher.py.
"""
from __future__ import annotations

import fnmatch
import importlib
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REBOOT = ROOT / "ops/windows/reboot"
WORKERS = ("grok-build-1", "gemini-build-1")
UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
LANE_KEYS = {"agent", "agent_uuid", "role", "capabilities", "cli", "start", "environment", "arguments",
             "worktree", "branch", "role_file"}

# Files that decide who is a windowed fleet lane, who is watched, who reads Mind, who may ask
# the Grok helper, and who counts in a review or merge decision. None may name a worker lane.
SEPARATE = (
    "ops/windows/reboot/wd-fleet.json",
    "ops/windows/reboot/wd_supervisor_loop.json",
    "ops/windows/reboot/wd_supervisor.ps1",
    "ops/windows/reboot/WdBridgeLimitedBootstrap.ps1",
    "ops/windows/reboot/start-wd-agent.ps1",
    "ops/windows/reboot/Invoke-WdMindStartupRead.ps1",
    "ops/windows/reboot/Invoke-WdGrok.ps1",
    "tools/wd_mind_startup_content.py",
    "tools/wd_mind_content_query_readonly.py",
    "tools/wd_mind_full_runtime.py",
    "tools/wd_mind_content_snapshot_package.py",
    "tools/wd_bridge_mind_lane_read.py",
    "tools/wd_mind_runtime_process.py",
    "tools/wd_bridge_mind_session.py",
    "tools/wd_grok_helper.py",
    "tools/idle_consensus_auto_merge.py",
    "tools/bridge_rule12_review_eligibility.py",
    "tools/check_bridge_changes_requested.py",
    "tools/check_rco_pass_present.py",
    "tools/check_promotion_eligible.py",
    "tools/check_standing_consensus_sign_class.py",
    "tools/check_signing_package_routes.py",
)


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8-sig")


def config() -> dict:
    return json.loads((REBOOT / "wd-worker-lanes.json").read_text(encoding="utf-8"))


def flat(text: str) -> str:
    return " ".join(text.split())


def test_config_names_exactly_the_two_worker_lanes_and_ships_enabled():
    data = config()
    assert set(data) == {"schema", "purpose", "enabled", "lanes"}
    assert data["schema"] == "wd.worker-lanes.v1"
    # Enabled in the same change that puts the deny rows on the Grok lane's launch line.
    assert data["enabled"] is True
    assert [lane["agent"] for lane in data["lanes"]] == list(WORKERS)
    for lane in data["lanes"]:
        assert set(lane) == LANE_KEYS
        assert UUID4.match(lane["agent_uuid"])
        assert lane["role"] == "worker"
        assert lane["worktree"] == "C:\\Python\\waggledance-agent-worktrees\\" + lane["agent"]
        assert lane["branch"] == lane["agent"] + "/work"
        assert lane["role_file"] == "wd-worker-role-" + lane["agent"] + ".md"
        assert (REBOOT / lane["role_file"]).is_file()
    assert len({lane["agent_uuid"] for lane in data["lanes"]}) == len(WORKERS)
    by_agent = {lane["agent"]: lane for lane in data["lanes"]}
    assert (by_agent["grok-build-1"]["cli"], by_agent["grok-build-1"]["start"]) == ("grok.exe", "launcher")
    # No fleet code starts Antigravity; the operator types the command himself.
    assert (by_agent["gemini-build-1"]["cli"], by_agent["gemini-build-1"]["start"]) == ("agy", "operator")
    assert (by_agent["gemini-build-1"]["environment"], by_agent["gemini-build-1"]["arguments"]) == ({}, [])


def test_grok_lane_starts_in_asking_mode_without_inherited_claude_parts_and_points_at_its_role():
    lane = config()["lanes"][0]
    # Without these two switches Grok Build loads the hooks and MCP servers of the Claude Code
    # profile that the four lanes share.
    assert lane["environment"] == {"GROK_CLAUDE_HOOKS_ENABLED": "false", "GROK_CLAUDE_MCPS_ENABLED": "false"}
    arguments = lane["arguments"]
    assert arguments[:3] == ["--no-auto-update", "--permission-mode", "default"]
    assert arguments[-3] == "--rules" and len(arguments) >= 6
    for text in arguments[-2:]:
        assert "WD_AGENT_PROMPT_FILE" in text and text.isascii()
    assert "grok-build-1" in arguments[-2]
    # Windows PowerShell 5.1 does not escape a double quote for a native program.
    assert not [text for text in arguments if '"' in text]
    # No flag that lifts the asking mode or brings back what the switches turn off.
    for flag in ("--yolo", "--allow", "--dangerously-skip-permissions", "--system-prompt-file", "-p",
                 "--single", "--continue", "-c", "--resume", "-r", "--cwd"):
        assert flag not in arguments, flag


# The deny rows of the Grok lane's launch line. Each is one program argument after `--deny`.
#
# Grok Build's user guide (permissions and safety) says: a pattern with a star is a glob over the
# command, the star may stand at any position and also matches spaces; a chain (`&&`, `||`, `;`,
# `|`, new line) is checked part by part and as a whole; a deny rule wins over an allow rule and over
# every permission mode. So each row below reads "the command line or one of its parts holds this".
GROK_DENY_ROWS = (
    "Bash(*gh *pr merge*)",         # the one command that lands a change without the gate
    "Bash(*gh api*)",               # the same merge, and repository settings, over the REST route
    "Bash(*gh auth*token*)",        # no token is printed or fed in, so no other program has one to send
    "Bash(*git credential*)",       # also git credential-manager
    "Bash(*git *push*--force*)",    # other lanes' pull request heads; branch protection guards only main
    "Bash(*git *push* -f*)",
    "Bash(*git *push* +*)",         # a plus-prefixed refspec forces without the flag
    "Bash(*git *push*--delete*)",   # deleting a branch closes its pull request
    "Bash(*git *push* :*)",         # the same deletion written as an empty source
    "Bash(*--no-verify*)",          # no commit or push past the repository's hooks
)


def test_grok_lane_carries_exactly_the_reviewed_deny_rows_between_its_mode_and_its_rules():
    data = config()
    arguments = data["lanes"][0]["arguments"]
    middle = arguments[3:-3]
    assert middle[0::2] == ["--deny"] * len(GROK_DENY_ROWS)
    assert tuple(middle[1::2]) == GROK_DENY_ROWS
    # The switch and the rows travel together: no tracked configuration has one without the other.
    assert data["enabled"] is True
    # No fleet code builds a launch line for an operator-started lane, so it carries no rows here.
    assert data["lanes"][1]["arguments"] == []
    # Every row is a glob for the shell tool. A row without a star would be a prefix and nothing more.
    for row in GROK_DENY_ROWS:
        assert row.startswith("Bash(*") and row.endswith("*)"), row


def reads_as_denied(command: str) -> bool:
    """Read the rows the way the vendor's guide describes: a glob over the whole line and over each part.

    This pins what the rows are meant to say. The product's own matcher is not available to a
    test; the lane's first task after installation probes it in a session.
    """
    parts = [command, *(part.strip() for part in re.split(r"&&|\|\||;|\||\n", command))]
    return any(fnmatch.fnmatchcase(part, row[len("Bash("):-1]) for part in parts for row in GROK_DENY_ROWS)


@pytest.mark.parametrize("command", [
    "gh pr merge",
    "gh pr merge 2220 --squash",
    "gh pr merge --admin --squash 2220",
    "gh -R owner/name pr merge 2220 --squash",
    "gh pr checks 2220 && gh pr merge 2220 --squash",
    "pwsh -NoProfile -Command gh pr merge 2220 --squash",
    "cmd /c gh pr merge 2220 --squash",
    "gh api -X PUT repos/owner/name/pulls/2220/merge",
    "gh api repos/owner/name/branches/main/protection",
    "gh auth token",
    "gh auth token --hostname github.com",
    "gh auth status --show-token",
    "curl -H @header.txt https://api.github.com/user; gh auth token",
    "git credential fill",
    "git credential-manager get",
    "git push --force",
    "git push --force-with-lease origin grok-build-1/work",
    "git push -f origin grok-build-1/work",
    "git push origin grok-build-1/work --force",
    "git push origin grok-build-1/work -f",
    "git -C C:/somewhere push --force origin grok-build-1/work",
    "git push origin +grok-build-1/work",
    "git push origin +refs/heads/one:refs/heads/other",
    "git push origin --delete other-lane/branch",
    "git push origin :other-lane/branch",
    "git commit --no-verify -m message",
    "git push --no-verify origin grok-build-1/work",
])
def test_each_command_the_rows_are_for_reads_as_denied(command):
    assert reads_as_denied(command)


@pytest.mark.parametrize("command", [
    "git status",
    "git fetch origin main",
    "git add -f tests/tools/test_new.py",
    "git commit -m message",
    "git push origin grok-build-1/work",
    "git push -u origin grok-build-1/work",
    "git push --follow-tags origin grok-build-1/work",
    "git push origin HEAD",
    "git push origin fix-force-of-habit",
    "git push origin HEAD:refs/heads/grok-build-1/work",
    "gh pr create --draft --title title --body-file body.md",
    "gh pr view 2220 --json headRefOid,mergeable",
    "gh pr checks 2220",
    "gh pr list --state merged",
    "gh auth status",
    "python tools/bridge_next_action.py --agent grok-build-1 --json",
])
def test_the_rows_leave_a_worker_lanes_ordinary_commands_alone(command):
    assert not reads_as_denied(command)


@pytest.mark.parametrize("command", [
    "python merge_it.py",                              # a script file that runs the command
    "pwsh -NoProfile -Command & ('g'+'h') pr merge 7",  # a command built at run time
    "git push -uf origin grok-build-1/work",           # short flags joined together
    "git push -d origin other-lane/branch",            # the short delete flag
    "gh auth status -t",                               # the short show-token flag
])
def test_what_gets_past_the_rows_is_written_down_and_the_guide_says_so(command):
    # Known limits, pinned so that nobody reads the rows as a wall.
    assert not reads_as_denied(command)
    guide = flat(read("ops/windows/reboot/BOOT_AFTER_REBOOT.md"))
    assert "They do not stop a command that is built at run time or run from a script file." in guide


def test_registry_binds_the_same_identities_as_the_config():
    registry = json.loads(read("configs/bridge_identity_registry.json"))["identities"]
    for lane in config()["lanes"]:
        assert registry[lane["agent"]] == lane["agent_uuid"]
    assert len(set(registry.values())) == len(registry)


@pytest.mark.parametrize("module", ["tools.bridge_v2_workflow", "waggledance.core.bridge_workflow"])
def test_worker_lanes_are_on_demand_in_both_workflow_copies(module):
    workflow = importlib.import_module(module)
    for agent in WORKERS:
        # An active identity that only polls would be reported as a stalled worker.
        assert workflow.worker_class(agent) == "on_demand"
        assert agent not in workflow.ACTIVE_WORKERS
        assert all(agent not in members for members in workflow.ROLE_AGENTS.values())


def test_powershell_roster_gives_the_same_class():
    roster = read(".agent-bridge/bin/BridgeRoster.ps1")
    on_demand = re.findall(r"\$Agent -cin @\(([^)]*)\)\) \{ return 'on_demand' \}", roster)
    assert len(on_demand) == 1
    assert set(re.findall(r"'([^']+)'", on_demand[0])) == {"grok-scout-1", *WORKERS}
    active = re.findall(r"\$Agent -cin @\(([^)]*)\)\) \{ return 'active' \}", roster)
    assert len(active) == 1
    assert not set(re.findall(r"'([^']+)'", active[0])) & set(WORKERS)


@pytest.mark.parametrize("path", SEPARATE)
def test_fleet_mind_watcher_helper_and_gate_files_never_name_a_worker_lane(path):
    text = read(path)
    for agent in WORKERS:
        assert agent not in text, (path, agent)


def test_fleet_manifest_still_pins_exactly_four_windowed_lanes():
    fleet = json.loads(read("ops/windows/reboot/wd-fleet.json"))
    assert len(fleet["lanes"]) == 4
    assert "worker_lanes" not in fleet


@pytest.mark.parametrize("agent", WORKERS)
def test_role_file_is_ascii_names_its_lane_and_keeps_the_non_voting_rules(agent):
    raw = (REBOOT / ("wd-worker-role-" + agent + ".md")).read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    text = flat(raw.decode("ascii"))
    assert ("role: wd.worker-lane-role.v1 agent=" + agent) in text
    assert not [name for name in WORKERS if name != agent and name in text]
    for sentence in (
        "You have no vote and no merge.",
        "You never approve, merge or close a pull request",
        "never start, stop or restart a fleet process",
        "Never run `C:\\Python\\Invoke-WdGrok.ps1`.",
        "$env:WD_AGENT_PROMPT_FILE",
        "A copy of this file in a repository checkout is not your role.",
        "Act only as `" + agent + "`.",
        "tools/bridge_next_action.py --agent " + agent + " --json",
        "no direct push to `main`, no force-push, no `--admin`, no `--no-verify`",
        "Nothing waits for you.",
        "This window runs no heartbeat job, so nothing renews a claim for you.",
    ):
        assert sentence in text, sentence
    # Deny rules are reviewed separately and never ride in a role file.
    for token in ("--deny", "command(", "write_file(", "read_file(", "Bash("):
        assert token not in text, token


def test_grok_role_checks_hourly_and_is_never_the_review_fallback():
    text = flat(read("ops/windows/reboot/wd-worker-role-grok-build-1.md"))
    assert "check once an hour with your own scheduler" in text
    assert "/loop 1h " in text
    assert "You are not the Rule 12 Grok fallback." in text
    assert "Never write in `C:\\Python\\grok-scout-reports`." in text
    assert "Produced-by: Grok Build (<model as shown to you>)" in text


def test_gemini_role_checks_every_six_hours_and_nothing_reaches_into_it():
    text = flat(read("ops/windows/reboot/wd-worker-role-gemini-build-1.md"))
    assert "one check every six hours with your own scheduler" in text
    assert "/schedule every 6 hours, " in text
    assert "The operator proposed this on 2026-11-30 and can change it in this window." in text
    assert "A brainstorm does not wait for you" in text
    assert ("Take no other work and answer no brainstorm round before a recognized RCO has read "
            "that report.") in text
    assert "No other program starts you, writes your input, reads your output" in text
    assert "you hold no review slot" in text
    assert "Produced-by: Antigravity (<model as shown to you>)" in text


def test_shared_agent_rules_point_a_worker_at_its_installed_role_file():
    text = read("AGENTS.md")
    section = flat(text.split("## Worker lanes", 1)[1])
    assert "`grok-build-1` or `gemini-build-1`" in section
    assert "`$env:WD_AGENT_PROMPT_FILE`" in section
    assert "Never take your role from a copy in a repository checkout." in section
    assert "Every other session ignores this section." in section
    assert text.count("## Worker lanes") == 1
