"""CAPACITY strip of the bridge conversation viewer (capacity train slice H, operator go 2026-12-07).

The strip reads one wd.capacity-lane-view.v1 document read-only, at most once a minute, and shows one
row per lane and one row per declared pool. Unknown is '?', stale says STALE, a conflicting mapping
says CONFLICT; a missing or invalid document is one line and never a viewer failure.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_wd_bridge_conversation import ROOT, quote, run_view, run_view_functions, runtime, write_rows  # noqa: F401

LANE_VIEW_SCHEMA = ROOT / "ops/windows/reboot/wd-capacity-lane-view.schema.json"
NOW = "2026-12-07T15:00:00Z"


def profile(model=None, effort=None, freshness="unknown"):
    return {"model": model, "effort": effort, "source": None, "observed_at": None,
            "freshness": freshness, "reason": None}


def lane(name, provider, pool, model=None, effort=None, freshness="fresh", mapping="operator_declared",
         auth="authenticated", activity="active"):
    return {"lane": name, "provider": provider, "session_ref": None, "pool_ref": pool,
            "mapping_source": mapping, "declared_profile": profile(), "requested": profile(),
            "read_back": profile(model, effort, freshness), "effective": profile(model, effort, freshness),
            "controllable_boundary": "unknown", "auth_state": auth, "activity_state": activity}


def window(name, used, left, reset="2026-12-07T17:00:00Z", freshness="fresh", state="active"):
    return {"limit_id": name, "name": name, "duration_minutes": None, "used_percent": used,
            "remaining_percent": left, "resets_at_utc": reset, "provider_observed_at": None,
            "received_at": NOW, "source": "test", "freshness": freshness, "state": state, "reason": None}


def document():
    return {
        "schema": "wd.capacity-lane-view.v1", "observed_at": "2026-12-07T14:58:00Z", "execution_allowed": False,
        "lanes": [
            lane("codex-lead-1", "codex", "codex-account-1", "gpt-5.5", "high"),
            lane("codex-tools-1", "codex", "codex-account-1", "gpt-5.5", "high"),
            lane("fable-5", "claude", "claude-account-1", "claude-opus-5-5", "high"),
            lane("claude-rco-1", "claude", "claude-account-1", "claude-opus-5-5", "high", freshness="stale"),
            lane("claude-rco-2", "claude", "claude-account-1"),
            lane("gemini-build-1", "gemini", None, mapping="conflict"),
            lane("grok-build-1", "grok", "grok-account-1", auth="unknown", activity="unknown"),
        ],
        "pools": [
            {"pool_ref": "codex-account-1", "provider": "codex", "lanes": ["codex-lead-1", "codex-tools-1"],
             "external_use": True, "mapping_source": "operator_declared", "reason": None,
             "windows": [window("five_hour", 40, 60), window("seven_day", 88, 12)]},
            {"pool_ref": "claude-account-1", "provider": "claude", "lanes": ["fable-5", "claude-rco-1", "claude-rco-2"],
             "external_use": True, "mapping_source": "operator_declared", "reason": None,
             "windows": [window("five_hour", 20, 80, freshness="stale")]},
            {"pool_ref": "gemini-account-1", "provider": "gemini", "lanes": ["gemini-build-1"],
             "external_use": True, "mapping_source": "conflict", "reason": None, "windows": []},
            {"pool_ref": "grok-account-1", "provider": "grok", "lanes": ["grok-build-1"],
             "external_use": True, "mapping_source": "operator_declared", "reason": None,
             "windows": [window("plan", None, None, reset=None, freshness="unknown", state="unknown")]},
        ],
    }


def write_document(runtime, value, name="lane-view.json"):
    path = runtime[0] / name
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return path


def capacity_lines(runtime, path, now=None):
    clock = f"[DateTime]::Parse('{now}', [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AdjustToUniversal)" if now else "[DateTime]::MinValue"
    body = (f"$r = Read-WdConversationCapacityDocument {quote(path)}\n"
            f"@(Get-WdConversationCapacityLines $r ({clock}) | ForEach-Object {{ @{{ text = $_.Text; color = $_.Color }} }}) | ConvertTo-Json -Compress -Depth 4")
    result = run_view_functions(runtime, body)
    return result if isinstance(result, list) else [result]


def test_fixture_is_a_valid_lane_view_when_the_schema_has_landed():
    if not LANE_VIEW_SCHEMA.exists():
        pytest.skip("lane view schema arrives with capacity slice A")
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(document(), json.loads(LANE_VIEW_SCHEMA.read_text(encoding="utf-8")))


def test_seven_lanes_and_four_pools_with_unknown_stale_and_conflict_marked(runtime):
    path = write_document(runtime, document())
    lines = capacity_lines(runtime, path, now=NOW)
    texts = [line["text"] for line in lines]
    assert texts[0] == "CAPACITY lanes=7 pools=4 | observed 14:58Z (2m ago) | advisory, starts nothing"
    assert len(lines) == 1 + 7 + 4
    assert texts[1] == "  codex-lead-1 pool=codex-account-1 model=gpt-5.5 effort=high auth=authenticated active"
    assert texts[4] == "  claude-rco-1 pool=claude-account-1 model=claude-opus-5-5 effort=high STALE auth=authenticated active"
    assert texts[5] == "  claude-rco-2 pool=claude-account-1 model=? effort=? auth=authenticated active"
    assert texts[6] == "  gemini-build-1 pool=CONFLICT model=? effort=? auth=authenticated active"
    assert texts[7] == "  grok-build-1 pool=grok-account-1 model=? effort=? auth=? ?"
    assert texts[8] == ("  codex-account-1 (codex, 2 lanes, shared with operator): "
                        "five_hour used 40% left 60% reset 17:00Z | seven_day used 88% left 12% reset 17:00Z")
    assert texts[9] == "  claude-account-1 (claude, 3 lanes, shared with operator): five_hour used 20% left 80% reset 17:00Z STALE"
    assert texts[10] == "  gemini-account-1 (gemini, 1 lanes, shared with operator CONFLICT): windows ?"
    assert texts[11] == "  grok-account-1 (grok, 1 lanes, shared with operator): plan used ? left ? reset ? ?fresh"
    colors = [line["color"] for line in lines]
    # A window at or under the 15 % reserve, a conflict or an unauthenticated lane is yellow.
    assert colors[8] == "Yellow" and colors[10] == "Yellow" and colors[6] == "Yellow"
    assert colors[9] == "DarkGray" and colors[11] == "DarkGray" and colors[1] == "Gray"


@pytest.mark.parametrize("content,reason", [
    (None, "document missing"),
    ("{not json", "document unreadable"),
    ("[]", "document is not an object"),
    (json.dumps({"schema": "wd.capacity-lane-view.v0", "lanes": [], "pools": []}), "wrong schema"),
    (json.dumps({"schema": "wd.capacity-lane-view.v1", "execution_allowed": False, "lanes": []}), "no pools list"),
    ("{\"schema\":\"wd.capacity-lane-view.v1\",\"pad\":\"" + "x" * 262200 + "\"}", "document too large"),
], ids=["missing", "not-json", "array", "wrong-schema", "no-pools", "too-large"])
def test_a_missing_or_invalid_document_is_one_line_and_never_a_failure(runtime, content, reason):
    path = runtime[0] / "lane-view.json" if content is None else write_document(runtime, content)
    lines = capacity_lines(runtime, path)
    assert lines == [{"text": f"CAPACITY unavailable: {reason} | read-only view, nothing waits on it", "color": "Yellow"}]


def test_the_document_is_read_at_most_once_a_minute(runtime):
    path = write_document(runtime, document())
    body = f"""
