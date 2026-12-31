"""Offline startup contract with an inert, digest-pinned PowerShell wrapper.

Validates optional ``Invoke-WdMindStartupRead -AlertThreadId`` integration
against the #2370 ``wd.alert-passive-status.v1`` contract across both Windows
PowerShell 5.1 and PowerShell 7 (including DateTime-typed JSON parsing on
PowerShell 7.0-7.4 without ``-DateKind String``), preserves legacy invocation
when ``-AlertThreadId`` is omitted, and confirms no launcher activation yet.
"""

import hashlib
import json
import os
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest

_support = runpy.run_path(str(Path(__file__).with_name("test_mind_direct_startup_20261112.py")))
_WINDOWS = _support["WINDOWS"]
_THREAD = "01234567-89ab-cdef-0123-456789abcdef"
_AT = "2026-11-12T18:00:00.000000Z"


def _pwsh():
    found = shutil.which("pwsh.exe")
    candidates = [
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "PowerShell/7/pwsh.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WindowsApps/Microsoft.PowerShell_8wekyb3d8bbwe/pwsh.exe",
    ]
    if found:
        candidates.insert(0, Path(found))
    return next((p for p in candidates if p.is_absolute() and p.is_file()), None)


def _shell_exe(startup_shell):
    return _support["SHELL"] if startup_shell == "windows-5.1" else _pwsh()


@pytest.fixture(params=["windows-5.1", "pwsh-7"])
def startup_shell(request, monkeypatch):
    shell = _shell_exe(request.param)
    if shell is None:
        pytest.skip("PowerShell 7 not found")
    # Only the runpy copy used here sees the selected executable.
    monkeypatch.setitem(_support["_run"].__globals__, "SHELL", shell)
    return request.param


def _alert(**changes):
    status = dict(schema="wd.alert-passive-status.v1", authority="none",
                  scope="passive_alert_ledger_not_gate", lane="codex-tools-1", as_of_utc=_AT,
                  observation_status="OBSERVED", reason="observed", capacity_slots=256,
                  used_slots=256, queue_depth=1, uncertain_slots=2, latched_overflow=True,
                  overflow_record="ABSENT", dropped_count_lower_bound=None,
                  first_dropped_utc=None, last_dropped_utc=None)
    return {**status, **changes}


def _read(tmp_path, startup_shell, alert, *, published=False, thread=_THREAD, lane="codex-tools-1", expect_wrapper=True):
    worktree = tmp_path / "synthetic lane"
    worktree.mkdir()
    fleet = dict(lanes=[{"agent": name} for name in _support["_view"]()["lanes"]
                        if name != "codex-tools-1"], tools_supervisor={"agent": "codex-tools-1"})
    raw = json.dumps(fleet).encode()
    digest = hashlib.sha256(raw).hexdigest()
    view = dict(schema="wd.mind-direct-status.v1", authority="none",
                scope="bounded_bridge_status_not_gate", lane=lane, fleet_sha256=digest,
                coverage="bounded_tail", generation="UNKNOWN", continuity="UNKNOWN",
                sender_authentication="UNKNOWN", as_of_utc=_AT, observation_status="UNKNOWN", facts=[])
    if published:
        view = dict(_support["_view"](), status_observation=view, fleet_sha256=digest, source_event_refs=[])
    if alert is not None:
        view["alert_passive_status"] = alert
    bundle, _ = _support["_package"](tmp_path, view=view)
    wrapper = bundle / "Invoke-WdBridgePython.ps1"
    literal = _support["_literal"]
    directory = worktree / ".codex-audit" / "wd-turn-loop"
    guard = ("if ($args -cnotcontains '--alert-ledger-dir' -or $args -cnotcontains "
             + literal(directory) + " -or $args -cnotcontains '--alert-thread-id' -or "
             + "$args -cnotcontains " + literal(_THREAD) + ") {exit 7};")
    if thread is None:
        guard = "if ($args -match '^--alert-') {exit 7};"
    marker = worktree / "synthetic-wrapper-version.txt"
    proof = ("[IO.File]::WriteAllText(" + literal(marker)
             + ",$PSVersionTable.PSVersion.ToString());")
    wrapper.write_bytes((guard + proof).encode() + wrapper.read_bytes())
    (bundle / "wd-fleet.json").write_bytes(raw)
    manifest = bundle / "deployment-manifest.json"
    pins = json.loads(manifest.read_bytes())
    for name in (wrapper.name, "wd-fleet.json"):
        pins["files"][name] = hashlib.sha256((bundle / name).read_bytes()).hexdigest()
    manifest.write_bytes(json.dumps(pins).encode())
    manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
    if lane == "codex-tools-1":
        setup = "" if thread is None else (
            "$PSDefaultParameterValues['Invoke-WdMindStartupRead:AlertThreadId']=" + literal(thread))
        result = _support["_run"](bundle, manifest_hash, worktree=worktree, setup=setup)
    else:
        script = (
            "$ErrorActionPreference='Stop'; Set-StrictMode -Version Latest; "
            f". {literal(_support['HELPER'])}; "
            f"$r = Invoke-WdMindStartupRead -BundleRoot {literal(bundle)} "
            f"-ExpectedManifestHash {literal(manifest_hash)} -Lane {literal(lane)} "
            f"-Worktree {literal(worktree)} -TimeoutSeconds 5 -AlertThreadId {literal(thread)}; "
            "$r | ConvertTo-Json -Depth 16 -Compress"
        )
        result = _support["_run_startup_script"](script, shell=_shell_exe(startup_shell))
    if expect_wrapper:
        _assert_wrapper(result, marker, startup_shell)
    else:
        assert not marker.exists()
        assert result["cleanup"] == "not_started"
        assert result["record_written"] is True
    return result


