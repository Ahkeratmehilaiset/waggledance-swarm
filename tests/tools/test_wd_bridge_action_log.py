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


def log_lines(shell, rows, now=NOW, setup="", after=""):
    audit = ROOT / ".codex-audit"
    audit.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bridge-action-log-", dir=audit) as directory:
        source = Path(directory) / "rows.json"
        source.write_text(json.dumps(rows), encoding="utf-8")
        command = (
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
            f". '{SCRIPT}' -RuntimeRoot '{directory}' -PlainText\n"
            f"{setup}\n"
            "$log = New-WdConversationActionLog (Get-WdConversationIdentityRegistry)\n"
            # A replay renders at its own time, so rows are taken in against that clock too.
            f"$now = [DateTimeOffset]::Parse('{now}').UtcDateTime\n"
            "$log.Clock = $now\n"
            # Windows PowerShell 5.1 returns a JSON array as one object; assigning it first unrolls it.
            f"$rows = [IO.File]::ReadAllText('{source}') | ConvertFrom-Json\n"
            "foreach ($r in $rows) { Update-WdConversationActionLog $log $r }\n"
            f"{after}\n"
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
    assert lanes["LEAD"]["text"] == "LEAD   ............ | no outcome 1h, 0 since start | no row seen"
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
    # The two bound replies answer one request and name no head: one answer, not a verdict.
    assert text.startswith("RCO1   ") and "| 1 verdict 1 test 1 done 1 answer 1h, 4 since 12:10Z |" in text
    assert "no bridge action since 12:18Z" in text


def test_trail_buckets_are_five_minutes_with_dot_colon_and_star(shell):
    rows = [row("codex-tools-1", m, "done", "done", f"codex-tools-1/t{m}") for m in (2, 3, 31, 58)]
    rows.append(row("codex-tools-1", -1, "done", "done", "codex-tools-1/old", ts="2026-12-02T10:00:00Z"))
    lanes, _ = log_lines(shell, rows)
    # 13:00 now: 12:58 is the newest bucket, 12:31 is 29 min old, 12:02 and 12:03 share the oldest.
    # The 10:00Z row is read last here, like a row delivered late: it does not move the start
    # of the window back, and it is not counted under a label it is not in.
    assert lanes["TOOLS"]["text"].startswith("TOOLS  *.....:....: | 4 done 1h, 4 since 12:02Z |")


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
                "withdrawn_by_requester", "closed_stale", "rco_pass", "changes_requested", "ack", "acked",
                "RCO-PASS", "pass_requested", "validation_pass_needed", "not_observed", "validation_reported",
                "ack_required", "autonomous_merge_receipt", "deferred_with_reason", "retracted",
                "changes_requested_retracted", "changes_requested_resolved", "changes_requested_withdrawn",
                "finding_retracted", "finding_withdrawn", "rco_finding_retracted", "rco_finding_withdrawn",
                "withdrawal_requested"]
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
    assert "| 1 verdict 1h, 1 since 12:10Z |" in lanes["RCO1"]["text"]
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
    assert "| 3 verdict 1h, 3 since 12:10Z |" in lanes["RCO1"]["text"]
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
    assert "| 2 verdict 1h, 2 since 12:10Z |" in lanes["RCO3"]["text"]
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
    assert "| 1 head 1h, 1 since 12:10Z |" in lanes["FABLE"]["text"]
    # Lead's second reply names no head: an answer beside the verdict.
    assert "| 1 verdict 1 answer 1h, 2 since 12:10Z |" in lanes["LEAD"]["text"]
    assert "| no outcome 1h, 0 since 12:10Z |" in lanes["TOOLS"]["text"]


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