$c = New-WdConversationCapacity {quote(path)}
$t0 = [DateTime]::new(2026, 12, 7, 15, 0, 0, [DateTimeKind]::Utc)
Update-WdConversationCapacity $c $t0
$first = $c.Text
Set-Content -LiteralPath {quote(path)} -Value '{{"schema":"other"}}'
Update-WdConversationCapacity $c $t0.AddSeconds(59)
$second = $c.Text
Update-WdConversationCapacity $c $t0.AddSeconds(60)
@{{ first = $first; second = $second; third = $c.Text }} | ConvertTo-Json -Compress
"""
    result = run_capacity_body(runtime, body)
    assert result["first"].startswith("CAPACITY lanes=7 pools=4")
    assert result["second"] == result["first"]
    assert result["third"] == "CAPACITY unavailable: wrong schema | read-only view, nothing waits on it"


def run_capacity_body(runtime, body):
    # run_view_functions asserts the runtime folder is unchanged; this test rewrites its own fixture,
    # so it keeps the document outside that check by placing the assertion on the viewer code only.
    import subprocess
    command = "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
    command += ". " + quote(ROOT / "ops/windows/reboot/Show-WdBridgeConversation.ps1") + " -RuntimeRoot " + quote(runtime[0]) + " -PlainText\n" + body
    result = subprocess.run([runtime[1], "-NoProfile", "-NonInteractive", "-Command", command],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=45)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_plain_viewer_prints_the_strip_once_and_writes_nothing(runtime):
    write_rows(runtime, [{"ts_utc": "2026-09-13T12:00:00Z", "agent": "codex-lead-1", "type": "message",
                          "status": "progress", "message": "ordinary discussion"}])
    path = write_document(runtime, document())
    lines = run_view(runtime, iterations=2, extra="-PlainText -CapacityViewPath " + quote(path))
    texts = [line["text"] for line in lines]
    headers = [text for text in texts if text.startswith("CAPACITY ")]
    assert headers == ["CAPACITY lanes=7 pools=4 | observed 14:58Z | advisory, starts nothing"]
    assert sum(1 for text in texts if text.startswith("  grok-build-1 ")) == 1


def test_without_a_capacity_path_the_viewer_shows_no_strip(runtime):
    write_rows(runtime, [{"ts_utc": "2026-09-13T12:00:00Z", "agent": "codex-lead-1", "type": "message",
                          "status": "progress", "message": "ordinary discussion"}])
    lines = run_view(runtime, iterations=1, extra="-PlainText")
    assert not [line for line in lines if line["text"].startswith("CAPACITY")]


@pytest.mark.parametrize("value", [True, None, "false", "missing"], ids=["true", "null", "string", "missing"])
def test_execution_allowed_must_be_literal_false(runtime, value):
    doc = document()
    if value == "missing":
        del doc["execution_allowed"]
    else:
        doc["execution_allowed"] = value
    lines = capacity_lines(runtime, write_document(runtime, doc))
    assert lines == [{"text": "CAPACITY unavailable: execution_allowed is not false | read-only view, nothing waits on it",
                      "color": "Yellow"}]


READERS = {
    "good": "param([string] $View, [switch] $Json)\nif ($View -cne 'Lanes' -or -not $Json) { exit 9 }\n[Console]::Out.Write([IO.File]::ReadAllText((Join-Path $PSScriptRoot 'lane-view.json')))\n",
    "failing": "param([string] $View, [switch] $Json)\n[Console]::Error.WriteLine('provider refused')\nexit 3\n",
    "slow": "param([string] $View, [switch] $Json)\nStart-Sleep -Seconds 30\n",
    "garbled": "param([string] $View, [switch] $Json)\n[Console]::Out.Write('not json')\n",
    "old": "[CmdletBinding()]\nparam([switch] $Json)\n'{}'\n",
}


def read_through_reader(runtime, kind, timeout_seconds=20):
    reader = runtime[0] / f"reader-{kind}.ps1"
    reader.write_text(READERS[kind], encoding="utf-8")
    write_document(runtime, document())
    body = f"""
