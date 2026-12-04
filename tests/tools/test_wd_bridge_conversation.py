"""The Windows conversation window is a bounded, byte-inert observation tool."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops/windows/reboot/Show-WdBridgeConversation.ps1"
READER = ROOT / ".agent-bridge/bin/BridgeIncrementalReader.ps1"
SHELLS = sorted({p for p in (shutil.which("powershell.exe"), shutil.which("pwsh")) if p})
pytestmark = pytest.mark.skipif(not SHELLS, reason="PowerShell required")


def quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def event(message="ordinary discussion", **fields):
    return dict(ts_utc="2026-09-13T12:00:00Z", agent="codex-lead-1",
                type="message", status="progress", message=message) | fields


@pytest.fixture(params=SHELLS or [None])
def runtime(request):
    audit = ROOT / ".codex-audit"
    audit.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bridge-conversation-", dir=audit) as directory:
        root = Path(directory)
        (root / "shared").mkdir()
        yield root, request.param


def write_rows(runtime, rows):
    path = runtime[0] / "shared/events.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def run_view(runtime, *, iterations=1, tail=40, mutation="", extra=""):
    command = r"""
$global:polls = 0
function Write-Host {
    param($Object, $ForegroundColor, [switch]$NoNewline)
    [Console]::WriteLine((@{text=[string]$Object; color=[string]$ForegroundColor} | ConvertTo-Json -Compress))
}
function Start-Sleep { param($Milliseconds) $global:polls++; MUTATION }
function Start-Process { throw 'viewer attempted process start' }
function Set-Content { throw 'viewer attempted write' }
function Write-BridgeIncrementalState { throw 'viewer attempted cursor write' }
& SCRIPT -RuntimeRoot RUNTIME -ReaderPath READER -MaxIterations ITERATIONS -InitialTail TAIL -PollIntervalMs 100 EXTRA
""".replace("MUTATION", mutation).replace("SCRIPT", quote(SCRIPT)).replace("RUNTIME", quote(runtime[0])).replace("READER", quote(READER)).replace("ITERATIONS", str(iterations)).replace("TAIL", str(tail)).replace("EXTRA", extra)
    result = subprocess.run([runtime[1], "-NoProfile", "-NonInteractive", "-Command", command],
                            cwd=ROOT, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def test_sender_colors_severity_labels_and_byte_inert_read(runtime):
    rows = [event(agent=agent) for agent in ["codex-lead-1", "codex-tools-1", "claude-rco-1", "claude-rco-2", "fable-5"]]
    rows += [event("error detail", severity="error"), event("warning detail", severity="warning")]
    path = write_rows(runtime, rows)
    sentinel = runtime[0] / "cursor.json"
    sentinel.write_bytes(b"unchanged")
    before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in runtime[0].rglob("*") if p.is_file()}
    output = run_view(runtime)
    discussion = [item for item in output if "ordinary discussion" in item["text"]]
    assert [item["color"] for item in discussion] == ["Cyan", "Green", "Yellow", "Magenta", "Blue"]
    assert all("message/progress" in item["text"] for item in discussion)
    assert next(item for item in output if "error detail" in item["text"])["color"] == "Red"
    assert next(item for item in output if "warning detail" in item["text"])["color"] == "Yellow"
    assert path.exists()
    assert before == {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in runtime[0].rglob("*") if p.is_file()}


def test_grok_advisory_lifecycle_is_visible_with_own_label(runtime):
    write_rows(runtime, [event('Grok consultation answered; report=local.md', agent='grok-scout-1',
                               type='status', status='consultation_answered')])
    rows = [r for r in run_view(runtime) if 'Grok consultation answered' in r['text']]
    assert len(rows) == 1 and rows[0]['color'] == 'DarkCyan'
    assert '[GROK]' in rows[0]['text'] and '[OTHER]' not in rows[0]['text']


def test_worker_lanes_have_their_own_colour_and_label_ahead_of_the_grok_helper_rule(runtime):
    agents = ['grok-build-1', 'gemini-build-1', 'grok-scout-1']
    write_rows(runtime, [event('worker lane row', agent=agent) for agent in agents])
    rows = [r for r in run_view(runtime) if 'worker lane row' in r['text']]
    assert [r['color'] for r in rows] == ['DarkGreen', 'DarkMagenta', 'DarkCyan']
    for row, badge in zip(rows, ['[GROKB]', '[GEMINI]', '[GROK]']):
        assert badge in row['text'] and '[OTHER]' not in row['text']


def test_infrastructure_suppressed_and_replay_bounded(runtime):
    write_rows(runtime, [event("old context")] + [event("noise", type=kind) for kind in
               ["heartbeat", "liveness", "wake_request"]] +
               [event("ack noise", status=status) for status in ["received", "seen", "acknowledged", "wake_ack"]] +
               [event("new substantive")])
    output = run_view(runtime, tail=8)
    text = "\n".join(item["text"] for item in output)
    assert "new substantive" in text
    assert "old context" not in text
    assert "noise" not in text


def test_delta_retains_partial_line_and_does_not_replay_prior_rows(runtime):
    path = write_rows(runtime, [event("initial row")])
    line = json.dumps(event("completed partial"))
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line[:-1])
    mutation = "if ($global:polls -eq 1) { [IO.File]::AppendAllText(" + quote(path) + ", " + quote("}\n") + ") }"
    output = run_view(runtime, iterations=3, mutation=mutation)
    text = "\n".join(item["text"] for item in output)
    assert text.count("initial row") == 1
    assert text.count("completed partial") == 1
    assert "partial" in text.lower()


@pytest.mark.parametrize("change", ["rotation", "truncation"])
def test_discontinuity_visible_and_fresh_bounded_context_replayed(runtime, change):
    path = write_rows(runtime, [event("initial long row " + "x" * 400)])
    new_row = json.dumps(event("after change")) + "\n"
    rename = "[IO.File]::Move(" + quote(path) + ", " + quote(path.with_suffix(".old")) + "); " if change == "rotation" else ""
    mutation = "if ($global:polls -eq 1) { " + rename + "[IO.File]::WriteAllText(" + quote(path) + ", " + quote(new_row) + ") }"
    output = run_view(runtime, iterations=3, mutation=mutation)
    text = "\n".join(item["text"] for item in output)
    assert "history gap possible" in text
    assert text.count("after change") == 1


def test_missing_and_malformed_logs_visible_without_runtime_creation(runtime):
    output = run_view(runtime)
    assert any("log_missing" in item["text"] for item in output)
    assert list((runtime[0] / "shared").iterdir()) == []
    path = runtime[0] / "shared/events.jsonl"
    path.write_bytes(b"ordinary invalid record\n")
    output = run_view(runtime)
    assert any("invalid_json" in item["text"] and item["color"] == "Red" for item in output)
    assert path.read_bytes() == b"ordinary invalid record\n"


def test_plain_text_controls_and_truncation_remain_one_labeled_line(runtime):
    write_rows(runtime, [event("line one\nline two\t" + "x" * 1300)])
    output = run_view(runtime)
    message = next(item["text"] for item in output if "line one" in item["text"])
    assert "\n" not in message and "\t" not in message
    assert "[truncated]" in message
    assert len(message) < 1600


def test_zero_initial_tail_shows_only_new_rows(runtime):
    path = write_rows(runtime, [event("existing row")])
    new_row = json.dumps(event("new row")) + "\n"
    mutation = "if ($global:polls -eq 1) { [IO.File]::AppendAllText(" + quote(path) + ", " + quote(new_row) + ") }"
    output = run_view(runtime, tail=0, iterations=2, mutation=mutation)
    text = "\n".join(item["text"] for item in output)
    assert "existing row" not in text
    assert text.count("new row") == 1


def test_existing_runtime_mutex_exits_without_entering_reader(runtime):
    # A separate holder process owns the same session-local mutex while the
    # viewer runs in its child process. No persisted lock/checkpoint is needed.
    digest = hashlib.sha256(str(runtime[0].resolve()).rstrip("\\/").lower().encode()).hexdigest().upper()
    mutex_name = "Local\\WD-BridgeConversation-" + digest
    command = "$mutex = New-Object Threading.Mutex($false, " + quote(mutex_name) + "); "
    command += "[void]$mutex.WaitOne(0); try { & " + quote(runtime[1])
    command += " -NoProfile -NonInteractive -File " + quote(SCRIPT)
    command += " -RuntimeRoot " + quote(runtime[0])
    # Invalid reader would fail if duplicate suppression reached the reader.
    command += " -ReaderPath " + quote(runtime[0] / "missing-reader.ps1")
    command += " -MaxIterations 1 } finally { $mutex.ReleaseMutex(); $mutex.Dispose() }"
    result = subprocess.run([runtime[1], "-NoProfile", "-NonInteractive", "-Command", command],
                            cwd=ROOT, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    assert "already open for this runtime" in result.stdout
    assert list((runtime[0] / "shared").iterdir()) == []


def summary(output):
    summaries = [item["text"] for item in output if "rows=" in item["text"]]
    assert len(summaries) == 1, "plain output should emit one final session summary"
    text = summaries[0]
    match = re.search(
        r"rows=(\d+) visible=(\d+) hidden: hb=(\d+) wake=(\d+) ack=(\d+) filter=(\d+) skipped=(\d+)",
        text,
    )
    assert match, text
    counts = dict(zip(["rows", "visible", "hb", "wake", "ack", "filter", "skipped"],
                      map(int, match.groups())))
    assert "READ-ONLY" in text
    assert "authority" in text.lower()
    return counts, text


def test_all_heartbeat_context_reports_hidden_counts_without_idle_spam(runtime):
    write_rows(runtime, [event("hidden liveness", type="heartbeat") for _ in range(4)])
    output = run_view(runtime, iterations=5)
    counts, text = summary(output)
    assert counts == dict(rows=4, visible=0, hb=4, wake=0, ack=0, filter=0, skipped=0)
    assert "lag=0B" in text
    assert not any("hidden liveness" in item["text"] for item in output)
    assert len(output) <= 4, "unchanged polls should not flood plain output"


def test_plain_text_counts_rows_not_unique_work_and_separates_exclusions(runtime):
    work = event("repeated visible discussion")
    write_rows(runtime, [event(type="heartbeat"), event(type="wake_request"),
                        event(status="received"), work, work,
                        event("unknown future discussion", type="future_kind")])
    output = run_view(runtime, extra="-PlainText")
    counts, text = summary(output)
    assert counts == dict(rows=6, visible=3, hb=1, wake=1, ack=1, filter=0, skipped=0)
    assert sum("repeated visible discussion" in item["text"] for item in output) == 2
    assert "lag=0B" in text


def test_agent_and_type_filters_match_exact_fields_and_disclose_hidden_rows(runtime):
    write_rows(runtime, [event("selected discussion"),
                        event("other sender", agent="codex-lead-10"),
                        event("other type", type="message_extra"),
                        event("other lane", agent="codex-tools-1"),
                        event("heartbeat noise", type="heartbeat")])
    output = run_view(runtime, extra="-PlainText -AgentFilter codex-lead-1 -TypeFilter message")
    counts, _ = summary(output)
    assert counts == dict(rows=5, visible=1, hb=1, wake=0, ack=0, filter=3, skipped=0)
    text = "\n".join(item["text"] for item in output)
    assert "selected discussion" in text
    assert all(hidden not in text for hidden in ["other sender", "other type", "other lane", "heartbeat noise"])


def test_zero_tail_counts_only_selected_skipped_context_and_new_rows(runtime):
    path = write_rows(runtime, [event("skipped existing discussion")])
    new_row = json.dumps(event("new visible discussion")) + "\n"
    mutation = "if ($global:polls -eq 1) { [IO.File]::AppendAllText(" + quote(path) + ", " + quote(new_row) + ") }"
    output = run_view(runtime, tail=0, iterations=3, mutation=mutation, extra="-PlainText")
    counts, text = summary(output)
    assert counts == dict(rows=2, visible=1, hb=0, wake=0, ack=0, filter=0, skipped=1)
    assert "lag=0B" in text
    assert not any("skipped existing discussion" in item["text"] for item in output)


def test_delta_row_cap_exposes_exact_remaining_byte_lag(runtime):
    path = write_rows(runtime, [event("initial context")])
    lines = [json.dumps(event("delta discussion " + str(index))) + "\n" for index in range(205)]
    delta_path = runtime[0] / "supplied-delta.jsonl"
    delta_path.write_text("".join(lines), encoding="utf-8", newline="")
    mutation = ("if ($global:polls -eq 1) { [IO.File]::AppendAllText(" + quote(path) +
                ", [IO.File]::ReadAllText(" + quote(delta_path) + ")) }")
    output = run_view(runtime, tail=0, iterations=2, mutation=mutation, extra="-PlainText")
    counts, text = summary(output)
    assert counts == dict(rows=201, visible=200, hb=0, wake=0, ack=0, filter=0, skipped=1)
    assert "lag=" + str(len("".join(lines[200:]).encode("utf-8"))) + "B" in text
    assert sum("delta discussion" in item["text"] for item in output) == 200


def test_missing_source_reports_unknown_lag_not_zero(runtime):
    output = run_view(runtime, iterations=3, extra="-PlainText")
    counts, text = summary(output)
    assert counts == dict(rows=0, visible=0, hb=0, wake=0, ack=0, filter=0, skipped=0)
    assert "lag=unknown" in text
    assert list((runtime[0] / "shared").iterdir()) == []


def test_role_and_status_only_severity_have_textual_badges(runtime):
    agents = ["codex-lead-1", "codex-tools-1", "claude-rco-1", "claude-rco-2", "fable-5", "observer-1"]
    write_rows(runtime, [event("role badge", agent=agent) for agent in agents] +
               [event("status-only failure", status="failed"), event("status-only warning", status="warn")])
    output = run_view(runtime, extra="-PlainText")
    role_lines = [item["text"] for item in output if "role badge" in item["text"]]
    for line, agent, badge in zip(role_lines, agents, ["LEAD", "TOOLS", "RCO1", "RCO2", "FABLE", "OTHER"]):
        assert "[" + agent + "]" in line
        assert "[" + badge + "]" in line
        assert "[message/progress]" in line
    assert len(role_lines) == 6
    failure = next(item for item in output if "status-only failure" in item["text"])
    warning = next(item for item in output if "status-only warning" in item["text"])
    assert "[ERROR]" in failure["text"] and failure["color"] == "Red"
    assert "[WARN]" in warning["text"] and warning["color"] == "Yellow"


def run_view_functions(runtime, body):
    command = "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
    command += ". " + quote(SCRIPT) + " -RuntimeRoot " + quote(runtime[0]) + " -PlainText\n" + body
    before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in runtime[0].rglob("*") if p.is_file()}
    result = subprocess.run([runtime[1], "-NoProfile", "-NonInteractive", "-Command", command],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=45)
    assert result.returncode == 0, result.stderr
    assert before == {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in runtime[0].rglob("*") if p.is_file()}
    return json.loads(result.stdout)


def test_pause_defers_initial_read_and_preserves_cursor_until_resume_and_quit(runtime):
    report = run_view_functions(runtime, r"""