def test_a_reply_verdict_is_read_from_the_result_object_and_the_top_level_wins(shell):
    # Operator screen 2026-12-03: six review answers of RCO1 and of Lead on PR 2235 counted as
    # nothing, because a reply written with a result object carries pr and head inside it.
    task = "fable-5/guard"
    nested = dict(result=dict(pr=2235, head=HEAD_A, verdict="accept_review"))
    rows = [
        row("claude-rco-1", 10, "message", "answered", task, in_reply_to_request_id="r-1", payload=nested),
        row("claude-rco-1", 11, "message", "answered", task, in_reply_to_request_id="r-2", payload=nested),
        row("codex-lead-1", 12, "message", "answered", task, in_reply_to_request_id="r-1",
            payload=dict(result=dict(pr_number="2235", exact_head=HEAD_B.upper()))),
        # A top-level pair wins: this is PR 2229 at head A, whatever the result says.
        row("codex-tools-1", 13, "message", "answered", task, in_reply_to_request_id="r-1",
            payload=dict(pr=2229, head=HEAD_A, result=dict(pr=2230, head=HEAD_B))),
        row("codex-tools-1", 14, "message", "answered", task, in_reply_to_request_id="r-2",
            payload=dict(pr=2229, head=HEAD_A)),
        # A head that is not forty hex digits is not a head: an answer.
        row("claude-rco-2", 15, "message", "answered", task, in_reply_to_request_id="r-1",
            payload=dict(result=dict(pr=2235, head="945206d9"))),
        # A result that is text, a list or a number is not read.
        row("grok-build-1", 16, "message", "answered", task, in_reply_to_request_id="r-1",
            payload=dict(result=f"pr 2235 head {HEAD_A}")),
        # The author's own reply on its own task is not a verdict on its own work.
        row("fable-5", 17, "message", "answered", task, in_reply_to_request_id="r-9", payload=nested),
        # Gemini on this fix: a renewal named in the result object is not a new verdict, and
        # not an answer either.
        row("gemini-build-1", 18, "message", "answered", task, in_reply_to_request_id="r-1",
            payload=dict(result=dict(pr=2235, head=HEAD_B, renewal_of=HEAD_A))),
        # RCO1 on this fix: a pair is never made from two levels (pr on top, head in the result).
        row("claude-rco-3", 19, "message", "answered", task, in_reply_to_request_id="r-1",
            payload=dict(pr=2235, result=dict(head=HEAD_A))),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| 1 verdict 1h, 1 since 12:10Z |" in lanes["RCO1"]["text"]  # same head twice: once
    assert "| 1 verdict 1h, 1 since 12:10Z |" in lanes["LEAD"]["text"]
    assert "| 1 verdict 1h, 1 since 12:10Z |" in lanes["TOOLS"]["text"]
    assert "| 1 answer 1h, 1 since 12:10Z |" in lanes["RCO2"]["text"]
    assert "| 1 answer 1h, 1 since 12:10Z |" in lanes["GROKB"]["text"]
    assert "| 1 answer 1h, 1 since 12:10Z |" in lanes["FABLE"]["text"]
    assert "| no outcome 1h, 0 since 12:10Z |" in lanes["GEMINI"]["text"]
    assert "| 1 answer 1h, 1 since 12:10Z |" in lanes["RCO3"]["text"]
    # Nothing nested reaches the quality line or the review rounds.
    assert lanes["RCO1"]["text"].endswith("| catches fixed 0, misses 0")
    assert "review rounds" not in lanes["FABLE"]["text"]


def test_a_formal_decision_still_needs_its_head_at_the_top_level(shell):
    nested = dict(result=dict(pr=2235, head=HEAD_A))
    rows = [
        row("claude-rco-1", 10, "decision", "rco_pass", "fable-5/guard", payload=nested),
        row("claude-rco-2", 11, "decision", "changes_requested", "fable-5/guard", payload=nested),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| no outcome 1h, 0 since 12:10Z |" in lanes["RCO1"]["text"]
    # An objection without a top-level head counted before this change too, by its task.
    assert "| 1 verdict 1h, 1 since 12:10Z |" in lanes["RCO2"]["text"]
    assert "review rounds" not in lanes["FABLE"]["text"]


def test_an_answer_counts_once_per_request_and_receipts_asks_and_closeouts_never(shell):
    task = "operator/build"
    rows = [
        row("codex-lead-1", 5, "message", "requested", task, request_id="q-1", to="grok-build-1,gemini-build-1"),
        row("grok-build-1", 10, "message", "received", task, in_reply_to_request_id="q-1"),
        row("grok-build-1", 11, "message", "in_progress", task, in_reply_to_request_id="q-1"),
        row("grok-build-1", 12, "message", "answered", task, in_reply_to_request_id="q-1"),
        row("grok-build-1", 13, "message", "answered", task, in_reply_to_request_id="q-1"),  # sent twice
        row("grok-build-1", 14, "message", "answered", task, in_reply_to_request_id="q-2"),
        # A new ask bound to a request is not an answer.
        row("gemini-build-1", 15, "message", "requested", task, request_id="q-3", to="codex-lead-1",
            in_reply_to_request_id="q-1"),
        # The requester's closeout and its own row on its own request are not answers.
        row("codex-lead-1", 16, "message", "answered", task, in_reply_to_request_id="q-1"),
        row("codex-lead-1", 17, "message", "superseded", task, in_reply_to_request_id="q-1"),
        row("codex-lead-1", 18, "message", "superseded", task, in_reply_to_request_id="q-7"),
        # A decision that answers a request without a head is an answer too.
        row("claude-rco-1", 19, "decision", "accepted", task, in_reply_to_request_id="q-1"),
        # An unverified sender never counts.
        row("claude-rco-2", 20, "message", "answered", task, in_reply_to_request_id="q-1",
            uuid="00000000-0000-0000-0000-000000000000"),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| 2 answer 1h, 2 since 12:05Z |" in lanes["GROKB"]["text"]
    assert "| no outcome 1h, 0 since 12:05Z |" in lanes["GEMINI"]["text"]
    assert "| no outcome 1h, 0 since 12:05Z |" in lanes["LEAD"]["text"]
    assert "| 1 answer 1h, 1 since 12:05Z |" in lanes["RCO1"]["text"]
    assert "| no outcome 1h, 0 since 12:05Z |" in lanes["RCO2"]["text"]


def test_an_unbound_result_row_counts_once_per_row(shell):
    # Operator screen 2026-12-03: Grok delivered its shadow comparison on an update that had no
    # request to bind to, and the log showed no outcome for it.
    result = row("grok-build-1", 43, "message", "answered", "operator/build")
    rows = [
        result,
        dict(result),  # a replayed row is the same row
        row("grok-build-1", 44, "message", "answered", "operator/build"),
        row("grok-build-1", 45, "message", "info", "operator/build"),
        row("grok-build-1", 46, "message", "notice", "operator/build"),
        row("grok-build-1", 47, "message", "answered", ""),  # no task: not counted
        row("grok-build-1", 48, "status", "answered", "operator/build"),
    ]
    lanes, _ = log_lines(shell, rows)
    # A report is the lane's own word, named apart from an answer to a request.
    assert "| 2 report 1h, 2 since 12:43Z |" in lanes["GROKB"]["text"]


def test_the_second_count_is_labelled_by_what_the_window_has_read(shell):
    # The count covers only rows this window has read, so it says since when; it says 24h only
    # once the first verified row is a day old. An unverified row does not move the start.
    rows = [
        row("claude-rco-2", -1, "message", "info", "x/y", ts="2026-12-01T02:00:00Z",
            uuid="00000000-0000-0000-0000-000000000000"),
        row("codex-tools-1", -1, "done", "done", "codex-tools-1/a", ts="2026-12-02T06:01:00Z"),
        row("codex-tools-1", 30, "done", "done", "codex-tools-1/b"),
    ]
    lanes, header = log_lines(shell, rows)
    assert "rows this window has read" in header
    assert "| 1 done 1h, 2 since 06:01Z |" in lanes["TOOLS"]["text"]
    assert "| no outcome 1h, 0 since 06:01Z |" in lanes["LEAD"]["text"]
    old = row("codex-tools-1", -1, "done", "done", "codex-tools-1/old", ts="2026-12-01T13:00:00Z")
    lanes, _ = log_lines(shell, [old] + rows)
    # The day-old row itself is outside the 24 hours it now names.
    assert "| 1 done 1h, 2 24h |" in lanes["TOOLS"]["text"]
    # RCO1 and RCO2 on this fix: the same old row read late does not turn the label into 24h.
    lanes, _ = log_lines(shell, rows + [old])
    assert "| 1 done 1h, 2 since 06:01Z |" in lanes["TOOLS"]["text"]


def test_many_outcomes_are_counted_in_full_and_a_dropped_one_is_said(shell):
    # Lead on this fix, reproduced at main 946e9f76: 513 done rows two minutes old showed as 512,
    # because the list dropped its oldest row whatever its age.
    rows = [row("codex-tools-1", 58, "done", "done", f"codex-tools-1/t{n}") for n in range(513)]
    lanes, _ = log_lines(shell, rows)
    assert "| 513 done 1h, 513 since 12:58Z |" in lanes["TOOLS"]["text"]
    # Past the limit the oldest go, and both counts say they are a lower bound.
    few = [row("codex-tools-1", 50 + n, "done", "done", f"codex-tools-1/t{n}") for n in range(6)]
    lanes, _ = log_lines(shell, few, setup="$script:WdConversationOutcomeLimit = 4")
    assert "| 4 done or more 1h, 4 or more since 12:50Z |" in lanes["TOOLS"]["text"]
    # Once the dropped outcome is older than the hour, the hour count is exact again.
    lanes, _ = log_lines(shell, few, now="2026-12-02T13:51:30Z", setup="$script:WdConversationOutcomeLimit = 4")
    assert "| 4 done 1h, 4 or more since 12:50Z |" in lanes["TOOLS"]["text"]
    # A day-old outcome leaves by age and is not a dropped one.
    old = [row("codex-tools-1", -1, "done", "done", "codex-tools-1/old", ts="2026-12-01T12:00:00Z")] + few[:3]
    lanes, _ = log_lines(shell, old, setup="$script:WdConversationOutcomeLimit = 3")
    assert "| 3 done 1h, 3 24h |" in lanes["TOOLS"]["text"]


def test_only_an_answered_message_or_an_accepting_decision_counts_as_a_bound_reply(shell):
    # Lead on this fix: the count has its own rule, apart from the rule that ends a wait. A bound
    # row with status closed, cancelled, update, done or accepted (a queue receipt) from an
    # expected responder ended the wait and so counted; none of them is work, with or without a
    # PR head at either level.
    task = "fable-5/guard"
    top = dict(pr=2235, head=HEAD_A)
    nested = dict(result=dict(pr=2235, head=HEAD_A))
    rows = [row("fable-5", 1, "message", "requested", task, request_id="q-1", to="codex-tools-1,claude-rco-1",
                expected_responders={"codex-tools-1": {}, "claude-rco-1": {}})]
    minute = 2
    for status in ("closed", "cancelled", "update", "done", "accepted", "received", "info", "completed"):
        for number, payload in enumerate((None, top, nested)):
            extra = dict(payload=payload) if payload else {}
            rows.append(row("codex-tools-1", minute, "message", status, task,
                            in_reply_to_request_id=f"q-{status}-{number}", **extra))
            minute += 1
    lanes, _ = log_lines(shell, rows)
    assert "| no outcome 1h, 0 since 12:01Z |" in lanes["TOOLS"]["text"]
    positive = [
        row("claude-rco-1", 40, "message", "answered", task, in_reply_to_request_id="q-1"),
        row("claude-rco-1", 41, "message", "answered", task, in_reply_to_request_id="q-2", payload=nested),
        row("claude-rco-2", 42, "decision", "accepted", task, in_reply_to_request_id="q-1"),
        row("claude-rco-2", 43, "decision", "rejected", task, in_reply_to_request_id="q-2",
            payload=dict(result=dict(pr=2235, head=HEAD_B))),
        row("codex-lead-1", 44, "message", "answered_after_recovery", task, in_reply_to_request_id="q-1", payload=top),
    ]
    lanes, _ = log_lines(shell, rows + positive)
    assert "| 1 verdict 1 answer 1h, 2 since 12:01Z |" in lanes["RCO1"]["text"]
    assert "| 1 verdict 1 answer 1h, 2 since 12:01Z |" in lanes["RCO2"]["text"]
    assert "| 1 verdict 1h, 1 since 12:01Z |" in lanes["LEAD"]["text"]
    assert "| no outcome 1h, 0 since 12:01Z |" in lanes["TOOLS"]["text"]


def test_the_known_author_of_a_pr_gives_no_verdict_on_it_from_any_task(shell):
    # RCO2 on this fix: on a task named operator/... the task id names no author, so the log
    # uses the author it already knows for the PR.
    rows = [
        row("claude-rco-1", 10, "decision", "rco_pass", "fable-5/guard", payload=dict(pr=2240, head=HEAD_A)),
        row("fable-5", 11, "message", "answered", "operator/build", in_reply_to_request_id="q-1",
            payload=dict(result=dict(pr=2240, head=HEAD_B))),
        row("codex-lead-1", 12, "message", "answered", "operator/build", in_reply_to_request_id="q-1",
            payload=dict(result=dict(pr=2240, head=HEAD_B))),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| 1 answer 1h, 1 since 12:10Z |" in lanes["FABLE"]["text"]
    assert "| 1 verdict 1h, 1 since 12:10Z |" in lanes["LEAD"]["text"]


def test_a_reader_restart_makes_every_count_a_lower_bound(shell):
    # RCO1 on this fix: after a truncated or replaced log only a bounded tail is replayed, so
    # rows in between were never read and no count may look whole.
    rows = [row("codex-tools-1", 30, "done", "done", "codex-tools-1/a")]
    gap = "Set-WdConversationActionGap $log ([DateTimeOffset]::Parse('2026-12-02T12:40:00Z').UtcDateTime)"
    lanes, _ = log_lines(shell, rows, after=gap)
    assert "| 1 done or more 1h, 1 or more since 12:30Z |" in lanes["TOOLS"]["text"]
    assert "| not all rows read 1h, 0 or more since 12:30Z |" in lanes["LEAD"]["text"]
    lanes, _ = log_lines(shell, rows, after=gap, now="2026-12-02T13:45:00Z")
    assert "| no outcome 1h, 1 or more since 12:30Z |" in lanes["TOOLS"]["text"]
    lanes, _ = log_lines(shell, rows, after=gap, now="2026-12-03T12:45:00Z")
    assert "| no outcome 1h, 0 24h |" in lanes["TOOLS"]["text"]
    source = SCRIPT.read_text(encoding="utf-8")
    restart = source.index("history gap possible. Restarting with bounded context")
    assert "Set-WdConversationActionGap $view.ActionLog" in source[restart:restart + 400]
    # RCO1, round 2: a log that was away and came back leaves the same kind of unread span.
    missing = source.index("log_missing; waiting for bridge log")
    assert "Set-WdConversationActionGap $view.ActionLog" in source[missing:missing + 400]


def test_a_row_dated_in_the_future_does_not_empty_the_list(shell):
    # RCO2 on this fix: age was measured from the row just read, so one row dated ahead removed
    # every earlier outcome of its lane without a word.
    rows = [
        row("codex-tools-1", 10, "done", "done", "codex-tools-1/a"),
        row("codex-tools-1", -1, "done", "done", "codex-tools-1/b", ts="2099-01-01T00:00:00Z"),
        row("codex-tools-1", 12, "done", "done", "codex-tools-1/c"),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| 2 done 1h, 2 since 12:10Z |" in lanes["TOOLS"]["text"]


def test_a_receipt_with_a_pr_head_and_a_reply_to_an_own_request_are_no_verdict(shell):
    # Tools on this fix, reproduced on both PowerShell versions at b07978cf: a queued receipt
    # (message, status accepted) with a nested pr and head added a verdict while the request
    # still waited, and a lane's reply to its own request on an operator task did too.
    nested = dict(result=dict(pr=2235, head=HEAD_A))
    expected = {"codex-tools-1": {}, "claude-rco-1": {}}
    rows = [
        row("codex-lead-1", 5, "message", "requested", "operator/build", request_id="q-1",
            to="codex-tools-1,claude-rco-1", expected_responders=expected),
        row("codex-tools-1", 6, "message", "accepted", "operator/build", in_reply_to_request_id="q-1", payload=nested),
        row("codex-lead-1", 7, "message", "answered", "operator/build", in_reply_to_request_id="q-1", payload=nested),
        # The author's bound receipt that names its own head is not a pushed head either.
        row("fable-5", 8, "message", "accepted", "fable-5/guard", in_reply_to_request_id="q-9",
            payload=dict(pr=2235, head=HEAD_A)),
    ]
    lanes, _ = log_lines(shell, rows)
    assert "| no outcome 1h, 0 since 12:05Z |" in lanes["TOOLS"]["text"]
    assert "| no outcome 1h, 0 since 12:05Z | waiting on 2 of 2 replies since 12:05Z" in lanes["LEAD"]["text"]
    assert "| no outcome 1h, 0 since 12:05Z |" in lanes["FABLE"]["text"]
    # The positive control: a separate responder's answered row is a verdict and ends its wait.
    lanes, _ = log_lines(shell, rows + [
        row("claude-rco-1", 9, "message", "answered", "operator/build", in_reply_to_request_id="q-1", payload=nested)])
    assert "| 1 verdict 1h, 1 since 12:05Z |" in lanes["RCO1"]["text"]
    assert "waiting on 1 of 2 replies since 12:05Z" in lanes["LEAD"]["text"]


def test_the_second_count_holds_only_outcomes_from_the_time_its_label_names(shell):
    # Lead, round 2: a first outcome at 12:24Z, then a late one dated 11:14Z, read at 12:44Z gave
    # "2 since 12:24Z" although one happened since 12:24Z.
    rows = [
        row("codex-tools-1", 24, "done", "done", "codex-tools-1/a"),
        row("codex-tools-1", -1, "done", "done", "codex-tools-1/late", ts="2026-12-02T11:14:00Z"),
    ]
    lanes, _ = log_lines(shell, rows, now="2026-12-02T12:44:00Z")
    assert "| 1 done 1h, 1 since 12:24Z |" in lanes["TOOLS"]["text"]
    # The hour is its own span: a late row inside it is in the trail and in the hour count.
    rows[1] = row("codex-tools-1", 10, "done", "done", "codex-tools-1/late")
    lanes, _ = log_lines(shell, rows, now="2026-12-02T12:44:00Z")
    assert lanes["TOOLS"]["text"].startswith("TOOLS  .....:.:.... | 2 done 1h, 1 since 12:24Z |")
    # Just before the window has a day the label still names the first row; with a day it is
    # 24h, and by then the first row and everything older have left the day anyway.
    later = rows + [row("codex-tools-1", 50, "done", "done", "codex-tools-1/b")]
    lanes, _ = log_lines(shell, later, now="2026-12-03T12:05:00Z")
    assert "| no outcome 1h, 2 since 12:24Z |" in lanes["TOOLS"]["text"]
    lanes, _ = log_lines(shell, later, now="2026-12-03T12:30:00Z")
    assert "| no outcome 1h, 1 24h |" in lanes["TOOLS"]["text"]
    # A reader restart inside the span still makes it a lower bound.
    gap = "Set-WdConversationActionGap $log ([DateTimeOffset]::Parse('2026-12-02T12:40:00Z').UtcDateTime)"
    lanes, _ = log_lines(shell, rows, now="2026-12-02T12:44:00Z", after=gap)
    assert "| 2 done or more 1h, 1 or more since 12:24Z |" in lanes["TOOLS"]["text"]


def test_a_reply_to_an_own_request_is_known_from_its_binding_after_the_table_forgot_it(shell):
    # Tools, round 2: the table keeps 16 requests per lane. A reply to the evicted first of 17
    # own requests on an operator task, with a PR pair, still counted as a verdict. The binding
    # of the reply names the requester, and that is used too.
    nested = dict(result=dict(pr=2235, head=HEAD_A))
    lead = dict(agent="codex-lead-1", agent_uuid=IDENTITIES["codex-lead-1"], session_id="s", run_id="r")
    rows = [row("codex-lead-1", minute, "message", "requested", "operator/build", request_id=f"q-{minute}",
                to="claude-rco-1", expected_responders={"claude-rco-1": {}}) for minute in range(1, 18)]
    own = row("codex-lead-1", 20, "message", "answered", "operator/build", in_reply_to_request_id="q-1",
              in_reply_to_requester=lead, payload=nested)
    lanes, _ = log_lines(shell, rows + [own])
    assert "| no outcome 1h, 0 since 12:01Z |" in lanes["LEAD"]["text"]
    # The same reply without a PR pair is no answer either, and neither is one whose request
    # lies outside the replay.
    plain = dict(own, payload={})
    lanes, _ = log_lines(shell, rows + [plain])
    assert "| no outcome 1h, 0 since 12:01Z |" in lanes["LEAD"]["text"]
    lanes, _ = log_lines(shell, [own])
    assert "| no outcome 1h, 0 since 12:20Z |" in lanes["LEAD"]["text"]
    # The ordinary responder, bound to the same requester: a verdict.
    lanes, _ = log_lines(shell, rows + [own, row(
        "claude-rco-1", 21, "message", "answered", "operator/build", in_reply_to_request_id="q-1",
        in_reply_to_requester=lead, payload=nested)])
    assert "| 1 verdict 1h, 1 since 12:01Z |" in lanes["RCO1"]["text"]
    assert "| no outcome 1h, 0 since 12:01Z |" in lanes["LEAD"]["text"]
    # A requester field that is no object, or names nobody, changes nothing.
    for odd in ("codex-lead-1", {"agent": 7}, {}):
        lanes, _ = log_lines(shell, [dict(own, in_reply_to_requester=odd)])
        assert "| 1 verdict 1h, 1 since 12:20Z |" in lanes["LEAD"]["text"], odd


def test_an_outcome_leaves_the_list_only_when_no_render_can_count_it(shell):
    # RCO1 on this fix: eviction measured from the row just read removed an outcome that was a
    # day older than that row to the second, while a render a second earlier still counted it.
    rows = [
        row("codex-tools-1", -1, "done", "done", "codex-tools-1/a", ts="2026-12-01T13:00:30Z"),
        row("codex-tools-1", -1, "done", "done", "codex-tools-1/b", ts="2026-12-02T13:04:00Z"),
    ]
    # The second row is dated four minutes after the render and less than a day and five
    # minutes after the first one, which the render still counts.
    lanes, _ = log_lines(shell, rows, now="2026-12-02T13:00:00Z")
    assert "| no outcome 1h, 1 since 13:00Z |" in lanes["TOOLS"]["text"]
    # A day and five minutes older than the row just read: no render after that row counts it.
    rows.append(row("codex-tools-1", -1, "done", "done", "codex-tools-1/c", ts="2026-12-02T13:05:30Z"))
    lanes, _ = log_lines(shell, rows, now="2026-12-02T13:06:00Z")
    assert "| 2 done 1h, 2 24h |" in lanes["TOOLS"]["text"]


def test_a_replay_takes_rows_in_against_the_clock_it_renders_with(shell):
    # Lead, round 4: with a render at 2026-12-02T13:00Z, an outcome dated 2026-12-01T13:00:30Z
    # (inside the day) and a row dated 13:06Z (six minutes after the render) gave 0. Taking
    # rows in used the wall clock, so in a replay the later row did not count as dated ahead
    # and removed the first one, a day and five and a half minutes older.
    rows = [
        row("codex-tools-1", -1, "done", "done", "codex-tools-1/a", ts="2026-12-01T13:00:30Z"),
        row("codex-tools-1", -1, "done", "done", "codex-tools-1/b", ts="2026-12-02T13:06:00Z"),
    ]
    lanes, _ = log_lines(shell, rows, now="2026-12-02T13:00:00Z")
    assert "| no outcome 1h, 1 since 13:00Z |" in lanes["TOOLS"]["text"]
    # Rendered at 13:06Z the later row is not ahead of the clock: it counts, and the first one
    # is older than a day for every render from then on.
    lanes, _ = log_lines(shell, rows, now="2026-12-02T13:06:00Z")
    assert "| 1 done 1h, 1 24h |" in lanes["TOOLS"]["text"]
    # Without a replay clock the wall clock is used: the live viewer is unchanged.
    source = SCRIPT.read_text(encoding="utf-8")
    assert "if ($null -ne $Log.Clock) { [DateTime]$Log.Clock } else { [DateTime]::UtcNow }" in source
    assert source.count("$Log.Clock") == 2 and "ActionLog.Clock" not in source