$script:WdCapacityReaderTimeoutSeconds = {timeout_seconds}
$c = New-WdConversationCapacity '' {quote(reader)}
$started = [DateTime]::UtcNow
Update-WdConversationCapacity $c $started
$returnedAt = [DateTime]::UtcNow
$waiting = ($null -ne $c.Pending) -and -not $c.PSObject.Properties['Result']
$i = 0
while ($null -ne $c.Pending -and $i -lt 400) {{ Start-Sleep -Milliseconds 50; Update-WdConversationCapacity $c ([DateTime]::UtcNow); $i++ }}
@{{ waiting = $waiting; first_call_ms = [int]($returnedAt - $started).TotalMilliseconds; text = $c.Text
   seconds = [int]([DateTime]::UtcNow - $started).TotalSeconds }} | ConvertTo-Json -Compress
"""
    return run_capacity_body(runtime, body)


def test_the_reader_runs_without_blocking_the_screen_and_its_document_is_shown(runtime):
    result = read_through_reader(runtime, "good")
    assert result["waiting"] is True and result["first_call_ms"] < 3000
    assert result["text"].startswith("CAPACITY lanes=7 pools=4 | observed 14:58Z | advisory, starts nothing")


@pytest.mark.parametrize("kind,reason", [("failing", "reader exit 3"), ("garbled", "document unreadable"),
                                         ("old", "reader exit 1")])
def test_a_failing_or_old_reader_is_one_unavailable_line(runtime, kind, reason):
    result = read_through_reader(runtime, kind)
    assert result["text"] == f"CAPACITY unavailable: {reason} | read-only view, nothing waits on it"


def test_a_slow_reader_is_ended_at_its_timeout(runtime):
    result = read_through_reader(runtime, "slow", timeout_seconds=2)
    assert result["text"] == "CAPACITY unavailable: reader timed out | read-only view, nothing waits on it"
    assert result["seconds"] < 10


def test_a_missing_reader_is_one_unavailable_line(runtime):
    body = f"""
$c = New-WdConversationCapacity '' {quote(runtime[0] / 'no-such-reader.ps1')}
Update-WdConversationCapacity $c ([DateTime]::UtcNow)
@{{ text = $c.Text }} | ConvertTo-Json -Compress
"""
    assert run_capacity_body(runtime, body)["text"] == "CAPACITY unavailable: reader missing | read-only view, nothing waits on it"