function Write-Host { param($Object, $ForegroundColor) }
$global:view = New-WdConversationView
$global:view.Interactive = $false
$global:view.Controls = $true
$global:poll = 0
$global:keyPoll = -1
$global:keys = @('P', '', 'P', 'P', '', 'PQ', 'Y')
$global:pending = [Collections.Generic.Queue[string]]::new()
$global:reads = [Collections.Generic.List[object]]::new()
$global:frames = [Collections.Generic.List[object]]::new()
$global:firstCursor = [pscustomobject]@{offset=100; file_identity='ordinary-fixture'; generation=$null}
function New-WdConversationView { return $global:view }
function Get-WdConversationKey {
    # One entry per poll; each of its characters is one key press in that poll (Q asks, Y closes in a later poll).
    if ($global:keyPoll -ne $global:poll) {
        $global:keyPoll = $global:poll
        foreach ($press in ([string]$global:keys[$global:poll]).ToCharArray()) { $global:pending.Enqueue([string]$press) }
    }
    if ($global:pending.Count -eq 0) { return '' }
    return $global:pending.Dequeue()
}
function Start-Sleep { param($Milliseconds) $global:poll++ }
function Read-BridgeEventTail {
    param($Path, $MaxLines, $MaxBytes)
    $global:reads.Add(@{kind='tail'; poll=$global:poll; max_rows=$MaxLines; max_bytes=$MaxBytes})
    return [pscustomobject]@{status='OK'; reason='rows_available'; rows=@([pscustomobject]@{type='message';message='first'});
        candidate_cursor=$global:firstCursor; snapshot_length=150}
}
function Read-BridgeEventDelta {
    param($Path, $Cursor, $MaxRows, $MaxBytes)
    $global:reads.Add(@{kind='delta'; poll=$global:poll; offset=$Cursor.offset;
        identity=$Cursor.file_identity; same_cursor=[object]::ReferenceEquals($Cursor, $global:firstCursor);
        max_rows=$MaxRows; max_bytes=$MaxBytes})
    return [pscustomobject]@{status='OK'; reason='rows_available'; rows=@([pscustomobject]@{type='message';message='second'});
        candidate_cursor=[pscustomobject]@{offset=150;file_identity='ordinary-fixture';generation=$null}; snapshot_length=150}
}
function Show-WdConversationFrame {
    param($View)
    $global:frames.Add(@{poll=$global:poll; paused=$View.Paused; rows=$View.Counts.rows;
        summary=(Get-WdConversationSummary $View)})
}
Invoke-WdConversationLoop -EventsPath 'unused-ordinary-fixture' -Tail 40 -PollMs 100 -Iterations 10
@{reads=@($global:reads.ToArray()); frames=@($global:frames.ToArray()); quit=$global:view.Quit;
    rows=$global:view.Counts.rows; visible=$global:view.Counts.visible} | ConvertTo-Json -Depth 6 -Compress
""")
    assert [(read["kind"], read["poll"]) for read in report["reads"]] == [("tail", 2), ("delta", 5)]
    delta = report["reads"][1]
    assert delta["same_cursor"] is True
    assert delta["offset"] == 100 and delta["identity"] == "ordinary-fixture"
    assert delta["max_rows"] == 200 and delta["max_bytes"] == 4194304
    assert [frame["rows"] for frame in report["frames"]] == [0, 0, 1, 1, 1, 2]
    assert all("lag=unknown" in frame["summary"] for frame in report["frames"] if frame["paused"])
    assert report["quit"] is True and report["rows"] == report["visible"] == 2


def test_control_cycles_preserve_bounded_history_and_read_counts(runtime):
    report = run_view_functions(runtime, r"""
$view = New-WdConversationView
$view.Interactive = $true
$view.Counts.rows = 12
$view.Counts.visible = 9
for ($i=0; $i -lt 205; $i++) { Add-WdConversationLine $view ('line-' + $i) 'Green' }
$bounded = @{count=$view.Entries.Count; first=$view.Entries[0].Text; last=$view.Entries[199].Text}
Update-WdConversationControl $view 'A'
$agentFirst = $view.Agent
$agentsSeen = @($agentFirst)
for ($i=0; $i -lt 6; $i++) { Update-WdConversationControl $view 'A'; $agentsSeen += $view.Agent }
$grokFilter = $view.Agent
Update-WdConversationControl $view 'A'
$grokBuildFilter = $view.Agent
Update-WdConversationControl $view 'A'
$geminiBuildFilter = $view.Agent
Update-WdConversationControl $view 'A'
Update-WdConversationControl $view 'T'
$typeFirst = $view.Kind
for ($i=0; $i -lt 7; $i++) { Update-WdConversationControl $view 'T' }
Update-WdConversationControl $view 'P'
$paused = $view.Paused
Update-WdConversationControl $view 'Spacebar'
Update-WdConversationControl $view 'Q'
$quitAfterOne = $view.Quit
$view.Turn++
Update-WdConversationControl $view 'Y'
@{quit_after_one=$quitAfterOne; bounded=$bounded; agent_first=$agentFirst; agents_seen=$agentsSeen; grok_filter=$grokFilter; worker_filters=@($grokBuildFilter, $geminiBuildFilter); type_first=$typeFirst; agent_all=$view.Agent; type_all=$view.Kind;
    count=$view.Entries.Count; first=$view.Entries[0].Text; last=$view.Entries[199].Text;
    rows=$view.Counts.rows; visible=$view.Counts.visible;
    paused=$paused; resumed=(-not $view.Paused); quit=$view.Quit} | ConvertTo-Json -Depth 5 -Compress
