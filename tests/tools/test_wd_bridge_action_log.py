"""The action log counts only verified outcomes, once each, and says what a lane waits on."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops/windows/reboot/Show-WdBridgeConversation.ps1"
SHELLS = sorted({p for p in (shutil.which("powershell.exe"), shutil.which("pwsh")) if p})
pytestmark = pytest.mark.skipif(not SHELLS, reason="PowerShell required")
IDENTITIES = json.loads((ROOT / "configs/bridge_identity_registry.json").read_text(encoding="utf-8"))["identities"]
HEAD_A = "2a30233282a95688a330b5dc192edfb67a58d4ae"
HEAD_B = "38ef1f63aaaabbbbccccddddeeeeffff00001111"
HEAD_C = "c" * 40
NOW = "2026-12-02T13:00:00Z"


@pytest.fixture(params=SHELLS or [None])
def shell(request):
    return request.param


def row(agent, minute, kind="message", status="info", task="", uuid=None, **fields):
    """One bridge row at 12:MM:00Z (minute may be negative for the day before)."""
    ts = f"2026-12-02T12:{minute:02d}:00Z" if 0 <= minute < 60 else fields.pop("ts")
    return dict(ts_utc=ts, agent=agent, type=kind, status=status, task_id=task, message="ordinary",
                agent_uuid=IDENTITIES.get(agent, "") if uuid is None else uuid, **fields)


def log_lines(shell, rows, now=NOW):
    audit = ROOT / ".codex-audit"
    audit.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bridge-action-log-", dir=audit) as directory:
        source = Path(directory) / "rows.json"
        source.write_text(json.dumps(rows), encoding="utf-8")
        command = (
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
            f". '{SCRIPT}' -RuntimeRoot '{directory}' -PlainText\n"
            "$log = New-WdConversationActionLog (Get-WdConversationIdentityRegistry)\n"
            # Windows PowerShell 5.1 returns a JSON array as one object; assigning it first unrolls it.
            f"$rows = [IO.File]::ReadAllText('{source}') | ConvertFrom-Json\n"
            "foreach ($r in $rows) { Update-WdConversationActionLog $log $r }\n"
            f"$now = [DateTimeOffset]::Parse('{now}').UtcDateTime\n"
            "@(Get-WdConversationActionLines $log $now | ForEach-Object { @{text=$_.Text; color=$_.Color} }) | ConvertTo-Json -Compress\n"
        )
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    lines = json.loads(result.stdout)
    return {line["text"].split(" ", 1)[0]: line for line in lines[1:]}, lines[0]["text"]


def test_header_says_what_is_counted_and_every_lane_has_a_row(shell):
    lanes, header = log_lines(shell, [])
    assert "outcomes from verified bridge rows" in header and "not counted" in header
    assert list(lanes) == ["LEAD", "TOOLS", "RCO1", "RCO2", "RCO3", "FABLE", "GEMINI", "GROKB"]
    assert lanes["RCO3"]["text"].endswith("| catches fixed 0, misses 0")
    assert lanes["LEAD"]["text"] == "LEAD   ............ | no outcome 1h, 0 24h | no row seen"
    assert lanes["RCO1"]["text"].endswith("| catches fixed 0, misses 0")
    assert lanes["LEAD"]["color"] == "DarkGray"


def test_outcomes_count_once_by_key_and_bookkeeping_never_counts(shell):
    verdict = dict(payload=dict(pr=2228, head=HEAD_A))
    rows = [
        row("claude-rco-1", 10, "decision", "rco_pass", "fable-5/pr", **verdict),
        row("claude-rco-1", 11, "decision", "rco_pass", "fable-5/pr", **verdict),  # a retry
        row("claude-rco-1", 12, "heartbeat", "active"),
        row("claude-rco-1", 13, "message", "info", "fable-5/pr"),
        row("claude-rco-1", 14, "message", "ack", "fable-5/pr"),
        row("claude-rco-1", 15, "message", "answered", "fable-5/pr", in_reply_to_request_id="req-1"),
        row("claude-rco-1", 16, "message", "answered", "fable-5/pr", in_reply_to_request_id="req-1"),
        row("claude-rco-1", 17, "test", "passed", "fable-5/pr", **verdict),
        row("claude-rco-1", 18, "done", "done", "claude-rco-1/review"),
        row("claude-rco-1", 19, "decision", "rco_pass", "fable-5/pr", uuid="00000000-0000-0000-0000-000000000000",
            payload=dict(pr=2229, head=HEAD_B)),
    ]
    lanes, _ = log_lines(shell, rows)
    text = lanes["RCO1"]["text"]
    # The bound replies carry no verdict at a head, so they are not counted.
    assert text.startswith("RCO1   ") and "| 1 verdict 1 test 1 done 1h, 3 24h |" in text
    assert "no bridge action since 12:18Z" in text


def test_trail_buckets_are_five_minutes_with_dot_colon_and_star(shell):
    rows = [row("codex-tools-1", m, "done", "done", f"codex-tools-1/t{m}") for m in (2, 3, 31, 58)]
    rows.append(row("codex-tools-1", -1, "done", "done", "codex-tools-1/old", ts="2026-12-02T10:00:00Z"))
    lanes, _ = log_lines(shell, rows)
    # 13:00 now: 12:58 is the newest bucket, 12:31 is 29 min old, 12:02 and 12:03 share the oldest.
    assert lanes["TOOLS"]["text"].startswith("TOOLS  *.....:....: | 4 done 1h, 5 24h |")


def test_state_names_a_claim_then_open_replies_then_the_last_row(shell):
    expected = {"codex-tools-1": {}, "claude-rco-1": {}, "claude-rco-2": {}}
    rows = [
        row("codex-lead-1", 20, "claim", "active", "codex-lead-1/monitor-ring"),
        row("fable-5", 21, "message", "requested", "fable-5/monitor", request_id="req-9",
            expected_responders=expected),
        row("claude-rco-1", 22, "message", "answered", "fable-5/monitor", in_reply_to_request_id="req-9"),
        row("claude-rco-2", 23, "message", "info", "claude-rco-2/x"),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| on a claim: codex-lead-1/monitor-ring" in lanes["LEAD"]["text"]
    assert "| waiting on 2 of 3 replies since 12:21Z" in lanes["FABLE"]["text"]
    assert "| no bridge action since 12:23Z" in lanes["RCO2"]["text"]
    closed = rows + [
        row("codex-lead-1", 30, "release", "released", "codex-lead-1/monitor-ring"),
        row("fable-5", 31, "message", "superseded", "fable-5/monitor", in_reply_to_request_id="req-9"),
    ]
    lanes, _ = log_lines(shell, closed)
    assert "no bridge action since 12:30Z" in lanes["LEAD"]["text"]
    assert "no bridge action since 12:31Z" in lanes["FABLE"]["text"]



def test_a_long_claimed_task_is_cut_only_when_drawn_and_its_release_clears_it(shell):
    # Codex review thread on PR 2231, reproduced by Lead: the claim keeps the raw task id for the
    # release match and is cut to 60 characters only when drawn.
    task = "codex-lead-1/" + "monitor-ring-follow-up-" * 3
    assert len(task) > 60
    rows = [row("codex-lead-1", 20, "claim", "active", task)]
    lanes, _ = log_lines(shell, rows)
    assert f"| on a claim: {task[:60]} [truncated]" in lanes["LEAD"]["text"]
    for kind, status in (("release", "released"), ("done", "done")):
        lanes, _ = log_lines(shell, rows + [row("codex-lead-1", 30, kind, status, task)])
        assert "on a claim" not in lanes["LEAD"]["text"]
        assert "| no bridge action since 12:30Z" in lanes["LEAD"]["text"]


def test_only_a_real_answer_from_an_expected_responder_ends_its_wait(shell):
    # Codex review thread on PR 2231, reproduced by Lead: receipts, progress notes, new asks and
    # rows from lanes the request did not name never end a wait.
    expected = {"codex-lead-1": {}, "claude-rco-1": {}}
    task = "fable-5/monitor"
    rows = [
        row("fable-5", 20, "message", "requested", task, to="codex-lead-1,claude-rco-1",
            request_id="req-7", expected_responders=expected),
        row("codex-lead-1", 21, "ack", "received", task, in_reply_to_request_id="req-7"),
        row("codex-lead-1", 22, "message", "ack", task, in_reply_to_request_id="req-7"),
        row("codex-lead-1", 23, "message", "in_progress", task, in_reply_to_request_id="req-7"),
        row("codex-lead-1", 24, "message", "accepted", task, in_reply_to_request_id="req-7"),
        row("codex-lead-1", 25, "message", "info", task, to="fable-5", request_id="req-8",
            in_reply_to_request_id="req-7"),
        row("codex-lead-1", 26, "status", "working", task, in_reply_to_request_id="req-7"),
        row("codex-lead-1", 27, "done", "not done", task, in_reply_to_request_id="req-7"),
        row("codex-tools-1", 28, "message", "answered", task, in_reply_to_request_id="req-7"),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| waiting on 2 of 2 replies since 12:20Z" in lanes["FABLE"]["text"]
    answered = rows + [row("codex-lead-1", 30, "message", "answered", task, in_reply_to_request_id="req-7")]
    lanes, _ = log_lines(shell, answered)
    assert "| waiting on 1 of 2 replies since 12:20Z" in lanes["FABLE"]["text"]
    # A bound decision is an answer too.
    decided = answered + [row("claude-rco-1", 31, "decision", "rco_pass", task, in_reply_to_request_id="req-7")]
    lanes, _ = log_lines(shell, decided)
    assert "| no bridge action since 12:20Z" in lanes["FABLE"]["text"]


def test_the_answer_rule_matches_the_bridge_classifier_except_ack_receipts(shell):
    # The viewer is self-contained, so it mirrors Test-BridgeAnswerEvent; this holds the two
    # together on bound rows. The one deliberate difference: a status ack or acked is a receipt.
    kinds = ["message", "decision", "done", "finding", "test", "status", "wake_request", "heartbeat", "ack"]
    statuses = ["answered", "Answered", "answered_plus_reminder", "info", "done", "not done", "completed",
                "accepted", "queued", "in_progress", "requested", "received", "acknowledged", "superseded",
                "withdrawn_by_requester", "closed_stale", "rco_pass", "changes_requested", "ack", "acked"]
    rows = []
    for kind in kinds:
        for status in statuses:
            for own in ("", "req-own"):
                bound = dict(type=kind, status=status, task_id="fable-5/x", to="fable-5",
                             in_reply_to_request_id="req-1")
                if own:
                    bound["request_id"] = own
                rows.append(bound)
    rows.append(dict(type="message", status="answered", task_id="", to="fable-5", in_reply_to_request_id="req-1"))
    rows.append(dict(type="message", status="info", task_id="fable-5/x", to="", request_id="req-own",
                     in_reply_to_request_id="req-1"))
    classifier = ROOT / ".agent-bridge/bin/BridgeEventClassifier.ps1"
    audit = ROOT / ".codex-audit"
    audit.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bridge-answer-rule-", dir=audit) as directory:
        source = Path(directory) / "rows.json"
        source.write_text(json.dumps(rows), encoding="utf-8")
        command = (
            f". '{SCRIPT}' -RuntimeRoot '{directory}' -PlainText\n"
            f". '{classifier}'\n"
            f"$rows = [IO.File]::ReadAllText('{source}') | ConvertFrom-Json\n"
            "@(foreach ($r in $rows) { '{0}{1}' -f [int][bool](Test-WdConversationAnswerRow $r), "
            "[int][bool](Test-BridgeAnswerEvent -Event $r) }) -join ','\n"
        )
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    pairs = result.stdout.strip().split(",")
    assert len(pairs) == len(rows)
    for bound, pair in zip(rows, pairs):
        viewer, bridge = pair[0] == "1", pair[1] == "1"
        if bound["status"] in ("ack", "acked"):
            assert not viewer, bound
        else:
            assert viewer == bridge, bound
    # The matrix holds both answers and non-answers.
    assert {"11", "00"} <= set(pairs)


def test_a_new_outcome_pulses_white_and_keeps_a_static_new_marker_for_a_minute(shell):
    rows = [row("claude-rco-2", 59, "done", "done", "claude-rco-2/review")]
    lanes, _ = log_lines(shell, rows, now="2026-12-02T12:59:01Z")
    assert lanes["RCO2"]["color"] == "White" and " +new |" in lanes["RCO2"]["text"]
    lanes, _ = log_lines(shell, rows, now="2026-12-02T12:59:03Z")
    assert lanes["RCO2"]["color"] == "Magenta" and " +new |" in lanes["RCO2"]["text"]
    lanes, _ = log_lines(shell, rows, now="2026-12-02T13:00:30Z")
    assert lanes["RCO2"]["color"] == "Magenta" and "+new" not in lanes["RCO2"]["text"]


def test_quality_counts_catches_misses_rounds_and_merges_in_words(shell):
    rows = [
        # RCO1 passes head A; RCO2 then objects to that very head: a miss for RCO1.
        row("claude-rco-1", 10, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        row("claude-rco-2", 11, "decision", "changes_requested", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        # The author pushes head B; RCO2 passes it: a catch fixed for RCO2. A rebase is not a miss.
        row("claude-rco-2", 20, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_B)),
        row("claude-rco-1", 21, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_B)),
        row("claude-rco-1", 40, "message", "info", "fable-5/strip", payload=dict(pr=2229, merge_commit=HEAD_B)),
    ]
    lanes, _ = log_lines(shell, rows)
    assert lanes["RCO1"]["text"].endswith("| catches fixed 0, misses 1")
    assert lanes["RCO2"]["text"].endswith("| catches fixed 1, misses 0")
    assert lanes["FABLE"]["text"].endswith("| review rounds 2, merged 1")
    assert "lazy" not in json.dumps(lanes).lower()


def test_a_withdrawn_objection_charges_no_miss_and_a_renewal_is_not_new_work(shell):
    rows = [
        row("claude-rco-1", 10, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        row("claude-rco-2", 11, "decision", "changes_requested", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        # RCO2 withdraws by passing the same head: no catch, and RCO1 gets no miss.
        row("claude-rco-2", 12, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        row("claude-rco-1", 20, "decision", "rco_pass", "fable-5/strip",
            payload=dict(pr=2229, head=HEAD_B, renewal_of=HEAD_A)),
    ]
    lanes, _ = log_lines(shell, rows)
    assert lanes["RCO1"]["text"].endswith("| catches fixed 0, misses 0")
    assert lanes["RCO2"]["text"].endswith("| catches fixed 0, misses 0")
    assert "| 1 verdict 1h, 1 24h |" in lanes["RCO1"]["text"]
    assert lanes["FABLE"]["text"].endswith("| review rounds 1, merged 0")



def test_a_withdrawn_objection_is_no_catch_later_but_a_new_objection_is(shell):
    # Lead early read of PR 2231 at 3401ad3f: after a same-head withdrawal, a later ordinary
    # pass on a new head must not count a catch for the withdrawer or a miss for the others.
    objection = row("claude-rco-1", 11, "decision", "changes_requested", "fable-5/strip",
                    payload=dict(pr=2229, head=HEAD_A))
    rows = [
        row("claude-rco-2", 10, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        objection,
        row("claude-rco-1", 12, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        dict(objection),  # a replayed objection row stays withdrawn
        row("claude-rco-1", 20, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_B)),
    ]
    lanes, _ = log_lines(shell, rows)
    assert lanes["RCO1"]["text"].endswith("| catches fixed 0, misses 0")
    assert lanes["RCO2"]["text"].endswith("| catches fixed 0, misses 0")
    assert "| 3 verdict 1h, 3 24h |" in lanes["RCO1"]["text"]
    assert lanes["FABLE"]["text"].endswith("| review rounds 2, merged 0")
    # An explicit new objection at A after the withdrawal is a new instance: the pass on B
    # answers it, so RCO1 gets the catch and RCO2, who passed A, the miss.
    reopened = rows[:3] + [
        row("claude-rco-1", 15, "decision", "changes_requested", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        rows[4],
    ]
    lanes, _ = log_lines(shell, reopened)
    assert lanes["RCO1"]["text"].endswith("| catches fixed 1, misses 0")
    assert lanes["RCO2"]["text"].endswith("| catches fixed 0, misses 1")
    # A replay of the old objection or of the old withdrawing pass after the reopen moves
    # nothing: the reopened objection stays pending and the pass on B still answers it (Lead).
    for replay in (rows[1], rows[2]):
        lanes, _ = log_lines(shell, reopened[:4] + [dict(replay), reopened[4]])
        assert lanes["RCO1"]["text"].endswith("| catches fixed 1, misses 0"), replay["status"]
        assert lanes["RCO2"]["text"].endswith("| catches fixed 0, misses 1"), replay["status"]



def test_the_backup_reviewer_has_a_fixed_row_and_its_objection_counts_like_the_others(shell):
    # Lead on PR 2231: the roster mirrors the recognized reviewers (CI identity parity), and the
    # backup RCO3 objection, answered by a newer head, is a catch for it and a miss for RCO1.
    rows = [
        row("claude-rco-1", 10, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        row("claude-rco-3", 11, "finding", "open", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        row("claude-rco-3", 20, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_B)),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| 2 verdict 1h, 2 24h |" in lanes["RCO3"]["text"]
    assert lanes["RCO3"]["text"].endswith("| catches fixed 1, misses 0")
    assert lanes["RCO1"]["text"].endswith("| catches fixed 0, misses 1")



def test_a_late_pass_on_an_earlier_head_leaves_a_newer_objection_open(shell):
    # Tools precheck of PR 2231 at 7dc5e880: the author announces A then B; RCO2 passes B and
    # RCO1 objects to B; a late ordinary RCO1 pass for A must count no catch and no miss.
    rows = [
        row("fable-5", 1, "message", "info", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
        row("fable-5", 2, "message", "info", "fable-5/strip", payload=dict(pr=2229, head=HEAD_B)),
        row("claude-rco-2", 3, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_B)),
        row("claude-rco-1", 4, "decision", "changes_requested", "fable-5/strip", payload=dict(pr=2229, head=HEAD_B)),
        row("claude-rco-1", 5, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_A)),
    ]
    lanes, _ = log_lines(shell, rows)
    assert lanes["RCO1"]["text"].endswith("| catches fixed 0, misses 0")
    assert lanes["RCO2"]["text"].endswith("| catches fixed 0, misses 0")
    # The objection stayed open: the author's head C and RCO1's pass on it answer it.
    rows += [
        row("fable-5", 6, "message", "info", "fable-5/strip", payload=dict(pr=2229, head=HEAD_C)),
        row("claude-rco-1", 7, "decision", "rco_pass", "fable-5/strip", payload=dict(pr=2229, head=HEAD_C)),
    ]
    lanes, _ = log_lines(shell, rows)
    assert lanes["RCO1"]["text"].endswith("| catches fixed 1, misses 0")
    assert lanes["RCO2"]["text"].endswith("| catches fixed 0, misses 1")


def test_an_author_head_and_a_reply_with_a_verdict_at_a_head_count(shell):
    rows = [
        row("fable-5", 10, "message", "requested", "fable-5/strip", request_id="r-1",
            payload=dict(pr=2229, head=HEAD_A)),
        row("fable-5", 11, "message", "requested", "fable-5/strip", request_id="r-2",
            payload=dict(pr=2229, head=HEAD_A)),
        row("codex-lead-1", 12, "message", "answered", "fable-5/strip", in_reply_to_request_id="r-1",
            payload=dict(pr=2229, head=HEAD_A)),
        row("codex-lead-1", 13, "message", "answered", "fable-5/strip", in_reply_to_request_id="r-2"),
        row("codex-tools-1", 14, "message", "requested", "fable-5/strip", request_id="r-3",
            payload=dict(pr=2229, head=HEAD_B)),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| 1 head 1h, 1 24h |" in lanes["FABLE"]["text"]
    assert "| 1 verdict 1h, 1 24h |" in lanes["LEAD"]["text"]
    assert "| no outcome 1h, 0 24h |" in lanes["TOOLS"]["text"]


def test_dashboard_places_the_log_below_for_you_above_the_stream_and_l_toggles_it(shell):
    audit = ROOT / ".codex-audit"
    audit.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bridge-action-frame-", dir=audit) as directory:
        command = (
            f". '{SCRIPT}' -RuntimeRoot '{directory}' -PlainText\n"
            r"""