def _assert_wrapper(result, marker, startup_shell):
    assert marker.is_file(), (startup_shell, result["outcome"], result["reason"], result["cleanup"])
    expected = "5.1." if startup_shell == "windows-5.1" else "7."
    assert marker.read_text(encoding="utf-8-sig").startswith(expected)
    assert result["cleanup"] == "wrapper_exited"
    assert result["record_written"] is True


def _assert_refused(result):
    assert result["outcome"] == "refused"
    assert result["reason"] == "startup_read_refused"
    assert result["view_json"] == result["view_sha256"] == ""


def test_transport_refusal_cannot_satisfy_a_validation_negative(tmp_path):
    result = dict(outcome="refused", reason="reader_refused", cleanup="wrapper_exited",
                  view_json="", view_sha256="", record_written=True)
    marker = tmp_path / "synthetic-wrapper-version.txt"
    with pytest.raises(AssertionError):
        _assert_wrapper(result, marker, "pwsh-7")
    marker.write_text("7.0.0", encoding="utf-8")
    _assert_wrapper(result, marker, "pwsh-7")
    with pytest.raises(AssertionError):
        _assert_refused(result)
    result["reason"] = "startup_read_refused"
    _assert_refused(result)
    result["cleanup"] = "timeout"
    with pytest.raises(AssertionError):
        _assert_wrapper(result, marker, "pwsh-7")


@_WINDOWS
@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("alert", [
    _alert(),
    _alert(used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
           dropped_count_lower_bound=1, first_dropped_utc="2026-11-12T17:59:00.0000000Z",
           last_dropped_utc="2026-11-12T18:05:00.0000000Z"),
    _alert(observation_status="UNKNOWN", reason="ledger_missing", used_slots=None, queue_depth=None,
           uncertain_slots=None, latched_overflow=None, overflow_record="UNKNOWN"),
    _alert(observation_status="UNKNOWN", reason="ledger_over_capacity", used_slots=257, queue_depth=0,
           uncertain_slots=0, latched_overflow=True, overflow_record="ABSENT"),
    _alert(observation_status="UNKNOWN", reason="overflow_record_unknown", used_slots=4, queue_depth=1,
           uncertain_slots=0, latched_overflow=None, overflow_record="UNKNOWN"),
    _alert(observation_status="UNKNOWN", reason="overflow_record_unknown", used_slots=256, queue_depth=0,
           uncertain_slots=0, latched_overflow=True, overflow_record="UNKNOWN"),
])
def test_content_free_extension(tmp_path, startup_shell, alert, published):
    result = _read(tmp_path, startup_shell, alert, published=published)
    assert result["outcome"] == "success"
    assert result["reason"] == "status_projection"
    assert json.loads(result["view_json"])["alert_passive_status"] == alert
    assert _THREAD not in result["view_json"]
    assert "wd-turn-loop" not in result["view_json"]