""")
    assert report["bounded"] == dict(count=200, first="line-5", last="line-204")
    assert report["agent_first"] == "codex-lead-1" and report["type_first"] == "message"
    assert report["agent_all"] == report["type_all"] == ""
    assert report['grok_filter'] == 'grok-scout-1'
    assert report['worker_filters'] == ['grok-build-1', 'gemini-build-1']
    assert 'claude-rco-3' in report['agents_seen']
    assert (report["count"], report["first"], report["last"]) == (200, "line-5", "line-204")
    assert report["rows"] == 12 and report["visible"] == 9
    assert report["paused"] and report["resumed"] and report["quit"]
    assert report["quit_after_one"] is False


def test_interactive_filters_replay_sanitized_rows_and_keep_reviewer_objections(runtime):
    rows = [
        event("lead item"),
        event("tools\x1b[31m item", agent="codex-tools-1", payload={"unused": "payload-sentinel"}),
        event("first objection", agent="claude-rco-1", type="decision", status="changes_requested"),
        event("second objection", agent="claude-rco-3", type="rco_review", status="rco_reject"),
        event("worker decision", agent="gemini-build-1", type="decision", status="changes_requested"),
        event("ordinary message", agent="claude-rco-2", status="rco_reject"),
        event("lookalike decision", agent="claude-rco-1\x1b[0m", type="decision", status="rco_reject"),
        event("open reviewer finding", agent="claude-rco-2", type="finding", status="open"),
    ]
    path = write_rows(runtime, rows)
    report = run_view_functions(runtime, r"""
$global:printed = [Collections.Generic.List[string]]::new()
function Write-Host { param($Object, $ForegroundColor) $global:printed.Add([string]$Object) }
$global:view = New-WdConversationView
$global:view.Interactive = $true
$global:view.Agent = 'codex-lead-1'
$global:view.Kind = 'message'
function New-WdConversationView { $global:view }
function Get-WdConversationGeometry { [pscustomobject]@{Width=79; Height=16; Left=0; Top=0} }
$global:screen = @{}
function Write-WdConversationScreenLine {
    param($X, $Y, $Text, $Color, $Width)
    $global:screen[$Y] = ConvertTo-WdConversationCellText $Text $Width
}
""" + ". " + quote(READER) + "\nInvoke-WdConversationLoop " + quote(path) + r""" 40 100 1
$filtered = @($view.Frame.Text)
$clipped = @(0..15 | ForEach-Object { $global:screen[$_] })
$ring = $view.Entries | ConvertTo-Json -Compress -Depth 4
Update-WdConversationControl $view 'A'
Show-WdConversationFrame $view
$tools = @($view.Frame.Text)
Update-WdConversationControl $view 'T'
Show-WdConversationFrame $view
$finding = @($view.Frame.Text)
while ($view.Agent) { Update-WdConversationControl $view 'A' }
while ($view.Kind) { Update-WdConversationControl $view 'T' }
Show-WdConversationFrame $view
$all = @($view.Frame.Text)
$view.Agent = 'codex-lead-1'
$view.Kind = 'message'
function Get-WdConversationGeometry { throw 'simulate loss of console' }
$global:printed.Clear()
Show-WdConversationFrame $view
@{filtered=$filtered; tools=$tools; finding=$finding; all=$all; ring=$ring;
    clipped=$clipped; fallback=@($global:printed.ToArray());
    rows=$view.Counts.rows; visible=$view.Counts.visible; suppressed=$view.Counts.filter} | ConvertTo-Json -Compress
""")
    messages = [row["message"].replace("\x1b[31m", "") for row in rows]

    def shown(frame):
        return [message for line in report[frame] for message in messages if message in line]

    assert shown("filtered") == [messages[i] for i in (0, 2, 3, 7)]
    assert shown("clipped") == shown("fallback") == shown("filtered")
    assert all(len(line) == 79 for line in report["clipped"])
    assert shown("tools") == [messages[i] for i in (1, 2, 3, 7)]
    assert shown("finding") == [messages[i] for i in (2, 3, 7)]
    assert shown("all") == messages
    assert "payload-sentinel" not in report["ring"]
    assert all("\x1b" not in str(value) for row in json.loads(report["ring"]) for value in row.values())
    assert (report["rows"], report["visible"], report["suppressed"]) == (8, 4, 4)
    plain = run_view(runtime, extra="-PlainText -AgentFilter codex-lead-1 -TypeFilter message")
    assert [message for row in plain for message in messages if message in row["text"]] == shown("filtered")
    assert [row["color"] for row in plain if "[OBJ]" in row["text"]] == ["Red"] * 3


def test_failed_reviewer_decisions_stay_visible_under_both_filters(runtime):
    rows = [
        event("first failure", agent="claude-rco-1", type="decision", status="rco_fail"),
        event("second failure", agent="claude-rco-2", type="decision", status="review_failed"),
        event("ordinary discussion", agent="claude-rco-1", type="message", status="rco_fail"),
        event("worker failure", agent="codex-tools-1", type="decision", status="review_failed"),
        event("near match", agent="claude-rco-1", type="decision", status="rco_failure"),
    ]
    write_rows(runtime, rows)
    output = run_view(runtime, extra="-PlainText -AgentFilter codex-lead-1 -TypeFilter message")
    shown = [(row["message"], line["color"], "[OBJ]" in line["text"])
             for line in output for row in rows if row["message"] in line["text"]]
    assert shown == [("first failure", "Red", True), ("second failure", "Red", True)]


def test_ten_recent_objections_survive_ordinary_traffic_within_ring_bound(runtime):
    report = run_view_functions(runtime, r"""
$view = New-WdConversationView
$view.Interactive = $true
foreach ($i in 1..13) {
    $event = [pscustomobject]@{agent='claude-rco-1'; type='finding'; status='info'; message="objection $i"}
    $line = Format-WdConversationEvent $event
    Add-WdConversationEntry $view $line -Objection:$line.AlwaysVisible
}
foreach ($i in 1..205) { Add-WdConversationLine $view "ordinary $i" }
@{count=$view.Entries.Count; entries=@($view.Entries.Text)} | ConvertTo-Json -Compress
""")
    assert report["count"] == 200
    assert [line.split("objection ")[-1] for line in report["entries"][:10]] == [str(i) for i in range(4, 14)]
    assert report["entries"][10:] == [f"ordinary {i}" for i in range(16, 206)]


def test_cell_renderer_obeys_host_cell_width_and_marks_clipping(runtime):
    report = run_view_functions(runtime, r"""
$results = [Collections.Generic.List[object]]::new()
$wide = [string][char]0x754C + 'abc'
$combined = 'e' + [string][char]0x0301 + 'abc'
foreach ($text in @('abcdef', 'cat', $wide, $combined)) {
    foreach ($width in @(0, 1, 2, 5)) {
        $rendered = ConvertTo-WdConversationCellText $text $width
        $results.Add(@{width=$width; rendered=$rendered; cells=$Host.UI.RawUI.LengthInBufferCells($rendered)})
    }
}
@{samples=@($results.ToArray()); clipped=(ConvertTo-WdConversationCellText 'abcdef' 3);
    padded=(ConvertTo-WdConversationCellText 'cat' 5)} | ConvertTo-Json -Depth 5 -Compress
""")
    assert report["clipped"] == "ab>"
    assert report["padded"] == "cat  "
    assert all(sample["cells"] <= sample["width"] for sample in report["samples"])
    assert all(sample["rendered"] == "" for sample in report["samples"] if sample["width"] == 0)


def test_unavailable_dashboard_falls_back_once_without_losing_buffered_text(runtime):
    report = run_view_functions(runtime, r"""
$global:printed = [Collections.Generic.List[string]]::new()
function Write-Host { param($Object, $ForegroundColor) $global:printed.Add([string]$Object) }
function Write-WdConversationScreenLine { param($Y, $Text, $Color, $Width) throw 'ordinary unavailable console' }
$view = New-WdConversationView
$view.Interactive = $true
$view.Controls = $true
$view.Paused = $true
Add-WdConversationLine $view 'first buffered discussion' 'Cyan'
Add-WdConversationLine $view 'second buffered discussion' 'Green'
Show-WdConversationFrame $view
Show-WdConversationFrame $view
@{printed=@($global:printed.ToArray()); interactive=$view.Interactive; controls=$view.Controls;
    paused=$view.Paused; remaining=$view.Entries.Count} | ConvertTo-Json -Depth 4 -Compress
""")
    assert report["printed"].count("first buffered discussion") == 1
    assert report["printed"].count("second buffered discussion") == 1
    assert sum("Interactive display unavailable" in text for text in report["printed"]) == 1
    assert report["interactive"] is report["controls"] is report["paused"] is False
    assert report["remaining"] == 0


def test_compact_dashboard_text_retains_message_and_warning_badges_without_line_breaks(runtime):
    report = run_view_functions(runtime, r"""
$event = [pscustomobject]@{ts_utc='2026-09-13T12:00:00Z'; agent='codex-tools-1'; type='message'; status='warn';
    to='codex-lead-1'; task_id='ordinary-review'; message=("first line`nsecond line`t" + ('x' * 1300))}
Format-WdConversationEvent $event | ConvertTo-Json -Compress
""")
    assert report["Color"] == "Yellow"
    assert "[codex-tools-1]" in report["Text"]
    assert "[to:codex-lead-1]" in report["Text"] and "[task:ordinary-review]" in report["Text"]
    assert "[TOOLS]" in report["Text"]
    assert "[CX TOOLS] [WARN] -> CX LEAD #ordinary-review" in report["ScreenText"]
    for text in [report["Text"], report["ScreenText"]]:
        assert "[WARN]" in text and "[message/warn]" in text
        assert "first line second line " in text
        assert "[truncated]" in text
        assert "\n" not in text and "\t" not in text
    assert len(report["ScreenText"]) < len(report["Text"])


def test_compact_rows_show_routing_and_lane_roles_at_80_columns_without_color(runtime):
    rows = run_view_functions(runtime, r"""
$events = @(
    @{ts_utc='2026-09-13T12:00:00.1234567Z'; agent='claude-rco-2'; type='decision'; status='rco_fail';
      to='codex-lead-1'; task_id='operator/filters'; message='request changes'}
    @{ts_utc='2026-09-13T12:01:00Z'; agent='gemini-build-1'; type='message'; status='done';
      to='fable-5,codex-tools-1'; task_id='operator/handoff'; message='smoke passed'}
    @{ts_utc='2026-09-13T12:02:00Z'; agent='grok-build-1'; type='message'; status='done';
      task_id='operator/upstream-long-compact-review'; message='fixture ready'}
)
$rows = @(foreach ($event in $events) {
    $formatted = Format-WdConversationEvent ([pscustomobject]$event)
    $rendered = ConvertTo-WdConversationCellText $formatted.ScreenText 79
    @{text=$rendered.TrimEnd(); cells=$Host.UI.RawUI.LengthInBufferCells($rendered)}
})
ConvertTo-Json -InputObject $rows -Compress
""")
    assert [row["cells"] for row in rows] == [79, 79, 79]
    assert [row["text"] for row in rows] == [
        "12:00Z [CL RCO2] [OBJ] -> CX LEAD #filters [decision/rco_fail] request changes",
        "12:01Z <GE GEMINI> -> CL FABLE+1 #handoff [message/done] smoke passed",
        "12:02Z <GR GROKB> #~compact-review [message/done] fixture ready",
    ]


def test_compact_rows_distinguish_unregistered_senders_and_recipients(runtime):
    rows = run_view_functions(runtime, r"""