$global:writes = [Collections.Generic.List[object]]::new()
function Get-WdConversationGeometry { [pscustomobject]@{Width=79; Height=$global:height; Left=0; Top=0} }
function Write-WdConversationScreenLine { param($X, $Y, $Text, $Color, $Width) $global:writes.Add(@{y=$Y; text=$Text}) }
$view = New-WdConversationView
$view.Interactive = $true
$view.Controls = $true
Add-WdConversationLine $view 'ordinary visible discussion' 'Green'
$global:height = 20
Show-WdConversationFrame $view
$short = @($global:writes.ToArray() | Sort-Object { $_.y } | ForEach-Object { $_.text })
$global:writes.Clear()
$view.Geometry = ''
$global:height = 24
Show-WdConversationFrame $view
$shown = @($global:writes.ToArray() | Sort-Object { $_.y } | ForEach-Object { $_.text })
Update-WdConversationControl $view 'L'
$global:writes.Clear()
$view.Geometry = ''
Show-WdConversationFrame $view
$hidden = @($global:writes.ToArray() | Sort-Object { $_.y } | ForEach-Object { $_.text })
@{short=$short; shown=$shown; hidden=$hidden} | ConvertTo-Json -Compress
""")
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    shown = report["shown"]
    assert "L log" in shown[2]
    assert shown[4].startswith("FOR YOU 0") and shown[5].startswith("ACTIONS last hour")
    assert shown[6].startswith("LEAD   ") and shown.index("ordinary visible discussion") > 6
    assert not any(text.startswith("ACTIONS") for text in report["hidden"])
    assert report["hidden"][5] == "ordinary visible discussion"
    # 20 rows: header 4 + strip 1 leave 15, so the 9-line log would leave the stream only 6:
    # the log yields whole and one line says so; the stream keeps the rest.
    short = report["short"]
    assert short[5] == "ACTIONS hidden: the window is too short for both the log and the stream"
    assert short[6] == "ordinary visible discussion"
    assert not any(text.startswith(("ACTIONS last hour", "LEAD   ")) for text in short)
