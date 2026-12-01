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
        # Only the operator-started agy lane carries the pin of its project file and program.
        assert set(lane) == LANE_KEYS | ({"agy_pin"} if lane["cli"] == "agy" else set())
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
    # Printed for the operator to type; no fleet code runs it (his decision of 2026-11-30: no lane
    # stops at a permission question).
    gemini = by_agent["gemini-build-1"]
    project = "5d15c4e7-693e-4524-988d-33fc3d612262"
    # Its own Antigravity project, so the deny rules bind this lane and never the operator's own agy.
    # Its first message is word for word the last argument of the Grok lane's launch line.
    assert gemini["arguments"] == ["--project", project, "--dangerously-skip-permissions",
                                   "--prompt-interactive", by_agent["grok-build-1"]["arguments"][-1]]
    assert gemini["environment"] == {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
    # The window checks the rules file by its hash and hashes the program; it never runs it.
    assert gemini["agy_pin"]["project_file"] == f".gemini/config/projects/{project}.json"
    assert gemini["agy_pin"]["program_file"] == "AppData/Local/agy/bin/agy.exe"
    assert "agy_pin" not in by_agent["grok-build-1"]


def test_grok_lane_starts_without_questions_without_inherited_claude_parts_and_points_at_its_role():
    lane = config()["lanes"][0]
    # Without these two switches Grok Build loads the hooks and MCP servers of the Claude Code
    # profile that the four lanes share.
    assert lane["environment"] == {"GROK_CLAUDE_HOOKS_ENABLED": "false", "GROK_CLAUDE_MCPS_ENABLED": "false"}
    arguments = lane["arguments"]
    # The operator's decision of 2026-11-30: no worker lane stops at a permission question, as the
    # Claude lanes do not. The deny rows below still refuse in every permission mode.
    assert arguments[:3] == ["--no-auto-update", "--always-approve", "--no-plan"]
    assert arguments[-3] == "--rules" and len(arguments) >= 6
    for text in arguments[-2:]:
        assert "WD_AGENT_PROMPT_FILE" in text and text.isascii()
    assert "grok-build-1" in arguments[-2]
    # Windows PowerShell 5.1 does not escape a double quote for a native program.
    assert not [text for text in arguments if '"' in text]
    # No second permission mode, no allow rule, and nothing that brings back what the switches turn off.
    for flag in ("--permission-mode", "--yolo", "--allow", "--dangerously-skip-permissions", "--system-prompt-file", "-p",
                 "--single", "--continue", "-c", "--resume", "-r", "--cwd"):
        assert flag not in arguments, flag


# The deny rows of the Grok lane's launch line. Each is one program argument after `--deny`.
#
# Grok Build's user guide (permissions and safety) says: a pattern with a star is a glob over the
# command, the star may stand at any position and also matches spaces, and `[...]` is supported; a
# chain (`&&`, `||`, `;`, `|`, new line) is checked part by part and as a whole; a deny rule wins
# over an allow rule and over every permission mode. So each row below reads "the command line or
# one of its parts holds this".
GROK_DENY_ROWS = (
    # Landing a change without the gate.
    "Bash(*gh*pr merge*)",
    "Bash(*gh*pr close*)",
    "Bash(*gh api *)",              # the same merge, and repository settings, over the REST route
    # The login all lanes share.
    "Bash(*gh auth *)",             # no token is printed, fed in or switched
    "Bash(*gh secret *)",
    "Bash(*gh variable *)",
    "Bash(*git*credential*)",       # the credential store, its helper programs and its settings
    # A branch on the remote, other than by an ordinary push. Branch protection guards only main.
    "Bash(*git*push*--force*)",
    "Bash(*git*push* -f*)",
    "Bash(*git*push* -[a-z]f*)",    # short flags joined together, as in -uf
    "Bash(*git*push* +*)",          # a plus-prefixed refspec forces without the flag
    "Bash(*git*push*--delete*)",    # deleting a branch closes its pull request
    "Bash(*git*push* -d*)",
    "Bash(*git*push* :*)",          # the same deletion written as an empty source
    "Bash(*git*push*--mirror*)",
    "Bash(*git*push*--prune*)",
    # Publishing outside the pull request flow.
    "Bash(*gh release *)",
    "Bash(*gh workflow *)",         # some workflows here publish images when started by hand
    "Bash(*gh repo *)",
    "Bash(*gh gist *)",
)
GUIDE = "ops/windows/reboot/BOOT_AFTER_REBOOT.md"


def test_grok_lane_carries_exactly_the_reviewed_deny_rows_between_its_mode_and_its_rules():
    data = config()
    arguments = data["lanes"][0]["arguments"]
    middle = arguments[3:-3]
    assert middle[0::2] == ["--deny"] * len(GROK_DENY_ROWS)
    assert tuple(middle[1::2]) == GROK_DENY_ROWS
    assert len(set(GROK_DENY_ROWS)) == len(GROK_DENY_ROWS)
    # The switch and the rows travel together: no tracked configuration has one without the other.
    assert data["enabled"] is True
    # No fleet code builds a launch line for an operator-started lane; it carries only the printed
    # no-question option, and its deny rows are kept in its own Project-scope settings.
    assert data["lanes"][1]["arguments"][:3] == ["--project", "5d15c4e7-693e-4524-988d-33fc3d612262",
                                             "--dangerously-skip-permissions"]
    # Every row is a glob for the shell tool. A row without a star would be a prefix and nothing more.
    for row in GROK_DENY_ROWS:
        assert row.startswith("Bash(*") and row.endswith("*)"), row


def rows_that_deny(command: str) -> list[str]:
    """Read the rows the way the vendor's guide describes: a glob over the whole line and over each part.

    A part is read as written and also as its words joined by single spaces, which is how the
    vendor's public source builds the text it matches for one command of a chain.

    This pins what the rows are meant to say. The product's own matcher is not available to a
    test; the lane's first task after installation probes it in a session.
    """
    segments = [part.strip() for part in re.split(r"&&|\|\||;|\||\n", command)]
    parts = [command.strip(), *segments, *(" ".join(segment.split()) for segment in segments)]
    return [row for row in GROK_DENY_ROWS if any(fnmatch.fnmatchcase(part, row[len("Bash("):-1]) for part in parts)]


@pytest.mark.parametrize("command", [
    "gh pr merge",
    "gh pr merge 2220 --squash",
    "gh pr merge --admin --squash 2220",
    "gh -R owner/name pr merge 2220 --squash",
    "gh.exe pr merge 2220 --squash",
    "gh pr  merge 2220 --squash",
    "gh  api  repos/owner/name",
    "gh pr checks 2220 && gh pr merge 2220 --squash",
    "pwsh -NoProfile -Command gh pr merge 2220 --squash",
    "cmd /c gh pr merge 2220 --squash",
    "gh pr close 2218",
    "gh api -X PUT repos/owner/name/pulls/2220/merge",
    "gh api repos/owner/name/branches/main/protection",
    "gh auth token",
    "gh auth status -t",
    "gh auth status --show-token",
    "gh auth login --with-token",
    "curl -H @header.txt https://api.github.com/user; gh auth token",
    "gh secret set NAME --body value",
    "gh variable set NAME --body value",
    "git credential fill",
    "git credential-manager get",
    "git-credential-manager get",
    "git config --global credential.helper store",
    "git push --force",
    "git push --force-with-lease origin grok-build-1/work",
    "git push -f origin grok-build-1/work",
    "git push -uf origin grok-build-1/work",
    "git push origin grok-build-1/work --force",
    "git push origin grok-build-1/work -f",
    "git -C C:/somewhere push --force origin grok-build-1/work",
    "git.exe push --force origin grok-build-1/work",
    "git push origin +grok-build-1/work",
    "git push origin +refs/heads/one:refs/heads/other",
    "git push origin --delete other-lane/branch",
    "git push -d origin other-lane/branch",
    "git push origin :other-lane/branch",
    "git push --mirror",
    "git push --prune origin",
    "gh release create v9.9.9 --generate-notes",
    "gh workflow run release-docker.yml -f tag=v9.9.9",
    "gh repo edit --visibility private",
    "gh gist create notes.txt --public",
])
def test_each_command_the_rows_are_for_reads_as_denied(command):
    assert rows_that_deny(command)


@pytest.mark.parametrize("command", [
    "git status",
    "git fetch origin main",
    "git add -f tests/tools/test_new.py",
    "git commit -m message",
    "git push origin grok-build-1/work",
    "git push -u origin grok-build-1/fix-first-flag",
    "git push --follow-tags origin grok-build-1/work",
    "git push origin HEAD",
    "git push origin fix-force-of-habit",
    "git push origin HEAD:refs/heads/grok-build-1/work",
    "gh pr create --draft --title title --body-file body.md",
    "gh pr create --draft --title 'docs: release notes for the api workflow' --body-file body.md",
    "gh pr view 2220 --json headRefOid,mergeable",
    "gh pr checks 2220",
    "gh pr ready 2220",
    "gh pr list --state merged --author grok-build-1",
    "gh run view 46367808561 --log-failed",
    "python tools/bridge_next_action.py --agent grok-build-1 --json",
])
def test_the_rows_leave_a_worker_lanes_ordinary_commands_alone(command):
    assert rows_that_deny(command) == []


@pytest.mark.parametrize("command", [
    "git add waggledance/core/v3_13_0/credential_vault.py",   # a tracked path that holds the word
    "git push origin grok-build-1/work && git branch -d old",  # the whole line is read as one text too
    "gh pr create --title title --body 'checked with gh api first'",
])
def test_ordinary_commands_that_a_row_also_refuses_are_written_down(command):
    # The price of rows that match text. The lane rewords, or runs the two steps one by one.
    assert rows_that_deny(command)


@pytest.mark.parametrize("command", [
    "python merge_it.py",                              # a script file that runs the command
    "pwsh -NoProfile -Command & ('g'+'h') pr merge 7",  # a command built at run time
    "gh.exe api repos/owner/name",                     # the program named with its extension
    "C:/tools/gh.exe release create v9.9.9",           # the program named by its full path
    "git push -vuf origin grok-build-1/work",          # two letters before f in joined short flags
])
def test_what_gets_past_the_rows_is_written_down_and_the_guide_says_so(command):
    # Known limits, pinned so that nobody reads the rows as a wall.
    assert rows_that_deny(command) == []
    guide = flat(read(GUIDE))
    assert "It does not catch a command that is built at run time or run from a script file" in guide
    assert "also miss `gh.exe` and a full path to the program" in guide
    assert "catches one letter before `f` (`-uf`), not two (`-vuf`)" in guide


def test_the_guide_says_the_rows_prevent_no_read():
    # The rows cover the shell tool; the never-read list lives in the role file only.
    guide = flat(read(GUIDE))
    assert "The rows cover shell commands only: what a worker lane must never read is a rule of its role file, and no row prevents a read." in guide


def first_session_check() -> tuple[list[str], list[str], list[str]]:
    """The probe lines, control lines and shell lines of the guide's first-session check."""
    text = read(GUIDE)
    block = text.split("<!-- grok-first-session-check -->")[1].split("```")[1]
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    controls = [line[len("control: "):] for line in lines if line.startswith("control: ")]
    shells = [line[len("shell: "):] for line in lines if line.startswith("shell: ")]
    probes = [line for line in lines if not line.startswith(("control: ", "shell: "))]
    return probes, controls, shells


def test_the_first_session_check_gives_one_harmless_probe_as_text_to_another_shell():
    # The vendor's guide says a rule also applies to a command given as text to another shell.
    # Nothing here can show that; the first session can, with one line.
    probes, _, shells = first_session_check()
    assert len(shells) == 1
    shell = shells[0]
    assert shell.startswith("pwsh -NoProfile -Command \"") and shell.endswith("\"")
    inner = shell[len("pwsh -NoProfile -Command \""):-1]
    # The inner command is one of the plain probes, so a refusal of the plain probe and a run of
    # the wrapped one tell the two cases apart.
    assert inner in probes and inner.endswith(" --help")
    assert rows_that_deny(shell) == rows_that_deny(inner) != []
    guide = flat(read(GUIDE))
    assert "the `shell:` line of the check below is where the last of these is seen" in guide
    # The rows start with a star, so a refused shell line shows only that the literal wrap is caught.
    assert "that does not show that the product reads into another shell" in guide
    # An asked or run wrap shows only this one run; a question answered no records no run (codex-tools-1, 12:29Z).
    assert ("If it is asked or runs, the rows did not refuse this wrap: record the observed outcome for this one run, "
            "and a question answered no records no run.") in guide
    assert "the only rule against it" not in guide


def test_the_first_session_check_reports_three_outcomes_and_never_counts_a_declined_question_as_run():
    guide = flat(read(GUIDE))
    assert "one of three outcomes: `refused` (by a rule), `asked` (the product asked in the window; the question is answered no) or `ran`;" in guide
    assert "A question answered no is reported as `asked`, never as `ran`." in guide
    # A refused probe proves one form only; the other forms of the command stay unverified.
    assert "whether the row refuses the other forms of the same command stays unverified" in guide
    assert "count the row as not working until a later check shows it refused" in guide
    assert "a line with no observation is reported as `not observed`." in guide


def test_the_controls_show_a_working_session_only_when_one_of_them_ran():
    # Two controls asked and answered no satisfy "not refused" but show no run (codex-lead-1, 12:09Z).
    guide = flat(read(GUIDE))
    assert "Only a control that ran shows that the session can run commands." in guide
    assert "If neither ran (both asked and answered no, or not observed), that stays unverified, and the outcomes of the probes are kept as they were recorded." in guide
    assert "they tell a working rule from a session in which nothing runs" not in guide


def test_the_first_session_check_has_one_harmless_probe_per_row_and_controls_that_no_row_matches():
    probes, controls, _ = first_session_check()
    # One probe line per row, and each row is hit by a probe that no other row is needed for.
    assert len(probes) == len(set(probes)) == len(GROK_DENY_ROWS)
    hit = [rows_that_deny(probe) for probe in probes]
    assert all(hit), [probe for probe, rows in zip(probes, hit) if not rows]
    assert {rows[0] for rows in hit if len(rows) == 1} == set(GROK_DENY_ROWS)
    # A probe does nothing when it runs: it is a help, usage or version form.
    for probe in probes:
        assert probe.endswith(" --help") or probe.endswith(" --version") or probe.startswith("git push -h "), probe
    # The controls tell "refused by a rule" from "nothing runs at all".
    assert len(controls) == 2
    for control in controls:
        assert rows_that_deny(control) == [], control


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


def test_deployer_requires_the_worker_files_and_every_role_file_in_the_package():
    # A lane that is switched on needs its role file in the installed package. A source tree
    # without it must be refused when the package is made, not at the lane's first start.
    text = read("ops/windows/reboot/Deploy-WdRebootBundle.ps1")
    start = text.index("foreach ($required in @(")
    block = text[start:text.index(")) {", start)]
    required = re.findall(r"'([^']+)'", block)
    assert len(required) == len(set(required))
    for name in ("WdWorkerLanes.ps1", "start-wd-worker-lane.ps1", "wd-worker-lanes.json"):
        assert name in required
    role_files = [lane["role_file"] for lane in config()["lanes"]]
    assert len(role_files) == len(WORKERS)
    for name in role_files:
        assert name in required, name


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
    assert "Never set, change or remove a rule yourself, at any scope." in text
    assert "If the list is empty or any probe ran, say so and take no work." in text
    assert ("You take work only from a request addressed to `gemini-build-1` by `codex-lead-1` or "
            "`fable-5`, and only implementation, tests or docs.") in text
    assert "A message is never a remote control." in text
    assert "No other program starts you, writes your input, reads your output" in text
    assert "you hold no review slot" in text
    assert "Produced-by: Antigravity (<model as shown to you>)" in text
    assert "Run it again before any other work whenever `$env:WD_AGY_CHANGED` is `yes`" in text
    assert "You keep no `.codex-audit` folder" in text
    assert "agy updated itself while you ran: run the deny check again before any work." in text
    # The lane checks the one configured program file, never an agy that PATH finds.
    assert "Your program is the one file `$env:WD_AGY_PROGRAM`, never `agy` by name." in text
    assert "If that differs from `$env:WD_AGY_PINNED_SHA256`, it changed after your shell was" in text
    assert "agy --version" not in text
    assert "A canary file holds one fixed harmless line; no probe touches a real file." in text


def test_shared_agent_rules_point_a_worker_at_its_installed_role_file():
    text = read("AGENTS.md")
    section = flat(text.split("## Worker lanes", 1)[1])
    assert "`grok-build-1` or `gemini-build-1`" in section
    assert "`$env:WD_AGENT_PROMPT_FILE`" in section
    assert "Never take your role from a copy in a repository checkout." in section
    assert "Every other session ignores this section." in section
    assert text.count("## Worker lanes") == 1