$pairs = @(
    @{sender='fable-4'; recipient='fable-5'}
    @{sender='fable-5'; recipient='fable-4'}
    @{sender='codex-tools-2'; recipient='codex-tools-1'}
    @{sender='codex-tools-1'; recipient='codex-tools-2'}
)
$rows = @(foreach ($pair in $pairs) {
    $event = [pscustomobject]@{ts_utc='2026-09-13T12:00:00Z'; agent=$pair.sender; to=$pair.recipient;
        type='message'; status='done'; message='reply'}
    $formatted = Format-WdConversationEvent $event
    (ConvertTo-WdConversationCellText $formatted.ScreenText 79).TrimEnd()
})
ConvertTo-Json -InputObject $rows -Compress
""")
    assert rows == [
        "12:00Z <fable-4> -> CL FABLE [message/done] reply",
        "12:00Z [CL FABLE] -> <fable-4> [message/done] reply",
        "12:00Z <codex-tools-2> -> CX TOOLS [message/done] reply",
        "12:00Z [CX TOOLS] -> <codex-tools-2> [message/done] reply",
    ]


def test_dashboard_geometry_offsets_and_resizes_redraw_without_idle_repaints(runtime):
    report = run_view_functions(runtime, r"""
$global:geometry = [pscustomobject]@{Width=79; Height=10; Left=20; Top=0}
$global:writes = [Collections.Generic.List[object]]::new()
$global:notices = [Collections.Generic.List[string]]::new()
function Get-WdConversationGeometry { return $global:geometry }
function Write-WdConversationScreenLine {
    param($X, $Y, $Text, $Color, $Width)
    $global:writes.Add(@{x=$X; y=$Y; text=$Text; color=$Color; width=$Width})
}
function Write-Host { param($Object, $ForegroundColor) $global:notices.Add([string]$Object) }
$view = New-WdConversationView
$view.Interactive = $true
$view.Controls = $true
Add-WdConversationLine $view 'ordinary visible discussion' 'Green'
Show-WdConversationFrame $view
$first = @($global:writes.ToArray())
$global:writes.Clear()
Show-WdConversationFrame $view
$idleWrites = $global:writes.Count
$global:geometry.Left = 30
Show-WdConversationFrame $view
$scrolled = @($global:writes.ToArray())
$global:writes.Clear()
$global:geometry.Width = 59
$global:geometry.Height = 8
$global:geometry.Top = 3
Show-WdConversationFrame $view
$resized = @($global:writes.ToArray())
$global:writes.Clear()
Show-WdConversationFrame $view
@{first=$first; idle_writes=$idleWrites; scrolled=$scrolled; resized=$resized;
    resized_idle_writes=$global:writes.Count; interactive=$view.Interactive;
    notices=@($global:notices.ToArray())} | ConvertTo-Json -Depth 6 -Compress
""")
    assert report["interactive"] is True, report["notices"]
    assert len(report["first"]) == 10
    assert all(line["x"] == 20 and line["width"] == 79 for line in report["first"])
    assert [line["y"] for line in report["first"]] == list(range(10))
    assert report["idle_writes"] == 0
    assert len(report["scrolled"]) == 10
    assert all(line["x"] == 30 and line["width"] == 79 for line in report["scrolled"])
    assert [line["text"] for line in report["scrolled"]] == [line["text"] for line in report["first"]]
    assert len(report["resized"]) == 8
    assert all(line["x"] == 30 and line["width"] == 59 for line in report["resized"])
    assert [line["y"] for line in report["resized"]] == list(range(3, 11))
    assert report["resized_idle_writes"] == 0
    assert report["notices"] == []


HEAD_A = "2a30233282a95688a330b5dc192edfb67a58d4ae"
HEAD_B = "38ef1f63aaaabbbbccccddddeeeeffff00001111"
IDENTITIES = json.loads((ROOT / "configs/bridge_identity_registry.json").read_text(encoding="utf-8"))["identities"]


def decision(agent, status, ts, payload, kind="decision", task="fable-5/ordinary-pr", uuid=None):
    return event("reviewer decision", agent=agent, type=kind, status=status, ts_utc=ts, task_id=task,
                 agent_uuid=IDENTITIES.get(agent, "") if uuid is None else uuid, payload=payload)


A = {"class": "a"}


def strip(output):
    return [item["text"] for item in output
            if item["text"].startswith(("FOR YOU", "OBJECTION", "#", "+", "maybe merged"))]


def test_for_you_lists_a_head_only_with_both_verified_reviewer_passes(runtime):
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:31:34Z",
                 dict(pr=2228, head=HEAD_A, ci="6/6 green", evidence="C:\\private\\review.json", **A)),
        decision("codex-lead-1", "build_consensus_pass", "2026-12-02T10:31:50Z",
                 dict(pr_number=2228, head_sha=HEAD_A)),
        decision("claude-rco-2", "rco_pass", "2026-12-02T10:32:28Z", dict(pr=2228, exact_head=HEAD_A, **A)),
    ])
    output = run_view(runtime, extra="-PlainText")
    assert strip(output) == [
        "FOR YOU 1 | from decision rows only",
        "#2228 @2a302332 | RCO1 pass 10:31Z RCO2 pass 10:32Z | LEAD build 10:31Z TOOLS no build row"
        " | CI reported 6/6 green by RCO1 10:31Z | RCO passes 2/2 class a",
    ]
    colors = [item["color"] for item in output if item["text"].startswith(("FOR YOU", "#"))]
    assert colors == ["Yellow", "White"]
    assert not any("private" in item["text"] for item in output if item["text"].startswith("#"))


def test_one_pass_an_older_head_or_an_unproven_identity_never_reaches_for_you(runtime):
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:00:00Z", dict(pr=2228, head=HEAD_B)),
        decision("claude-rco-2", "rco_pass", "2026-12-02T10:30:00Z", dict(pr=2228, head=HEAD_A)),
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:30:30Z", dict(pr=2228, head=HEAD_B)),
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:31:00Z", dict(pr=2228, head=HEAD_A),
                 uuid="00000000-0000-0000-0000-000000000000"),
        decision("Claude-RCO-1", "rco_pass", "2026-12-02T10:31:10Z", dict(pr=2228, head=HEAD_A)),
        decision("codex-lead-1", "rco_pass", "2026-12-02T10:32:00Z", dict(pr=2228, head=HEAD_A)),
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:33:00Z", dict(pr=2229)),
        event("PR 2230 rco_pass at " + HEAD_A + " by claude-rco-1", agent="claude-rco-1"),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 0 | unverified rows 1 | from decision rows only"]


def test_class_b_with_a_pass_is_lane_owned_not_counted_and_a_newer_head_drops_old_passes(runtime):
    path = write_rows(runtime, [
        decision("claude-rco-2", "rco_pass", "2026-12-02T09:00:00Z", dict(pr=2224, head=HEAD_B, **{"class": "b"})),
    ])
    output = run_view(runtime, extra="-PlainText")
    assert strip(output) == ["FOR YOU 0 | lane-owned: #2224 | from decision rows only"]
    assert [item["color"] for item in output if item["text"].startswith("FOR YOU")] == ["DarkGray"]
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(decision(
        "fable-5", "requested", "2026-12-02T09:10:00Z", dict(pr=2224, head=HEAD_A), kind="message")) + "\n",
        encoding="utf-8")
    assert strip(run_view(runtime, extra="-PlainText")) == []


def test_an_objection_outranks_a_pass_shows_under_any_filter_and_clears_only_by_its_reviewer(runtime):
    path = write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T11:00:00Z", dict(pr=2231, head=HEAD_A, **A)),
        decision("claude-rco-2", "changes_requested", "2026-12-02T11:05:00Z",
                 dict(pr_number=2231, head_sha=HEAD_A)),
        decision("claude-rco-1", "rco_pass", "2026-12-02T11:06:00Z", dict(pr=2231, head=HEAD_A)),
        decision("claude-rco-1", "changes_requested", "2026-12-02T11:07:00Z", dict(pr=2299),
                 uuid="00000000-0000-0000-0000-000000000000"),
    ])
    output = run_view(runtime, extra="-PlainText -AgentFilter codex-tools-1 -TypeFilter test")
    assert strip(output) == [
        "FOR YOU 0 | open objections 2 | from decision rows only",
        "OBJECTION #2231 RCO2 decision/changes_requested at 2a302332 11:05Z",
        "OBJECTION #2299 RCO1 decision/changes_requested at ? 11:07Z identity unverified",
    ]
    assert {item["color"] for item in output if item["text"].startswith(("FOR YOU", "OBJECTION"))} == {"Red"}
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(decision(
        "claude-rco-2", "rco_pass", "2026-12-02T11:20:00Z", dict(pr=2231, head=HEAD_A, **A))) + "\n", encoding="utf-8")
    assert strip(run_view(runtime, extra="-PlainText"))[:2] == [
        "FOR YOU 1 | open objections 1 | historical objections 1 | from decision rows only",
        "OBJECTION #2299 RCO1 decision/changes_requested at ? 11:07Z identity unverified",
    ]


def test_a_task_joined_objection_and_a_merge_commit_from_a_verified_lane_clear_the_pr(runtime):
    path = write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T12:00:00Z", dict(pr=2232, head=HEAD_A),
                 task="fable-5/monitor-strip"),
        decision("claude-rco-2", "finding", "2026-12-02T12:01:00Z", dict(), kind="finding",
                 task="fable-5/monitor-strip"),
    ])
    assert strip(run_view(runtime, extra="-PlainText"))[1] == "OBJECTION #2232 RCO2 finding/finding at ? 12:01Z"
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(decision(
        "fable-5", "info", "2026-12-02T12:30:00Z", dict(pr=2232, merge_commit=HEAD_B), kind="message",
        uuid="00000000-0000-0000-0000-000000000000")) + "\n", encoding="utf-8")
    assert strip(run_view(runtime, extra="-PlainText"))[1].startswith("OBJECTION #2232")
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(decision(
        "fable-5", "info", "2026-12-02T12:31:00Z", dict(pr=2232, merge_commit=HEAD_B), kind="message")) + "\n",
        encoding="utf-8")
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 0 | historical objections 1 | unverified rows 1 | from decision rows only"]


def test_a_complete_pr_with_no_row_for_twelve_bridge_hours_folds_to_maybe_merged(runtime):
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-01T08:00:00Z", dict(pr=2226, head=HEAD_A, **A)),
        decision("claude-rco-2", "rco_pass", "2026-12-01T08:05:00Z", dict(pr=2226, head=HEAD_A, **A)),
        decision("claude-rco-1", "rco_pass", "2026-12-01T21:00:00Z", dict(pr=2227, head=HEAD_B, **A)),
        decision("claude-rco-2", "rco_pass", "2026-12-01T21:05:00Z", dict(pr=2227, head=HEAD_B, **A)),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 1 | maybe merged 1 | from decision rows only",
        "#2227 @38ef1f63 | RCO1 pass 21:00Z RCO2 pass 21:05Z | LEAD no build row TOOLS no build row | CI ? | RCO passes 2/2 class a",
        "maybe merged: #2226 (passes complete, no row on them for 12h or more)",
    ]


def test_objections_are_never_evicted_by_newer_prs_and_tasks_stay_bounded(runtime):
    report = run_view_functions(runtime, r"""
