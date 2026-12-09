# SPDX-License-Identifier: BUSL-1.1
"""The tracked qualification runner renews one claim while its child lives.

The historical audit runner is not the subject of this file. A short fake
executable stands in for pytest so the normal runner path can be checked
without the suite: tuple pins, pipe draining, RED/GREEN exits, renewal of the
supplied claim, refusal of a foreign owner, and sweep of that claim after the
child has exited. A fixture that must observe a renewal waits until the claim
heartbeat changes, with a bounded guard. Short-lived children keep a fixed
sleep. Pins go through .NET, so a pwsh PSModulePath cannot hide
Get-FileHash. The owner identity and the helper directory are inherited, not
command arguments, except where a fixture injects -BridgeBin or -RuntimeRoot.
The child does not inherit bridge identity, helper paths, paired-wake state,
the reboot manifest hash, or PSModulePath. Tuple addopts, the Python path,
and the hook report stay, and the parent still renews.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / "tools" / "windows" / "Run-WdQualificationSuite.ps1"
BIN = REPO / ".agent-bridge" / "bin"
SHELLS = [shell for shell in ("powershell.exe", "pwsh.exe") if os.name == "nt" and shutil.which(shell)]
pytestmark = pytest.mark.skipif(not SHELLS, reason="the qualification runner is Windows PowerShell")
TOKEN = "e" * 64
OTHER_TOKEN = "d" * 64
SESSION = "qualification-runner-session"
TASK = "qualification-runner-fixture"

FAKE_CS = r"""
using System;
using System.IO;
using System.Threading;
public class FakeChild {
    static string Heartbeat(string json) {
        string key = "\"last_heartbeat_utc\"";
        int i = json.IndexOf(key, StringComparison.Ordinal);
        if (i < 0) return "";
        int q1 = json.IndexOf('"', i + key.Length);
        if (q1 < 0) return "";
        int q2 = json.IndexOf('"', q1 + 1);
        if (q2 < 0) return "";
        return json.Substring(q1 + 1, q2 - q1 - 1);
    }
    public static int Main() {
        int boundMs;
        if (!int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_WAIT_BOUND_MS"), out boundMs) || boundMs <= 0)
            boundMs = 20000;
        DateTime start = DateTime.UtcNow;
        string running = Environment.GetEnvironmentVariable("WD_FAKE_WAIT_RUNNING");
        if (!string.IsNullOrEmpty(running)) {
            while ((DateTime.UtcNow - start).TotalMilliseconds < boundMs && !File.Exists(running))
                Thread.Sleep(20);
        }
        string signal = Environment.GetEnvironmentVariable("WD_FAKE_WAIT_SIGNAL");
        if (!string.IsNullOrEmpty(signal)) {
            while ((DateTime.UtcNow - start).TotalMilliseconds < boundMs && !File.Exists(signal))
                Thread.Sleep(20);
        }
        string waitClaim = Environment.GetEnvironmentVariable("WD_FAKE_WAIT_CLAIM");
        string needle = Environment.GetEnvironmentVariable("WD_FAKE_WAIT_NEEDLE");
        if (!string.IsNullOrEmpty(waitClaim) && !string.IsNullOrEmpty(needle)) {
            while ((DateTime.UtcNow - start).TotalMilliseconds < boundMs) {
                try {
                    string text;
                    using (var stream = new FileStream(waitClaim, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
                    using (var reader = new StreamReader(stream))
                        text = reader.ReadToEnd();
                    string seen = Heartbeat(text);
                    if (seen.Length > 0 && !string.Equals(seen, needle, StringComparison.Ordinal)) break;
                } catch { }
                Thread.Sleep(20);
            }
        }
        int sleepMs;
        if (!int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_SLEEP_MS"), out sleepMs)) sleepMs = 0;
        if (sleepMs > 0) Thread.Sleep(sleepMs);
        string line = Environment.GetEnvironmentVariable("WD_FAKE_STDOUT");
        if (!string.IsNullOrEmpty(line)) Console.WriteLine(line);
        string report = Environment.GetEnvironmentVariable("WD_D15_HOOK_REPORT");
        if (!string.IsNullOrEmpty(report))
            File.WriteAllText(report, "{\"kind\":\"summary\",\"refused\":0}\n");
        string presence = Environment.GetEnvironmentVariable("WD_FAKE_OWNER_PRESENT_PATH");
        if (!string.IsNullOrEmpty(presence)) {
            string inherited = Environment.GetEnvironmentVariable("AGENT_BRIDGE_OWNER_TOKEN");
            File.WriteAllText(presence, string.IsNullOrEmpty(inherited) ? "0" : "1");
        }
        string envReport = Environment.GetEnvironmentVariable("WD_FAKE_ENV_REPORT");
        string envKeys = Environment.GetEnvironmentVariable("WD_FAKE_ENV_KEYS");
        if (!string.IsNullOrEmpty(envReport) && !string.IsNullOrEmpty(envKeys)) {
            var lines = new System.Collections.Generic.List<string>();
            foreach (string key in envKeys.Split(',')) {
                if (key.Length == 0) continue;
                string value = Environment.GetEnvironmentVariable(key);
                lines.Add(key + "=" + (string.IsNullOrEmpty(value) ? "0" : "1"));
            }
            File.WriteAllLines(envReport, lines);
        }
        int code;
        if (!int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_EXIT"), out code)) code = 0;
        return code;
    }
}
"""


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _token_sha(token: str) -> str:
    return _sha256(token.encode("utf-8"))


def _env(extra: dict | None = None) -> dict:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("AGENT_BRIDGE_", "WD_"))}
    if extra:
        env.update(extra)
    return env


def _ps(shell: str, args: list[str], env: dict, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shutil.which(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *args],
        env=env, capture_output=True, text=True, timeout=timeout,
    )


def _compile_fake(shell: str, directory: Path) -> Path:
    exe = directory / "fakechild.exe"
    source = directory / "fakechild.cs"
    source.write_text(FAKE_CS, encoding="utf-8")
    command = (
        f"Add-Type -OutputType ConsoleApplication -OutputAssembly '{exe}' -TypeDefinition "
        f"([IO.File]::ReadAllText('{source}'))"
    )
    compiled = _ps(shell, ["-Command", command], _env(), timeout=120)
    assert compiled.returncode == 0 and exe.is_file(), compiled.stdout + compiled.stderr
    return exe


def _write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")


def _claim(root: Path, *, session: str = SESSION, token: str = TOKEN, lease: int = 2) -> Path:
    now = datetime.now(timezone.utc)
    body = {
        "agent": "codex-tools-1",
        "task_id": TASK,
        "mode": "read-only",
        "lease_seconds": lease,
        "claimed_at_utc": now.isoformat(),
        "last_heartbeat_utc": now.isoformat(),
        "claim_lease_expires_utc": (now + timedelta(seconds=lease)).isoformat(),
        "owner_session_id": session,
        "owner_token_sha256": _token_sha(token),
        "pid": 1,
    }
    claims = root / "work_queue" / "claims"
    claims.mkdir(parents=True)
    (root / "work_queue" / "done").mkdir()
    (root / "shared").mkdir()
    path = claims / "codex-tools-1_qualification-runner-fixture.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _tuple(tmp: Path, exe: Path, *, test_paths: list[str] | None = None, python_sha: str | None = None) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    pin = tmp / "pin.txt"
    hook = tmp / "hook.py"
    _write(pin, "pin\n")
    _write(hook, "hook\n")
    body = {
        "repo": str(tmp),
        "head": "fixture",
        "python": str(exe),
        "python_sha256": python_sha or _sha256(exe.read_bytes()),
        "material_files": ["pin.txt"],
        "expected_hashes": {"pin.txt": _sha256(pin.read_bytes())},
        "hook_path": str(hook),
        "hook_sha256": _sha256(hook.read_bytes()),
        "hook_audit": str(tmp / "audit"),
        "test_paths": test_paths or ["tests"],
        "basetemp": str(tmp / "basetemp"),
        "pythonpath": str(tmp),
        "pytest_addopts": "-p no:cacheprovider",
    }
    (tmp / "audit").mkdir()
    path = tmp / "TUPLE.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _run(shell: str, tmp: Path, root: Path, exe: Path, phase: str, *, token: str | None = TOKEN,
         session: str = SESSION, test_paths: list[str] | None = None, python_sha: str | None = None,
         extra_env: dict | None = None, interval: int = 1, bridge_bin: str | None = str(BIN),
         inherit_bridge: bool = False) -> subprocess.CompletedProcess[str]:
    tuple_path = _tuple(tmp, exe, test_paths=test_paths, python_sha=python_sha)
    args = [
        "-File", str(RUNNER),
        "-Phase", phase,
        "-RunLabel", "SHORT",
        "-TupleFile", str(tuple_path),
        "-ClaimTaskId", TASK,
        "-OwnerSessionId", session,
        "-RuntimeRoot", str(root),
        "-RenewIntervalSeconds", str(interval),
    ]
    pinned = dict(extra_env or {})
    if token:
        pinned["AGENT_BRIDGE_OWNER_TOKEN"] = token
    if bridge_bin is not None:
        args.extend(["-BridgeBin", bridge_bin])
    elif inherit_bridge:
        pinned["WD_BRIDGE_BIN"] = str(BIN)
    assert "-OwnerToken" not in args
    if token:
        assert all(token not in arg for arg in args)
    return _ps(shell, args, _env(pinned), timeout=90)


def _sweep(shell: str, root: Path) -> subprocess.CompletedProcess[str]:
    return _ps(shell, ["-File", str(BIN / "Invoke-StaleClaimSweep.ps1"), "-Quiet"],
               _env({"AGENT_BRIDGE_RUNTIME_ROOT": str(root)}), timeout=60)


@pytest.fixture(scope="module")
def fake_exe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _compile_fake(SHELLS[0], tmp_path_factory.mktemp("fake-src"))


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_full_path_renews_while_the_child_lives_and_stops_after_it_exits(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    claim = _claim(root)
    before = _load(claim)["last_heartbeat_utc"]
    result = _run(shell, tmp_path / "run", root, fake_exe, "FULL", extra_env={
        "WD_FAKE_WAIT_CLAIM": str(claim),
        "WD_FAKE_WAIT_NEEDLE": before,
        "WD_FAKE_WAIT_BOUND_MS": "20000",
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "fixture-line",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    assert "fixture-line" in result.stdout
    assert (tmp_path / "run" / "SHORT.stdout.log").read_text(encoding="utf-8").strip() == "fixture-line"
    renewed = _load(claim)
    assert renewed["lease_seconds"] == 2
    assert renewed["last_heartbeat_utc"] != before
    meta = _load(tmp_path / "run" / "SHORT.json")
    assert meta["exit_code"] == 0 and meta["renew_count"] >= 1 and meta["renew_stop"] == "child_exited"
    assert meta["renew_error"] == ""
    assert meta["claim_task_id"] == TASK and meta["owner_session_id"] == SESSION
    running = _load(tmp_path / "run" / "SHORT.running.json")
    assert running["schema"] == "wd.owned-local-test-run.v1"
    assert running["child_pid"] > 0 and running["claim_task_id"] == TASK
    assert not (root / "work_queue" / "heartbeats").exists()
    stale = datetime.now(timezone.utc) - timedelta(seconds=30)
    renewed["last_heartbeat_utc"] = stale.isoformat()
    renewed["claim_lease_expires_utc"] = stale.isoformat()
    claim.write_text(json.dumps(renewed), encoding="utf-8")
    swept = _sweep(shell, root)
    assert swept.returncode == 0, swept.stdout + swept.stderr
    assert not claim.exists()


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_a_foreign_owner_does_not_renew_the_claim(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    claim = _claim(root, session="someone-else", token=OTHER_TOKEN)
    before = claim.read_text(encoding="utf-8")
    signal = tmp_path / "owner-evaluated.txt"
    # Longer than the old 1000 ms sleep, so a child that exits on that sleep
    # would miss the ownership check. This child waits for the file written
    # after the real predicate returns.
    result = _run(shell, tmp_path / "run", root, fake_exe, "FULL", bridge_bin=str(_owner_signal_bridge(tmp_path / "fixture-bin")), extra_env={
        "WD_FAKE_WAIT_SIGNAL": str(signal),
        "WD_FAKE_WAIT_BOUND_MS": "20000",
        "WD_FIXTURE_OWNER_SIGNAL": str(signal),
        "WD_FIXTURE_OWNER_DELAY_MS": "2000",
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "foreign",
    })
    assert signal.read_text(encoding="utf-8") == "1"
    assert result.returncode == 0, result.stdout + result.stderr
    assert claim.read_text(encoding="utf-8") == before
    meta = _load(tmp_path / "run" / "SHORT.json")
    assert meta["renew_count"] == 0 and meta["renew_stop"] == "lost_ownership"
    assert meta["renew_error"] == ""
    assert meta["exit_code"] == 0


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_red_exit_and_tuple_guards_keep_the_historical_contract(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    _claim(root)
    red = _run(shell, tmp_path / "red", root, fake_exe, "RED", extra_env={
        "WD_FAKE_SLEEP_MS": "300", "WD_FAKE_EXIT": "1", "WD_FAKE_STDOUT": "1 failed",
    })
    assert red.returncode == 0, red.stdout + red.stderr
    assert _load(tmp_path / "red" / "SHORT.json")["exit_code"] == 1

    refused = _run(shell, tmp_path / "bad-scope", root, fake_exe, "FULL", test_paths=["one-file"], extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "0",
    })
    assert refused.returncode != 0 and "Full suite must target all tests" in refused.stderr
    assert not (tmp_path / "bad-scope" / "SHORT.running.json").exists()

    changed = _run(shell, tmp_path / "bad-python", root, fake_exe, "FULL", python_sha="0" * 64, extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "0",
    })
    assert changed.returncode != 0 and "Interpreter changed" in changed.stderr
    assert not (tmp_path / "bad-python" / "SHORT.running.json").exists()


def test_powershell_pins_files_when_pwsh_hides_get_filehash(tmp_path: Path, fake_exe: Path) -> None:
    powershell = shutil.which("powershell.exe")
    pwsh = shutil.which("pwsh.exe")
    if not powershell or not pwsh:
        pytest.skip("needs both Windows PowerShell and pwsh")
    module_path = subprocess.check_output(
        [pwsh, "-NoProfile", "-Command", "Write-Output $env:PSModulePath"],
        text=True, timeout=30,
    ).strip()
    probe = _ps("powershell.exe", ["-Command", "Get-Command Get-FileHash -ErrorAction Stop"],
                _env({"PSModulePath": module_path}))
    assert probe.returncode != 0 or "not recognized" in (probe.stdout + probe.stderr)
    root = tmp_path / "bridge"
    _claim(root)
    result = _run("powershell.exe", tmp_path / "run", root, fake_exe, "FULL", extra_env={
        "PSModulePath": module_path,
        "WD_FAKE_SLEEP_MS": "1200",
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "hashed",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    assert "hashed" in result.stdout
    meta = _load(tmp_path / "run" / "SHORT.json")
    assert meta["exit_code"] == 0 and meta["renew_stop"] == "child_exited"
    assert meta["material_files"][0]["sha256"]


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_an_exit_during_claim_lookup_is_child_exited(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    claim = _claim(root)
    claims = claim.parent
    for index in range(1200):
        (claims / f"a{index:05d}.json").write_text('{"task_id":"other"}', encoding="utf-8")
    result = _run(shell, tmp_path / "run", root, fake_exe, "FULL", extra_env={
        "WD_FAKE_SLEEP_MS": "600",
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "race",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    meta = _load(tmp_path / "run" / "SHORT.json")
    assert meta["exit_code"] == 0 and meta["renew_stop"] == "child_exited"


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_inherited_bridge_bin_renews_without_a_token_argument(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    claim = _claim(root)
    before = _load(claim)["last_heartbeat_utc"]
    result = _run(shell, tmp_path / "run", root, fake_exe, "FULL", bridge_bin=None, inherit_bridge=True, extra_env={
        "WD_FAKE_WAIT_CLAIM": str(claim),
        "WD_FAKE_WAIT_NEEDLE": before,
        "WD_FAKE_WAIT_BOUND_MS": "20000",
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "inherited",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    assert _load(claim)["last_heartbeat_utc"] != before
    meta = _load(tmp_path / "run" / "SHORT.json")
    assert meta["renew_count"] >= 1 and meta["renew_stop"] == "child_exited"


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_missing_inherited_pins_stop_before_the_child(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    _claim(root)
    missing_owner = _run(shell, tmp_path / "no-owner", root, fake_exe, "FULL", token=None, extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "0",
    })
    assert missing_owner.returncode != 0
    assert "Owner identity is required" in missing_owner.stderr
    assert not (tmp_path / "no-owner" / "SHORT.running.json").exists()
    missing_bin = _run(shell, tmp_path / "no-bin", root, fake_exe, "FULL", bridge_bin=None, extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "0",
    })
    assert missing_bin.returncode != 0
    assert "WD_BRIDGE_BIN is required" in missing_bin.stderr
    assert not (tmp_path / "no-bin" / "SHORT.running.json").exists()


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_the_child_receives_no_owner_sentinel_while_the_parent_renews(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    claim = _claim(root)
    before = _load(claim)["last_heartbeat_utc"]
    presence = tmp_path / "run" / "owner-present.txt"
    result = _run(shell, tmp_path / "run", root, fake_exe, "FULL", extra_env={
        "WD_FAKE_WAIT_CLAIM": str(claim),
        "WD_FAKE_WAIT_NEEDLE": before,
        "WD_FAKE_WAIT_BOUND_MS": "20000",
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "child-env",
        "WD_FAKE_OWNER_PRESENT_PATH": str(presence),
    })
    assert result.returncode == 0, result.stdout + result.stderr
    assert presence.read_text(encoding="utf-8") == "0"
    renewed = _load(claim)
    assert renewed["last_heartbeat_utc"] != before
    assert renewed["lease_seconds"] == 2
    assert renewed["owner_token_sha256"] == _token_sha(TOKEN)
    meta = _load(tmp_path / "run" / "SHORT.json")
    assert meta["renew_count"] >= 1 and meta["renew_stop"] == "child_exited" and meta["exit_code"] == 0


_CHILD_ENV_FORBIDDEN = (
    "AGENT_BRIDGE_SENTINEL",
    "AGENT_BRIDGE_OWNER_TOKEN",
    "WD_BRIDGE_BIN",
    "WD_BRIDGE_SENTINEL",
    "WD_PAIRED_WAKE_SENTINEL",
    "WD_REBOOT_EXPECTED_MANIFEST_HASH",
    "PSModulePath",
)
_CHILD_ENV_KEPT = ("WD_FAKE_KEEP", "PYTEST_ADDOPTS", "PYTHONPATH", "WD_D15_HOOK_REPORT")


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_the_child_drops_inherited_bridge_env_while_the_parent_renews(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    claim = _claim(root)
    before = _load(claim)["last_heartbeat_utc"]
    report = tmp_path / "run" / "child-env.txt"
    module_path = os.environ.get("PSModulePath", "")
    module_path = module_path + ";fixture-modules" if module_path else "fixture-modules"
    result = _run(shell, tmp_path / "run", root, fake_exe, "FULL", extra_env={
        "WD_FAKE_WAIT_CLAIM": str(claim),
        "WD_FAKE_WAIT_NEEDLE": before,
        "WD_FAKE_WAIT_BOUND_MS": "20000",
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "child-env-strip",
        "WD_FAKE_ENV_REPORT": str(report),
        "WD_FAKE_ENV_KEYS": ",".join(_CHILD_ENV_FORBIDDEN + _CHILD_ENV_KEPT),
        "WD_FAKE_KEEP": "fixture-keep",
        "AGENT_BRIDGE_SENTINEL": "fixture-agent",
        "WD_BRIDGE_BIN": "fixture-bin-env",
        "WD_BRIDGE_SENTINEL": "fixture-bridge",
        "WD_PAIRED_WAKE_SENTINEL": "fixture-wake",
        "WD_REBOOT_EXPECTED_MANIFEST_HASH": "fixture-manifest",
        "PSModulePath": module_path,
    })
    assert result.returncode == 0, result.stdout + result.stderr
    seen = dict(line.split("=", 1) for line in report.read_text(encoding="utf-8").splitlines())
    assert [seen[name] for name in _CHILD_ENV_FORBIDDEN] == ["0"] * len(_CHILD_ENV_FORBIDDEN)
    assert [seen[name] for name in _CHILD_ENV_KEPT] == ["1"] * len(_CHILD_ENV_KEPT)
    hook = tmp_path / "run" / "audit" / "short.jsonl"
    assert hook.read_text(encoding="utf-8") == '{"kind":"summary","refused":0}\n'
    renewed = _load(claim)
    assert renewed["last_heartbeat_utc"] != before
    meta = _load(tmp_path / "run" / "SHORT.json")
    assert meta["renew_count"] >= 1 and meta["renew_stop"] == "child_exited" and meta["exit_code"] == 0


_SECRET = "synthetic-renewal-failure"


def _owner_signal_bridge(directory: Path) -> Path:
    """Fixture helper: delay, call the real owner predicate, then leave a file."""
    directory.mkdir(parents=True)
    real = str(BIN / "ClaimLeaseHeartbeat.ps1").replace("'", "''")
    (directory / "ClaimLeaseHeartbeat.ps1").write_text(
        "\n".join([
            f". '{real}'",
            "$script:WdRealTestBridgeClaimOwner = ${function:Test-BridgeClaimOwner}",
            "function Test-BridgeClaimOwner {",
            "    param([Parameter(Mandatory)] $Claim, $Identity)",
            "    $delay = 0",
            "    if ([int]::TryParse([string]$env:WD_FIXTURE_OWNER_DELAY_MS, [ref]$delay) -and $delay -gt 0) {",
            "        Start-Sleep -Milliseconds $delay",
            "    }",
            "    $owned = & $script:WdRealTestBridgeClaimOwner -Claim $Claim -Identity $Identity",
            "    $signal = [string]$env:WD_FIXTURE_OWNER_SIGNAL",
            "    if ($signal) { [System.IO.File]::WriteAllText($signal, '1') }",
            "    return [bool]$owned",
            "}",
            "",
        ]),
        encoding="utf-8",
    )
    return directory


def _stub(directory: Path, body: str) -> Path:
    directory.mkdir(parents=True)
    path = directory / "ClaimLeaseHeartbeat.ps1"
    path.write_text(body, encoding="utf-8")
    return directory


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_an_unexpected_renewal_error_lets_the_same_child_finish(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    _claim(root)
    stub = _stub(tmp_path / "stub", "\n".join([
        "function Get-BridgeSha256Hex { param($Value) return 'synthetic-parent-only' }",
        "function Get-BridgeClaimsDir { param($Root) throw [System.InvalidOperationException]::new('%s') }" % _SECRET,
        "",
    ]))
    result = _run(shell, tmp_path / "run", root, fake_exe, "FULL", bridge_bin=str(stub), extra_env={
        "WD_FAKE_WAIT_RUNNING": str(tmp_path / "run" / "SHORT.running.json"),
        "WD_FAKE_WAIT_BOUND_MS": "20000",
        "WD_FAKE_SLEEP_MS": "500",
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "synthetic-completion",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    meta_path = tmp_path / "run" / "SHORT.json"
    assert meta_path.is_file()
    assert (tmp_path / "run" / "audit" / "short.jsonl").is_file()
    meta = _load(meta_path)
    assert meta["exit_code"] == 0 and meta["renew_stop"] == "renew_error" and meta["renew_count"] == 0
    assert meta["renew_error"] == "System.InvalidOperationException"
    disclosed = "\n".join([
        result.stdout, result.stderr, meta_path.read_text(encoding="utf-8"),
        (tmp_path / "run" / "SHORT.stdout.log").read_text(encoding="utf-8"),
        (tmp_path / "run" / "SHORT.stderr.log").read_text(encoding="utf-8"),
    ])
    assert _SECRET not in disclosed


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_a_helper_failure_before_the_child_still_aborts(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    _claim(root)
    stub = _stub(tmp_path / "stub", "\n".join([
        "function Get-BridgeSha256Hex { param($Value) throw [System.InvalidOperationException]::new('synthetic-before-start') }",
        "",
    ]))
    result = _run(shell, tmp_path / "run", root, fake_exe, "FULL", bridge_bin=str(stub), extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "0",
    })
    assert result.returncode != 0
    assert not (tmp_path / "run" / "SHORT.running.json").exists()
    assert not (tmp_path / "run" / "SHORT.json").exists()


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
@pytest.mark.parametrize("phase", ["full", "FuLl"])
def test_full_phase_spelling_keeps_the_suite_guard(tmp_path: Path, shell: str, fake_exe: Path, phase: str) -> None:
    root = tmp_path / "bridge"
    _claim(root)
    blocked = _run(shell, tmp_path / "blocked", root, fake_exe, phase, test_paths=["one-file"], extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "0", "WD_FAKE_STDOUT": "clean",
    })
    assert blocked.returncode != 0 and "Full suite must target all tests" in blocked.stderr
    assert not (tmp_path / "blocked" / "SHORT.running.json").exists()
    allowed = _run(shell, tmp_path / "allowed", root, fake_exe, phase, extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "0", "WD_FAKE_STDOUT": "clean",
    })
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    meta = _load(tmp_path / "allowed" / "SHORT.json")
    assert meta["phase"] == "FULL" and meta["exit_code"] == 0


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
@pytest.mark.parametrize("phase", ["red", "ReD"])
def test_red_phase_spelling_keeps_the_red_guard(tmp_path: Path, shell: str, fake_exe: Path, phase: str) -> None:
    root = tmp_path / "bridge"
    _claim(root)
    accepted = _run(shell, tmp_path / "accepted", root, fake_exe, phase, extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "1", "WD_FAKE_STDOUT": "1 failed",
    })
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert _load(tmp_path / "accepted" / "SHORT.json")["phase"] == "RED"
    missing = _run(shell, tmp_path / "missing", root, fake_exe, phase, extra_env={
        "WD_FAKE_SLEEP_MS": "0", "WD_FAKE_EXIT": "0", "WD_FAKE_STDOUT": "clean",
    })
    assert missing.returncode != 0 and "Expected RED missing" in missing.stderr
    assert _load(tmp_path / "missing" / "SHORT.json")["phase"] == "RED"