@_WINDOWS
@pytest.mark.parametrize("alert", [
    None, _alert(payload="private"), _alert(used_slots=True), _alert(lane="codex-lead-1"),
    _alert(latched_overflow=False), _alert(used_slots=2), _alert(dropped_count_lower_bound=0),
    _alert(as_of_utc="2026-11-12T18:00:01.000000Z"), _alert(reason="free text"),
    _alert(used_slots=3, queue_depth=2, uncertain_slots=2, latched_overflow=False),
    _alert(used_slots=3, overflow_record="OBSERVED", dropped_count_lower_bound=1,
           first_dropped_utc="2026-11-12T17:59:00.0000000Z",
           last_dropped_utc="2026-11-12T18:05:00.0000001Z"),
])
def test_missing_or_invalid_extension_is_withheld(tmp_path, startup_shell, alert):
    _assert_refused(_read(tmp_path, startup_shell, alert))


@_WINDOWS
@pytest.mark.parametrize("lane,thread", [
    ("claude-rco-1", _THREAD),
    ("fable-5", _THREAD),
    ("codex-tools-1", _THREAD.upper()),
    ("codex-tools-1", "../not-a-uuid"),
])
def test_invalid_lane_or_thread_id_refused_before_wrapper(tmp_path, startup_shell, lane, thread):
    _assert_refused(_read(tmp_path, startup_shell, _alert(lane=lane), lane=lane, thread=thread, expect_wrapper=False))


@_WINDOWS
def test_legacy_read_omits_flags(tmp_path, startup_shell):
    result = _read(tmp_path, startup_shell, None, thread=None)
    assert result["outcome"] == "success"
    assert result["reason"] == "status_projection"
    assert "alert_passive_status" not in json.loads(result["view_json"])


@_WINDOWS
def test_legacy_read_rejects_unsolicited_extension(tmp_path, startup_shell):
    _assert_refused(_read(tmp_path, startup_shell, _alert(), thread=None))