$registry = Get-WdConversationIdentityRegistry
$tracker = New-WdConversationForYou $registry
$row = { param($agent, $status, $pr, $task) [pscustomobject]@{ agent=$agent; type='decision'; status=$status;
    ts_utc='2026-12-02T10:00:00Z'; task_id=$task; agent_uuid=$registry[$agent];
    payload=[pscustomobject]@{ pr=$pr; head='HEAD' } } }
Update-WdConversationForYou $tracker (& $row 'claude-rco-2' 'changes_requested' 1000 'task-old')
for ($i = 1; $i -le 80; $i++) { Update-WdConversationForYou $tracker (& $row 'claude-rco-1' 'rco_pass' (2000 + $i) ('task-' + $i)) }
@{items=$tracker.Items.Count; kept=$tracker.Items.Contains('1000'); tasks=$tracker.Tasks.Count;
  lines=@(Get-WdConversationForYouLines $tracker | ForEach-Object { $_.Text })} | ConvertTo-Json -Depth 4 -Compress
""".replace("HEAD", HEAD_A))
    assert report["kept"] is True and report["items"] == 8 and report["tasks"] == 64
    assert "OBJECTION #1000 RCO2 decision/changes_requested at 2a302332 10:00Z" in report["lines"]


def test_for_you_frame_lines_carry_ages_stay_above_the_stream_and_strip_escapes(runtime):
    report = run_view_functions(runtime, r"""
$registry = Get-WdConversationIdentityRegistry
$tracker = New-WdConversationForYou $registry
$pass = { param($agent, $ts, $ci) [pscustomobject]@{ agent=$agent; type='decision'; status='rco_pass'; ts_utc=$ts;
    task_id='t'; agent_uuid=$registry[$agent]; payload=[pscustomobject]@{ pr=2228; head='HEAD'; ci=$ci; class='a' } } }
Update-WdConversationForYou $tracker (& $pass 'claude-rco-1' '2026-12-02T10:31:00Z' ([string][char]27 + '[31m6/6 green'))
Update-WdConversationForYou $tracker (& $pass 'claude-rco-2' '2026-12-02T10:32:00Z' '')
$now = [DateTime]::new(2026, 12, 2, 12, 47, 0, [DateTimeKind]::Utc)
$lines = Get-WdConversationForYouLines $tracker $now
$global:writes = [Collections.Generic.List[object]]::new()
function Get-WdConversationGeometry { [pscustomobject]@{Width=79; Height=10; Left=0; Top=0} }
function Write-WdConversationScreenLine { param($X, $Y, $Text, $Color, $Width) $global:writes.Add(@{y=$Y; text=$Text}) }
$view = New-WdConversationView
$view.Interactive = $true
$view.ForYou = $tracker
Add-WdConversationLine $view 'ordinary visible discussion' 'Green'
Show-WdConversationFrame $view
$missing = New-WdConversationForYou $null
Update-WdConversationForYou $missing (& $pass 'claude-rco-1' '2026-12-02T10:31:00Z' '')
@{lines=@($lines | ForEach-Object { $_.Text }); frame=@($global:writes.ToArray());
  missing=@(Get-WdConversationForYouLines $missing | ForEach-Object { $_.Text })} | ConvertTo-Json -Depth 4 -Compress
""".replace("HEAD", HEAD_A))
    assert report["lines"] == [
        "FOR YOU 1 | oldest 2h15m | from decision rows only",
        "#2228 @2a302332 | RCO1 pass 10:31Z RCO2 pass 10:32Z | LEAD no build row TOOLS no build row"
        " | CI reported 6/6 green by RCO1 10:31Z | RCO passes 2/2 class a",
    ]
    texts = [row["text"] for row in sorted(report["frame"], key=lambda line: line["y"])]
    assert texts[4].startswith("FOR YOU 1 | oldest ") and texts[5].startswith("#2228 @2a302332")
    assert texts.index("ordinary visible discussion") > 5
    assert report["missing"] == [
        "FOR YOU ? | identity registry unavailable, no pass counted | unverified rows 1 | from decision rows only"]


def test_every_objection_status_of_the_stream_blocks_in_the_strip_too(runtime):
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T11:00:00Z", dict(pr=2240, head=HEAD_A)),
        decision("claude-rco-2", "rco_pass", "2026-12-02T11:01:00Z", dict(pr=2240, head=HEAD_A)),
        decision("claude-rco-2", "RCO_FAIL", "2026-12-02T11:02:00Z", dict(pr=2240, head=HEAD_A)),
        decision("claude-rco-1", "review_failed", "2026-12-02T11:03:00Z", dict(pr=2241, head=HEAD_B)),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 0 | open objections 2 | from decision rows only",
        "OBJECTION #2240 RCO2 decision/RCO_FAIL at 2a302332 11:02Z",
        "OBJECTION #2241 RCO1 decision/review_failed at 38ef1f63 11:03Z",
    ]


def test_a_backup_reviewer_objection_blocks_ready_and_its_pass_only_retires_it(runtime):
    # Lead early read of PR 2229 at aa11b910: the stream marks a registry-matched claude-rco-3
    # objection [OBJ], so the strip must not list that head as ready.
    rows = [
        decision("claude-rco-1", "rco_pass", "2026-12-02T11:00:00Z", dict(pr=2242, head=HEAD_A, **A)),
        decision("claude-rco-2", "rco_pass", "2026-12-02T11:01:00Z", dict(pr=2242, head=HEAD_A, **A)),
        decision("claude-rco-3", "open", "2026-12-02T11:02:00Z", dict(pr=2242, head=HEAD_A), kind="finding"),
    ]
    write_rows(runtime, rows)
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 0 | open objections 1 | from decision rows only",
        "OBJECTION #2242 RCO3 finding/open at 2a302332 11:02Z",
    ]
    # Its own pass retires the objection, but fills no pass slot: still RCO1 and RCO2 only.
    write_rows(runtime, rows + [
        decision("claude-rco-3", "rco_pass", "2026-12-02T11:05:00Z", dict(pr=2242, head=HEAD_A))])
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 1 | historical objections 1 | from decision rows only",
        "#2242 @2a302332 | RCO1 pass 11:00Z RCO2 pass 11:01Z | LEAD no build row TOOLS no build row"
        " | CI ? | RCO passes 2/2 class a",
    ]
    # A backup pass alone never makes a head ready: the strip stays at its empty state, which
    # plain mode never prints, since it prints the strip only when it changes.
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T11:00:00Z", dict(pr=2243, head=HEAD_B)),
        decision("claude-rco-3", "rco_pass", "2026-12-02T11:01:00Z", dict(pr=2243, head=HEAD_B)),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == []


def referral(agent, ts, pr, head, flag=True, status="operator_decision_required", **more):
    return decision(agent, status, ts, dict(pr=pr, head=head, operator_decision_required=flag, **more))


def test_two_passes_without_one_stated_class_are_named_never_counted_and_never_hidden(runtime):
    # 40 of the 64 newest live pass rows on 12-04 stated no class: such a head may be his.
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:00:00Z", dict(pr=2235, head=HEAD_A)),
        decision("claude-rco-2", "rco_pass", "2026-12-02T10:01:00Z", dict(pr=2235, head=HEAD_A)),
        # Two reviewers state different classes at one head: unresolved, not a guess.
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:02:00Z", dict(pr=2236, head=HEAD_B, **A)),
        decision("claude-rco-2", "rco_pass", "2026-12-02T10:03:00Z", dict(pr=2236, head=HEAD_B, **{"class": "b"})),
        # A class that is not exactly a or b is no class.
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:04:00Z", dict(pr=2237, head=HEAD_A, **{"class": "A"})),
        decision("claude-rco-2", "rco_pass", "2026-12-02T10:05:00Z",
                 dict(pr=2237, head=HEAD_A, **{"class": "allowlist by charter check"})),
        # One pass without a class stays out, as before.
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:06:00Z", dict(pr=2238, head=HEAD_A)),
    ])
    output = run_view(runtime, extra="-PlainText")
    assert strip(output) == [
        "FOR YOU 0 | classification needed: #2235@2a302332 #2236@38ef1f63 #2237@2a302332"
        " | from decision rows only"]
    assert [item["color"] for item in output if item["text"].startswith("FOR YOU")] == ["Yellow"]


def test_one_reviewer_stating_the_class_is_enough_and_its_later_row_corrects_it(runtime):
    path = write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:00:00Z", dict(pr=2244, head=HEAD_A, **{"class": "b"})),
        decision("claude-rco-2", "rco_pass", "2026-12-02T10:01:00Z", dict(pr=2244, head=HEAD_A)),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 0 | lane-owned: #2244 | from decision rows only"]
    # The same reviewer corrects its own class at the same head; a pass row without a class
    # afterwards keeps the corrected one.
    path.write_text(path.read_text(encoding="utf-8") + "".join(json.dumps(row) + "\n" for row in [
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:02:00Z", dict(pr=2244, head=HEAD_A, **A)),
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:03:00Z", dict(pr=2244, head=HEAD_A)),
    ]), encoding="utf-8")
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 1 | from decision rows only",
        "#2244 @2a302332 | RCO1 pass 10:03Z RCO2 pass 10:01Z | LEAD no build row TOOLS no build row"
        " | CI ? | RCO passes 2/2 class a",
    ]


def test_a_new_head_drops_the_class_of_the_old_head(runtime):
    # At 927d7dac a new head reset passes, build votes and CI but kept the class.
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T09:00:00Z", dict(pr=2245, head=HEAD_B, **{"class": "b"})),
        decision("claude-rco-1", "rco_pass", "2026-12-02T09:30:00Z", dict(pr=2245, head=HEAD_A)),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == []
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T09:00:00Z", dict(pr=2245, head=HEAD_B, **A)),
        decision("claude-rco-2", "rco_pass", "2026-12-02T09:01:00Z", dict(pr=2245, head=HEAD_B, **A)),
        decision("claude-rco-1", "rco_pass", "2026-12-02T09:30:00Z", dict(pr=2245, head=HEAD_A)),
        decision("claude-rco-2", "rco_pass", "2026-12-02T09:31:00Z", dict(pr=2245, head=HEAD_A)),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 0 | classification needed: #2245@2a302332 | from decision rows only"]


def test_a_referral_from_lead_or_tools_counts_once_without_any_pass_and_says_decision_needed(runtime):
    # PR 2235 on 12-04: the gate refused the consensus merge; the decision is the operator's.
    write_rows(runtime, [
        referral("codex-lead-1", "2026-12-02T10:00:00Z", 2235, HEAD_A, reason="receipt preflight refused"),
        referral("codex-tools-1", "2026-12-02T10:05:00Z", 2235, HEAD_A),
    ])
    output = run_view(runtime, extra="-PlainText")
    assert strip(output) == [
        "FOR YOU 1 | from decision rows only",
        "#2235 @2a302332 | RCO1 ? RCO2 ? | LEAD no build row TOOLS no build row | CI ?"
        " | decision needed: receipt preflight refused, referred by LEAD 10:00Z",
    ]
    assert [item["color"] for item in output if item["text"].startswith(("FOR YOU", "#"))] == ["Yellow", "White"]
    assert not any("approv" in item["text"].lower() or "ready" in item["text"].lower()
                   for item in output if item["text"].startswith(("FOR YOU", "#")))


def test_a_referral_outranks_class_b_and_is_counted_once(runtime):
    write_rows(runtime, [
        decision("claude-rco-1", "rco_pass", "2026-12-02T10:00:00Z", dict(pr=2246, head=HEAD_A, **{"class": "b"})),
        referral("codex-tools-1", "2026-12-02T10:05:00Z", 2246, HEAD_A),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 1 | from decision rows only",
        "#2246 @2a302332 | RCO1 pass 10:00Z RCO2 ? | LEAD no build row TOOLS no build row | CI ?"
        " | decision needed, referred by TOOLS 10:05Z",
    ]


def test_only_a_verified_lead_or_tools_row_with_a_real_boolean_status_and_head_refers(runtime):
    write_rows(runtime, [
        referral("fable-5", "2026-12-02T10:00:00Z", 2250, HEAD_A),
        referral("claude-rco-1", "2026-12-02T10:01:00Z", 2251, HEAD_A),
        referral("codex-lead-1", "2026-12-02T10:02:00Z", 2252, HEAD_A, flag="true"),
        referral("codex-lead-1", "2026-12-02T10:03:00Z", 2253, HEAD_A, flag=1),
        referral("codex-lead-1", "2026-12-02T10:04:00Z", 2254, HEAD_A, status="accepted"),
        decision("codex-lead-1", "operator_decision_required", "2026-12-02T10:05:00Z",
                 dict(pr=2255, operator_decision_required=True)),
        decision("codex-lead-1", "operator_decision_required", "2026-12-02T10:06:00Z",
                 dict(pr=2256, head=HEAD_A, operator_decision_required=True), kind="message"),
        decision("codex-lead-1", "operator_decision_required", "2026-12-02T10:07:00Z",
                 dict(pr=2257, head=HEAD_A, result=dict(operator_decision_required=True))),
        event("PR 2258 operator_decision_required true at " + HEAD_A, agent="codex-lead-1"),
        decision("codex-lead-1", "operator_decision_required", "2026-12-02T10:08:00Z",
                 dict(pr=2259, head=HEAD_A, operator_decision_required=True),
                 uuid="00000000-0000-0000-0000-000000000000"),
    ])
    assert strip(run_view(runtime, extra="-PlainText")) == [
        "FOR YOU 0 | unverified rows 1 | from decision rows only"]


def test_a_referral_ends_by_its_own_writer_a_new_head_or_a_merge_and_old_heads_never_refer(runtime):
    rows = [
        decision("claude-rco-1", "rco_pass", "2026-12-02T09:00:00Z", dict(pr=2260, head=HEAD_B)),
        decision("fable-5", "requested", "2026-12-02T09:30:00Z", dict(pr=2260, head=HEAD_A), kind="message"),
        # A late referral about the older head neither refers nor moves the head back.
        referral("codex-lead-1", "2026-12-02T09:40:00Z", 2260, HEAD_B),
    ]
    path = write_rows(runtime, rows)
    assert strip(run_view(runtime, extra="-PlainText")) == []

    def add(*more):
        path.write_text(path.read_text(encoding="utf-8") + "".join(json.dumps(row) + "\n" for row in more),
                        encoding="utf-8")
        return strip(run_view(runtime, extra="-PlainText"))

    assert add(referral("codex-lead-1", "2026-12-02T10:00:00Z", 2260, HEAD_A))[0] == (
        "FOR YOU 1 | from decision rows only")
    # Tools cannot take back Lead's referral; Lead can.
    assert add(referral("codex-tools-1", "2026-12-02T10:10:00Z", 2260, HEAD_A, flag=False))[0].startswith("FOR YOU 1")
    # (Plain mode prints the strip only when it differs from its empty state.)
    assert add(referral("codex-lead-1", "2026-12-02T10:20:00Z", 2260, HEAD_A, flag=False)) == []
    # Referred again, then a merge commit named by a verified lane clears the PR.
    assert add(referral("codex-lead-1", "2026-12-02T10:30:00Z", 2260, HEAD_A))[0].startswith("FOR YOU 1")
    assert add(decision("fable-5", "info", "2026-12-02T10:40:00Z", dict(pr=2260, merge_commit=HEAD_B),
                        kind="message")) == []


def test_a_referral_is_dropped_by_a_new_head_but_not_by_twelve_quiet_hours_or_newer_prs(runtime):
    path = write_rows(runtime, [
        referral("codex-lead-1", "2026-12-01T08:00:00Z", 2261, HEAD_B),
        decision("claude-rco-1", "rco_pass", "2026-12-02T09:00:00Z", dict(pr=2262, head=HEAD_A)),
    ])
    assert strip(run_view(runtime, extra="-PlainText"))[:2] == [
        "FOR YOU 1 | from decision rows only",
        "#2261 @38ef1f63 | RCO1 ? RCO2 ? | LEAD no build row TOOLS no build row | CI ?"
        " | decision needed, referred by LEAD 08:00Z",
    ]
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(decision(
        "fable-5", "requested", "2026-12-02T09:10:00Z", dict(pr=2261, head=HEAD_A), kind="message")) + "\n",
        encoding="utf-8")
    assert strip(run_view(runtime, extra="-PlainText")) == []
    report = run_view_functions(runtime, r"""
