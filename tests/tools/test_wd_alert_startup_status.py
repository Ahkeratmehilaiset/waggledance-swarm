"""Offline startup contract with an inert, digest-pinned PowerShell wrapper."""

import hashlib
import json
import os
import runpy
import shutil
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


@pytest.fixture(params=["windows-5.1", "pwsh-7"])
def startup_shell(request, monkeypatch):
    shell = _support["SHELL"] if request.param == "windows-5.1" else _pwsh()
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


def _read(tmp_path, startup_shell, alert, *, published=False, thread=_THREAD):
    worktree = tmp_path / "synthetic lane"
    worktree.mkdir()
    fleet = dict(lanes=[{"agent": name} for name in _support["_view"]()["lanes"]
                        if name != "codex-tools-1"], tools_supervisor={"agent": "codex-tools-1"})
    raw = json.dumps(fleet).encode()
    digest = hashlib.sha256(raw).hexdigest()
    view = dict(schema="wd.mind-direct-status.v1", authority="none",
                scope="bounded_bridge_status_not_gate", lane="codex-tools-1", fleet_sha256=digest,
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
    setup = "" if thread is None else (
        "$PSDefaultParameterValues['Invoke-WdMindStartupRead:AlertThreadId']=" + literal(thread))
    result = _support["_run"](bundle, hashlib.sha256(manifest.read_bytes()).hexdigest(),
                              worktree=worktree, setup=setup)
    _assert_wrapper(result, marker, startup_shell)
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
    _alert(used_slots=3, overflow_record="OBSERVED", dropped_count_lower_bound=1,
           first_dropped_utc="2026-11-12T17:59:00.0000000Z", last_dropped_utc="2026-11-12T17:59:01.0000000Z"),
    _alert(observation_status="UNKNOWN", reason="ledger_missing", used_slots=None, queue_depth=None,
           uncertain_slots=None, latched_overflow=None, overflow_record="UNKNOWN"),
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
])
def test_missing_or_invalid_extension_is_withheld(tmp_path, startup_shell, alert):
    _assert_refused(_read(tmp_path, startup_shell, alert))


@_WINDOWS
def test_legacy_read_omits_flags(tmp_path, startup_shell):
    result = _read(tmp_path, startup_shell, None, thread=None)
    assert result["outcome"] == "success"
    assert result["reason"] == "status_projection"
    assert "alert_passive_status" not in json.loads(result["view_json"])


@_WINDOWS
def test_legacy_read_rejects_unsolicited_extension(tmp_path, startup_shell):
    _assert_refused(_read(tmp_path, startup_shell, _alert(), thread=None))


@pytest.mark.parametrize("name,condition,source", [
    ("start-wd-agent.ps1", "$nativeLead -and", "$nativeResume"),
    ("start-wd-tools-consumer.ps1", "$conversationSurface -ceq 'native_terminal' -and", "$nativeToolsSaved"),
])
def test_only_selected_native_resume_is_forwarded(name, condition, source):
    text = (_support["REBOOT"] / name).read_text(encoding="utf-8-sig")
    call = text.split("$mindAlertArgs = @{}", 1)[1].split("@mindAlertArgs", 1)[0]
    assert condition in call
    assert f"$mindAlertArgs.AlertThreadId = [string]{source}.thread_id" in call
    assert "-Worktree $worktree" in call
    assert "claudeResume" not in call