@_WINDOWS
def test_datetime_typed_json_restores_exact_stamps_and_rejects_bad_formats(startup_shell):
    """Simulate pwsh 7.0-7.4 ConvertFrom-Json (no -DateKind) auto-parsing ISO timestamps to DateTime."""
    shell = _shell_exe(startup_shell)
    assert shell is not None
    startup_script = (_support["REBOOT"] / "Invoke-WdMindStartupRead.ps1").read_text(encoding="utf-8-sig")
    # Extract the inner helpers directly from Invoke-WdMindStartupRead.ps1 (no code duplication).
    helper_block = startup_script.split("    function Assert-WdMindObject(", 1)[1].split(
        "    function Assert-WdMindDirectStatus(", 1
    )[0]
    helper_code = "function Assert-WdMindObject(" + helper_block

    valid_alert = _alert(
        used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
        dropped_count_lower_bound=2, first_dropped_utc="2026-11-12T17:59:00.1234567Z",
        last_dropped_utc="2026-11-12T18:05:00.0000000Z",
    )
    valid_outer = {"schema": "wd.mind-direct-status.v1", "as_of_utc": _AT, "alert_passive_status": valid_alert}
    bad_6digit = _alert(
        used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
        dropped_count_lower_bound=2, first_dropped_utc="2026-11-12T17:59:00.123456Z",
        last_dropped_utc="2026-11-12T18:05:00.0000000Z",
    )
    bad_100ns = _alert(
        used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
        dropped_count_lower_bound=2, first_dropped_utc="2026-11-12T17:59:00.0000000Z",
        last_dropped_utc="2026-11-12T18:05:00.0000001Z",
    )
    bad_offset = _alert(
        used_slots=3, queue_depth=1, uncertain_slots=1, overflow_record="OBSERVED",
        dropped_count_lower_bound=2, first_dropped_utc="2026-11-12T17:59:00.0000000+00:00",
        last_dropped_utc="2026-11-12T18:05:00.0000000Z",
    )

    literal = _support["_literal"]
    ps_script = "\n".join([
        "$ErrorActionPreference = 'Stop'",
        "Set-StrictMode -Version Latest",
        helper_code,
        # Parse WITHOUT -DateKind so pwsh 7 converts ISO strings to [DateTime];
        # on PS 5.1 also force [DateTime] values to exercise the fallback path.
        f"$rawValid = {literal(json.dumps(valid_outer, separators=(',', ':')))}",
        "$obj = $rawValid | ConvertFrom-Json",
        "if ($obj.alert_passive_status.as_of_utc -is [string]) {",
        "    $c = [Globalization.CultureInfo]::InvariantCulture",
        "    $obj.alert_passive_status.as_of_utc = [DateTimeOffset]::Parse($obj.alert_passive_status.as_of_utc, $c).UtcDateTime",
        "    $obj.alert_passive_status.first_dropped_utc = [DateTimeOffset]::Parse($obj.alert_passive_status.first_dropped_utc, $c).UtcDateTime",
        "    $obj.alert_passive_status.last_dropped_utc = [DateTimeOffset]::Parse($obj.alert_passive_status.last_dropped_utc, $c).UtcDateTime",
        "}",
        "if ($obj.alert_passive_status.as_of_utc -isnot [datetime]) { throw 'expected_datetime_setup' }",
        "Restore-WdMindDateTimeText -Object $obj -RawJson $rawValid",
        "Assert-WdPassiveAlert $obj.alert_passive_status 'codex-tools-1' $obj.as_of_utc",
        "if ($obj.alert_passive_status.first_dropped_utc -cne '2026-11-12T17:59:00.1234567Z') { throw 'precision_lost' }",
        "if ($obj.alert_passive_status.as_of_utc -cne '2026-11-12T18:00:00.000000Z') { throw 'as_of_lost' }",
        # Every malformed timestamp must still fail closed even when typed as DateTime.
        "$badCases = @(",
        f"    {literal(json.dumps({'as_of_utc': _AT, 'alert_passive_status': bad_6digit}, separators=(',', ':')))},",
        f"    {literal(json.dumps({'as_of_utc': _AT, 'alert_passive_status': bad_100ns}, separators=(',', ':')))},",
        f"    {literal(json.dumps({'as_of_utc': _AT, 'alert_passive_status': bad_offset}, separators=(',', ':')))})",
        "foreach ($rawBad in $badCases) {",
        "    $b = $rawBad | ConvertFrom-Json",
        "    if ($b.alert_passive_status.first_dropped_utc -is [string]) {",
        "        $c = [Globalization.CultureInfo]::InvariantCulture",
        "        $b.alert_passive_status.first_dropped_utc = [DateTimeOffset]::Parse($b.alert_passive_status.first_dropped_utc, $c).UtcDateTime",
        "        $b.alert_passive_status.last_dropped_utc = [DateTimeOffset]::Parse($b.alert_passive_status.last_dropped_utc, $c).UtcDateTime",
        "    }",
        "    $failed = $false",
        "    try {",
        "        Restore-WdMindDateTimeText -Object $b -RawJson $rawBad",
        "        Assert-WdPassiveAlert $b.alert_passive_status 'codex-tools-1' $b.as_of_utc",
        "    } catch { $failed = $true }",
        "    if (-not $failed) { throw 'bad_stamp_accepted' }",
        "}",
        "Write-Output 'DATETIME_TYPING_OK'",
    ])
    run = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert run.returncode == 0, (startup_shell, run.stdout, run.stderr)
    assert run.stdout.strip() == "DATETIME_TYPING_OK"


@pytest.mark.parametrize("name", ["start-wd-agent.ps1", "start-wd-tools-consumer.ps1"])
def test_launchers_do_not_activate_alert_thread_id_yet(name):
    text = (_support["REBOOT"] / name).read_text(encoding="utf-8-sig")
    assert "AlertThreadId" not in text