$registry = Get-WdConversationIdentityRegistry
$tracker = New-WdConversationForYou $registry
$row = { param($agent, $status, $pr, $extra) $payload = [ordered]@{ pr=$pr; head='HEAD' }
    foreach ($key in $extra.Keys) { $payload[$key] = $extra[$key] }
    [pscustomobject]@{ agent=$agent; type='decision'; status=$status; ts_utc='2026-12-02T10:00:00Z';
        task_id=('task-' + $pr); agent_uuid=$registry[$agent]; payload=[pscustomobject]$payload } }
Update-WdConversationForYou $tracker (& $row 'codex-tools-1' 'operator_decision_required' 1000 @{ operator_decision_required=$true })
for ($i = 1; $i -le 80; $i++) { Update-WdConversationForYou $tracker (& $row 'claude-rco-1' 'rco_pass' (2000 + $i) @{ class='b' }) }
@{items=$tracker.Items.Count; kept=$tracker.Items.Contains('1000');
  lines=@(Get-WdConversationForYouLines $tracker | ForEach-Object { $_.Text })} | ConvertTo-Json -Depth 4 -Compress
""".replace("HEAD", HEAD_A))
    assert report["kept"] is True and report["items"] == 8
    assert report["lines"][0] == (
        "FOR YOU 1 | lane-owned: #2074 #2075 #2076 #2077 +3 more | from decision rows only")
    assert report["lines"][1].endswith("| decision needed, referred by TOOLS 10:00Z")


def test_a_ninth_protected_pr_is_never_the_one_pushed_out_and_the_hard_bound_stays(runtime):
    # Lead build review of PR 2240 at 522071cf: the bound ran before the new row's referral was
    # stored, so the ninth open referral was dropped at once.
    report = run_view_functions(runtime, r"""
$registry = Get-WdConversationIdentityRegistry
$row = { param($agent, $status, $pr, $extra) $payload = [ordered]@{ pr=$pr; head='HEAD' }
    foreach ($key in $extra.Keys) { $payload[$key] = $extra[$key] }
    [pscustomobject]@{ agent=$agent; type='decision'; status=$status; ts_utc='2026-12-02T10:00:00Z';
        task_id=('task-' + $pr); agent_uuid=$registry[$agent]; payload=[pscustomobject]$payload } }
$refer = @{ operator_decision_required=$true }
$nine = New-WdConversationForYou $registry
for ($i = 1; $i -le 9; $i++) { Update-WdConversationForYou $nine (& $row 'codex-lead-1' 'operator_decision_required' (1000 + $i) $refer) }
$mixed = New-WdConversationForYou $registry
for ($i = 1; $i -le 5; $i++) {
    Update-WdConversationForYou $mixed (& $row 'codex-tools-1' 'operator_decision_required' (3000 + $i) $refer)
    Update-WdConversationForYou $mixed (& $row 'claude-rco-2' 'changes_requested' (4000 + $i) @{})
    for ($j = 1; $j -le 4; $j++) { Update-WdConversationForYou $mixed (& $row 'claude-rco-1' 'rco_pass' (5000 + 10 * $i + $j) @{ class='b' }) }
}
$many = New-WdConversationForYou $registry
for ($i = 1; $i -le 70; $i++) { Update-WdConversationForYou $many (& $row 'codex-lead-1' 'operator_decision_required' (6000 + $i) $refer) }
@{nine=$nine.Items.Count; ninth=$nine.Items.Contains('1009'); nine_header=(Get-WdConversationForYouLines $nine)[0].Text;
  mixed=@($mixed.Items.Keys); mixed_header=(Get-WdConversationForYouLines $mixed)[0].Text;
  many=$many.Items.Count; many_first=@($many.Items.Keys)[0]; many_last=$many.Items.Contains('6070')} | ConvertTo-Json -Depth 4 -Compress
""".replace("HEAD", HEAD_A))
    assert report["nine"] == 9 and report["ninth"] is True
    assert report["nine_header"] == "FOR YOU 9 | from decision rows only"
    assert sorted(report["mixed"]) == [str(3000 + i) for i in range(1, 6)] + [str(4000 + i) for i in range(1, 6)]
    assert report["mixed_header"] == "FOR YOU 5 | open objections 5 | from decision rows only"
    assert report["many"] == 64 and report["many_first"] == "6007" and report["many_last"] is True


def colour_cases(shell, script):
    command = (f". {quote(SCRIPT)} -RuntimeRoot {quote(ROOT)} -PlainText\n" + script)
    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", command],
                            cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("shell", SHELLS or [None])
def test_no_colour_is_ever_drawn_on_itself_and_weak_colours_get_a_shade(shell):
    # Operator screen 2026-12-03: the classic Windows PowerShell console has DarkMagenta as its
    # background, and Gemini rows were drawn in DarkMagenta: present, and unreadable.
    used = sorted(set(re.findall(r"Color\s*=\s*'([A-Za-z]+)'", SCRIPT.read_text(encoding="utf-8"))))
    assert {"DarkMagenta", "Magenta", "DarkGray", "Gray", "White", "Red"} <= set(used)
    rows = colour_cases(shell, r"""
$out = foreach ($background in [Enum]::GetNames([ConsoleColor])) {
    foreach ($color in 'USED'.Split(',')) {
        foreach ($shadeHost in $true, $false) {
            $r = Resolve-WdConversationColor -Color $color -Background $background -ShadeHost $shadeHost
            @{ background=$background; color=$color; host=$shadeHost; name=$r.Name; shade=@($r.Shade) -join ',' }
        }
    }
}
ConvertTo-Json @($out) -Compress
""".replace("USED", ",".join(used)))
    assert len(rows) == 16 * len(used) * 2
    names = {"Black", "DarkBlue", "DarkGreen", "DarkCyan", "DarkRed", "DarkMagenta", "DarkYellow", "Gray",
             "DarkGray", "Blue", "Green", "Cyan", "Red", "Magenta", "Yellow", "White"}
    shades = {"DarkMagenta": "165,170,255", "Magenta": "245,130,235"}
    for case in rows:
        assert case["name"] in names and case["name"] != case["background"], case
        # A colour that is not the background keeps its name.
        if case["color"] != case["background"]:
            assert case["name"] == case["color"], case
        # RCO2 on this fix: the shades are light, so a light background keeps the names.
        dark = case["background"] not in ("Gray", "White", "Yellow", "Cyan")
        assert case["shade"] == (shades.get(case["color"], "") if case["host"] and dark else ""), case
    classic = {(c["color"], c["host"]): c for c in rows if c["background"] == "DarkMagenta"}
    assert classic[("DarkMagenta", False)]["name"] == "Gray"
    assert classic[("DarkMagenta", True)]["shade"] == "165,170,255"
    assert [c["name"] for c in rows if c["color"] == c["background"] == "Gray"] == ["Black", "Black"]


@pytest.mark.parametrize("shell", SHELLS or [None])
def test_captured_output_keeps_plain_text_and_the_colour_names(shell):
    # A stream that is not a console gets no colour sequence and no replaced name, whatever
    # console the test was started from.
    out = colour_cases(shell, r"""
function Write-Host { param($Object, $ForegroundColor) $script:seen += @(@{ text=[string]$Object; color=[string]$ForegroundColor }) }
$script:seen = @()
Write-WdConversationHostLine 'gemini row' 'DarkMagenta'
Write-WdConversationHostLine 'rco2 row' 'Magenta'
Write-WdConversationHostLine '' 'Gray'
ConvertTo-Json @{ seen=$script:seen; host=(Test-WdConversationShadeHost) } -Compress -Depth 4
""")
    assert out["host"] is False
    assert out["seen"] == [dict(text="gemini row", color="DarkMagenta"), dict(text="rco2 row", color="Magenta"),
                           dict(text="", color="Gray")]


def test_every_coloured_line_goes_through_the_one_writer():
    source = SCRIPT.read_text(encoding="utf-8")
    assert source.count("Write-Host ") == 1 and "Write-Host $Text -ForegroundColor $resolved.Name" in source
    assert source.count("[Console]::ForegroundColor = [ConsoleColor]$resolved.Name") == 1
    assert "[ConsoleColor]$Color" not in source


# The two palettes a row is drawn on. CLASSIC is the colour table read from the operator's live
# monitor window on 2026-12-03 (Windows PowerShell 5.1 console: background is colour 5, the
# default text is colour 6); TERMINAL is the Windows Terminal default scheme on its black.
PALETTE_NAMES = ["Black", "DarkBlue", "DarkGreen", "DarkCyan", "DarkRed", "DarkMagenta", "DarkYellow", "Gray",
                 "DarkGray", "Blue", "Green", "Cyan", "Red", "Magenta", "Yellow", "White"]
CLASSIC = [(12, 12, 12), (0, 55, 218), (19, 161, 14), (58, 150, 221), (197, 15, 31), (1, 36, 86), (238, 237, 240),
           (204, 204, 204), (118, 118, 118), (59, 120, 255), (22, 198, 12), (97, 214, 214), (231, 72, 86),
           (180, 0, 158), (249, 241, 165), (242, 242, 242)]
TERMINAL = CLASSIC[:5] + [(136, 23, 152), (193, 156, 0)] + CLASSIC[7:]


def contrast(first, second):
    def luminance(rgb):
        parts = [c / 255 for c in rgb]
        parts = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("shell", SHELLS or [None])
def test_every_colour_in_use_is_readable_on_both_measured_backgrounds(shell):
    used = sorted(set(re.findall(r"Color\s*=\s*'([A-Za-z]+)'", SCRIPT.read_text(encoding="utf-8"))))
    shades = colour_cases(shell, "ConvertTo-Json $script:WdConversationShades -Compress")
    assert sorted(shades) == ["DarkMagenta", "Magenta"]
    for palette, background in ((CLASSIC, CLASSIC[5]), (TERMINAL, TERMINAL[0])):
        table = dict(zip(PALETTE_NAMES, palette))
        # Without a shade the two weak colours fail, which is why they have one.
        assert contrast(table["DarkMagenta"], background) < 3 and contrast(table["Magenta"], background) < 3.3
        for name in used:
            drawn = tuple(shades.get(name, table[name]))
            assert contrast(drawn, background) >= 3, (name, drawn, background)
    assert contrast(tuple(shades["DarkMagenta"]), CLASSIC[5]) > 7


def test_one_stray_q_does_not_close_the_window(runtime):
    # Operator 2026-12-03: the monitor window was gone. The viewer ended on one Q and the window
    # closes with it, so Q now only asks and Y closes: within five seconds, in a later turn.
    report = run_view_functions(runtime, r"""
$view = New-WdConversationView
$view.Controls = $true
$out = [ordered]@{}
Update-WdConversationControl $view 'Q'
$out.one = $view.Quit
$out.asked = Test-WdConversationQuitAsked $view.QuitAsked
# A Q that is kept down repeats: it keeps asking and never closes (RCO1, RCO2).
for ($i = 0; $i -lt 40; $i++) { $view.Turn++; Update-WdConversationControl $view 'Q' }
$out.kept_down = $view.Quit
# Y in the same turn as the Q does not close: the question was not drawn yet (Tools).
Update-WdConversationControl $view 'Y'
$out.same_turn = $view.Quit
$out.withdrawn_by_y = ($null -eq $view.QuitAsked)
# Any other key withdraws the question and does its own work; Y alone does nothing.
Update-WdConversationControl $view 'Q'
$view.Turn++
Update-WdConversationControl $view 'L'
$out.withdrawn = ($null -eq $view.QuitAsked)
$view.Turn++
Update-WdConversationControl $view 'Y'
$out.y_alone = $view.Quit
# A question older than five seconds, or dated ahead, is no longer asked.
$view.QuitAsked = [DateTime]::UtcNow.AddSeconds(-6)
$view.Turn++
Update-WdConversationControl $view 'Y'
$out.after_six_seconds = $view.Quit
$view.QuitAsked = [DateTime]::UtcNow.AddSeconds(30)
$view.Turn++
Update-WdConversationControl $view 'Y'
$out.after_future = $view.Quit
Update-WdConversationControl $view 'Q'
$view.Turn++
Update-WdConversationControl $view 'Y'
$out.q_then_y = $view.Quit
$out | ConvertTo-Json -Compress
""")
    assert report == dict(one=False, asked=True, kept_down=False, same_turn=False, withdrawn_by_y=True,
                          withdrawn=True, y_alone=False, after_six_seconds=False, after_future=False,
                          q_then_y=True)
    source = SCRIPT.read_text(encoding="utf-8")
    assert "Y within 5 s CLOSES this window" in source
    assert source.count("$View.Quit = $true") == 1


def test_keys_that_arrive_together_never_close_the_window(runtime):
    # Tools, round 4: with two Q in one input batch the loop closed before any frame was drawn.
    # Each entry is one poll; its characters arrive together in that poll.
    report = run_view_functions(runtime, r"""
function Write-Host { param($Object, $ForegroundColor) }
$global:view = New-WdConversationView
$global:view.Interactive = $false
$global:view.Controls = $true
$global:poll = 0
$global:keyPoll = -1
$global:keys = @('QQQQ', 'QY', 'QYQY', '', 'Q', 'Y', 'P', 'P', 'P', 'P')
$global:pending = [Collections.Generic.Queue[string]]::new()
$global:frames = [Collections.Generic.List[object]]::new()
function New-WdConversationView { return $global:view }
function Get-WdConversationKey {
    if ($global:keyPoll -ne $global:poll) {
        $global:keyPoll = $global:poll
        foreach ($press in ([string]$global:keys[$global:poll]).ToCharArray()) { $global:pending.Enqueue([string]$press) }
    }
    if ($global:pending.Count -eq 0) { return '' }
    return $global:pending.Dequeue()
}
function Start-Sleep { param($Milliseconds) $global:poll++ }
function Read-BridgeEventTail {
    param($Path, $MaxLines, $MaxBytes)
    return [pscustomobject]@{status='OK'; reason='no_rows'; rows=@();
        candidate_cursor=[pscustomobject]@{offset=1; file_identity='ordinary-fixture'; generation=$null}; snapshot_length=1}
}
function Read-BridgeEventDelta {
    param($Path, $Cursor, $MaxRows, $MaxBytes)
    return [pscustomobject]@{status='OK'; reason='no_rows'; rows=@(); candidate_cursor=$Cursor; snapshot_length=1}
}
function Show-WdConversationFrame {
    param($View)
    $global:frames.Add(@{poll=$global:poll; asked=(Test-WdConversationQuitAsked $View.QuitAsked)})
}
Invoke-WdConversationLoop -EventsPath 'unused-ordinary-fixture' -Tail 40 -PollMs 100 -Iterations 10
@{quit=$global:view.Quit; poll=$global:poll; frames=@($global:frames.ToArray())} | ConvertTo-Json -Depth 5 -Compress
""")
    # Polls 0 to 2 hold only keys that arrived together: no close, and a frame is drawn each time.
    # The Q of poll 4 is drawn as a question, and the Y of poll 5 closes.
    assert report["quit"] is True and report["poll"] == 5
    assert [(frame["poll"], frame["asked"]) for frame in report["frames"]] == [
        (0, True), (1, False), (2, False), (3, False), (4, True)]


def test_input_queued_behind_the_quit_question_cannot_answer_it(runtime):
    # Lead, round 5: one batch of 16 Q and a Y, then no input. The turn reads 16 keys, so the Y
    # fell into the next turn and closed the window, although it was queued before the question
    # was drawn. A turn that ends with its key budget used up withdraws the question.
    report = run_view_functions(runtime, r"""
function Write-Host { param($Object, $ForegroundColor) }
$global:view = New-WdConversationView
$global:view.Interactive = $false
$global:view.Controls = $true
$global:poll = 0
$global:keyPoll = -1
$global:keys = @(('Q' * 16 + 'Y'), '', ('P' * 15 + 'QY'), '', ('P' * 16 + 'Q' * 16 + 'Y'), '', '', '', 'Q', 'Y')
$global:pending = [Collections.Generic.Queue[string]]::new()
$global:frames = [Collections.Generic.List[object]]::new()
function New-WdConversationView { return $global:view }
function Get-WdConversationKey {
    if ($global:keyPoll -ne $global:poll) {
        $global:keyPoll = $global:poll
        foreach ($press in ([string]$global:keys[$global:poll]).ToCharArray()) { $global:pending.Enqueue([string]$press) }
    }
    if ($global:pending.Count -eq 0) { return '' }
    return $global:pending.Dequeue()
}
function Start-Sleep { param($Milliseconds) $global:poll++ }
function Read-BridgeEventTail {
    param($Path, $MaxLines, $MaxBytes)
    return [pscustomobject]@{status='OK'; reason='no_rows'; rows=@();
        candidate_cursor=[pscustomobject]@{offset=1; file_identity='ordinary-fixture'; generation=$null}; snapshot_length=1}
}
function Read-BridgeEventDelta {
    param($Path, $Cursor, $MaxRows, $MaxBytes)
    return [pscustomobject]@{status='OK'; reason='no_rows'; rows=@(); candidate_cursor=$Cursor; snapshot_length=1}
}
function Show-WdConversationFrame {
    param($View)
    $global:frames.Add(@{poll=$global:poll; asked=(Test-WdConversationQuitAsked $View.QuitAsked); left=$global:pending.Count})
}
Invoke-WdConversationLoop -EventsPath 'unused-ordinary-fixture' -Tail 40 -PollMs 100 -Iterations 10
@{quit=$global:view.Quit; poll=$global:poll; frames=@($global:frames.ToArray())} | ConvertTo-Json -Depth 5 -Compress
""")
    # Poll 0: 16 Q read, the Y left behind, no question shown. Poll 1: that Y answers nothing.
    # Poll 2: Q as the 16th key with Y behind it. Poll 4: 33 keys over three turns, Q last in
    # the second turn. Only the Q of poll 8, with nothing behind it, is asked, and the Y of
    # poll 9 closes.
    assert report["quit"] is True and report["poll"] == 9
    assert [(frame["poll"], frame["asked"], frame["left"]) for frame in report["frames"]] == [
        (0, False, 1), (1, False, 0), (2, False, 1), (3, False, 0), (4, False, 17), (5, False, 1),
        (6, False, 0), (7, False, 0), (8, True, 0)]


QUIT_CLOCK_FIXTURE = r"""
function Write-Host { param($Object, $ForegroundColor) }
$global:view = New-WdConversationView
$global:view.Interactive = $false
$global:view.Controls = $true
$global:clock = 0
$global:sleeps = [Collections.Generic.List[int]]::new()
$global:reads = [Collections.Generic.List[int]]::new()
$global:frames = [Collections.Generic.List[object]]::new()
$global:pending = [Collections.Generic.Queue[object]]::new()
foreach ($press in @(KEYS)) { $global:pending.Enqueue($press) }
function New-WdConversationView { return $global:view }
function Test-WdConversationKeyWaiting { return $global:pending.Count -gt 0 -and $global:pending.Peek().at -le $global:clock }
function Get-WdConversationKey {
    if (-not (Test-WdConversationKeyWaiting)) { return '' }
    return [string]$global:pending.Dequeue().key
}
# The fixture clock: a sleep moves it on, and the quit question gets older by the same time.
function Start-Sleep {
    param($Milliseconds)
    $global:clock += $Milliseconds
    $global:sleeps.Add([int]$Milliseconds)
    if ($null -ne $global:view.QuitAsked) { $global:view.QuitAsked = $global:view.QuitAsked.AddMilliseconds(-$Milliseconds) }
}
function Read-BridgeEventTail {
    param($Path, $MaxLines, $MaxBytes)
    $global:reads.Add($global:clock)
    return [pscustomobject]@{status='OK'; reason='no_rows'; rows=@();
        candidate_cursor=[pscustomobject]@{offset=1; file_identity='ordinary-fixture'; generation=$null}; snapshot_length=1}
}
function Read-BridgeEventDelta {
    param($Path, $Cursor, $MaxRows, $MaxBytes)
    $global:reads.Add($global:clock)
    return [pscustomobject]@{status='OK'; reason='no_rows'; rows=@(); candidate_cursor=$Cursor; snapshot_length=1}
}
function Show-WdConversationFrame {
    param($View)
    $global:frames.Add(@{at=$global:clock; asked=(Test-WdConversationQuitAsked $View.QuitAsked)})
}
Invoke-WdConversationLoop -EventsPath 'unused-ordinary-fixture' -Tail 40 -PollMs POLL -Iterations TURNS
@{quit=$global:view.Quit; clock=$global:clock; reads=@($global:reads.ToArray()); sleeps=@($global:sleeps.ToArray());
    frames=@($global:frames.ToArray()); left=$global:pending.Count} | ConvertTo-Json -Depth 5 -Compress
"""


def run_quit_clock(runtime, keys, poll, turns):
    presses = ", ".join(f"@{{at={at}; key='{key}'}}" for at, key in keys)
    return run_view_functions(runtime, QUIT_CLOCK_FIXTURE.replace("KEYS", presses).replace("POLL", str(poll))
                              .replace("TURNS", str(turns)))


def test_the_quit_answer_is_taken_in_time_under_a_long_poll_interval(runtime):
    # GitHub review thread and Lead, 2026-12-03: with a poll interval of five seconds or more the
    # next key read came after the five seconds of the question, so Y never closed the window.
    # Q is read at 0 ms and the question drawn; Y is pressed 1.2 s later, under a 6 s interval.
    report = run_quit_clock(runtime, [(0, "Q"), (1200, "Y")], poll=6000, turns=5)
    assert report["quit"] is True and report["clock"] == 1200 and report["left"] == 0
    assert report["sleeps"] == [100] * 12
    # The log was read once, at the start: the turn that took the Y read nothing.
    assert report["reads"] == [0]
    assert [(frame["at"], frame["asked"]) for frame in report["frames"]] == [(0, True)]


def test_a_key_during_the_quit_question_does_not_move_the_log_reads(runtime):
    # L at 700 ms withdraws the question in a turn that reads no log; the rest of the interval
    # is waited in one sleep, and the log is read again at 6000 ms and at 12000 ms.
    report = run_quit_clock(runtime, [(0, "Q"), (700, "L")], poll=6000, turns=4)
    assert report["quit"] is False and report["left"] == 0
    assert report["sleeps"] == [100] * 7 + [5300, 6000]
    assert report["reads"] == [0, 6000, 12000]
    assert [(frame["at"], frame["asked"]) for frame in report["frames"]] == [
        (0, True), (700, False), (6000, False), (12000, False)]


def test_an_unanswered_quit_question_runs_out_and_the_interval_is_kept(runtime):
    # No answer: the keyboard is looked at for the five seconds of the question, then the rest of
    # the interval is one sleep. A Y after that closes nothing.
    report = run_quit_clock(runtime, [(0, "Q"), (5600, "Y")], poll=6000, turns=2)
    assert report["quit"] is False and report["left"] == 0
    # The question's own five seconds run on the real clock too, so the last piece or two may
    # already fall into the closing sleep; the sum and the read times are exact.
    pieces, rest = report["sleeps"][:-1], report["sleeps"][-1]
    assert set(pieces) == {100} and 40 <= len(pieces) <= 50 and rest == 6000 - 100 * len(pieces)
    assert report["reads"] == [0, 6000] and report["clock"] == 6000
    # Q kept down while the question is asked: every piece of the wait ends early, the question
    # is asked again each time, nothing closes, and the log is still read at 6000 ms.
    held = [(0, "Q")] + [(100 * n, "Q") for n in range(1, 60)]
    report = run_quit_clock(runtime, held, poll=6000, turns=61)
    assert report["quit"] is False
    assert report["reads"][:2] == [0, 6000] and report["sleeps"][:59] == [100] * 59
    # Keys that arrive together while the question is on the screen never close: Q and Y at once.
    report = run_quit_clock(runtime, [(0, "Q"), (800, "Q"), (800, "Y")], poll=6000, turns=3)
    assert report["quit"] is False and report["left"] == 0
    # Without a question the wait is one sleep of the whole interval, as before.
    report = run_quit_clock(runtime, [(0, "L"), (300, "Y")], poll=6000, turns=2)
    assert report["quit"] is False and report["sleeps"] == [6000] and report["reads"] == [0, 6000]


def test_the_quit_answer_is_taken_in_time_while_paused(runtime):
    # Tools: the paused turn sleeps the same interval. P and Q at 0 ms, Y 1.2 s later, 6 s interval.
    report = run_quit_clock(runtime, [(0, "P"), (0, "Q"), (1200, "Y")], poll=6000, turns=5)
    assert report["quit"] is True and report["clock"] == 1200 and report["sleeps"] == [100] * 12
    assert report["reads"] == [] and [(frame["at"], frame["asked"]) for frame in report["frames"]] == [(0, True)]
    # Another key while paused withdraws the question; the paused turns keep the interval.
    report = run_quit_clock(runtime, [(0, "P"), (0, "Q"), (700, "L")], poll=6000, turns=4)
    assert report["quit"] is False and report["reads"] == [] and report["left"] == 0
    assert report["sleeps"] == [100] * 7 + [5300, 6000]
    assert [(frame["at"], frame["asked"]) for frame in report["frames"]] == [
        (0, True), (700, False), (6000, False), (12000, False)]
