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
    public static int Main(string[] args) {
        string argsReport = Environment.GetEnvironmentVariable("WD_FAKE_ARGS_REPORT");
        if (!string.IsNullOrEmpty(argsReport)) {
            File.WriteAllText(argsReport, string.Join(" ", args));
        }
        if (Environment.GetEnvironmentVariable("WD_FAKE_IS_GRANDCHILD") == "1") {
            int gSleep;
            if (!int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_SLEEP_MS"), out gSleep) || gSleep <= 0)
                gSleep = 60000;
            Thread.Sleep(gSleep);
            return 0;
        }
        string lcLog = Environment.GetEnvironmentVariable("WD_QUAL_LIFECYCLE_LOG");
        string lcMode = Environment.GetEnvironmentVariable("WD_FAKE_LIFECYCLE_MODE") ?? "";
        if (!string.IsNullOrEmpty(lcLog) && lcMode != "skip") {
            string pluginFile = (args != null && args.Length >= 3) ? args[2] : "";
            string pluginSha = "";
            if (!string.IsNullOrEmpty(pluginFile) && File.Exists(pluginFile)) {
                using (var sha = System.Security.Cryptography.SHA256.Create()) {
                    byte[] hash = sha.ComputeHash(File.ReadAllBytes(pluginFile));
                    var sb = new System.Text.StringBuilder(hash.Length * 2);
                    foreach (byte b in hash) sb.Append(b.ToString("x2"));
                    pluginSha = sb.ToString();
                }
            }
            int pid = System.Diagnostics.Process.GetCurrentProcess().Id;
            if (lcMode == "wrong_path") {
                pluginFile = Path.Combine(Environment.CurrentDirectory, "wd_qualification_progress.py");
            } else if (lcMode == "wrong_sha") {
                pluginSha = new string('0', 64);
            } else if (lcMode == "wrong_pid") {
                pid = pid + 99999;
            }
            string escPath = pluginFile.Replace("\\", "\\\\").Replace("\"", "\\\"");
            string lcDir = Path.GetDirectoryName(lcLog);
            if (!string.IsNullOrEmpty(lcDir)) Directory.CreateDirectory(lcDir);
            var utf8NoBom = new System.Text.UTF8Encoding(false);
            string cfgLine = "{\"event\":\"configure\",\"seq\":1,\"mono_s\":0.0,\"utc\":\"2026-12-11T00:00:00Z\",\"pid\":" + pid.ToString() + ",\"plugin_file\":\"" + escPath + "\",\"plugin_sha256\":\"" + pluginSha + "\"}\n";
            if (lcMode == "configure_not_first") {
                string preLine = "{\"event\":\"session_start\",\"seq\":1,\"mono_s\":0.0,\"utc\":\"2026-12-11T00:00:00Z\"}\n";
                File.WriteAllText(lcLog, preLine + cfgLine, utf8NoBom);
            } else if (lcMode == "duplicate_configure") {
                File.WriteAllText(lcLog, cfgLine + cfgLine, utf8NoBom);
            } else {
                File.WriteAllText(lcLog, cfgLine, utf8NoBom);
            }
        }
        int boundMs;
        if (!int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_WAIT_BOUND_MS"), out boundMs) || boundMs <= 0)
            boundMs = 20000;
        DateTime start = DateTime.UtcNow;
        string running = Environment.GetEnvironmentVariable("WD_FAKE_WAIT_RUNNING");
        if (!string.IsNullOrEmpty(running)) {
            while ((DateTime.UtcNow - start).TotalMilliseconds < boundMs && !File.Exists(running))
                Thread.Sleep(20);
        }
        string grandchildPath = Environment.GetEnvironmentVariable("WD_FAKE_SPAWN_GRANDCHILD_PID_PATH");
        if (!string.IsNullOrEmpty(grandchildPath)) {
            var psi = new System.Diagnostics.ProcessStartInfo();
            psi.FileName = System.Reflection.Assembly.GetExecutingAssembly().Location;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.EnvironmentVariables["WD_FAKE_IS_GRANDCHILD"] = "1";
            psi.EnvironmentVariables["WD_FAKE_SLEEP_MS"] = "60000";
            var gc = System.Diagnostics.Process.Start(psi);
            File.WriteAllText(grandchildPath, gc.Id.ToString());
        }
        string partial = Environment.GetEnvironmentVariable("WD_FAKE_PARTIAL_STDOUT");
        if (!string.IsNullOrEmpty(partial)) {
            Console.Write(partial);
            Console.Out.Flush();
            string emitted = Environment.GetEnvironmentVariable("WD_FAKE_EMITTED_PATH");
            if (!string.IsNullOrEmpty(emitted)) File.WriteAllText(emitted, "1");
        }
        int progressCount;
        int progressIntervalMs;
        if (int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_PROGRESS_COUNT"), out progressCount) && progressCount > 0) {
            if (!int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_PROGRESS_INTERVAL_MS"), out progressIntervalMs) || progressIntervalMs < 0)
                progressIntervalMs = 500;
            bool verboseMode = Environment.GetEnvironmentVariable("WD_FAKE_PROGRESS_VERBOSE") == "1";
            for (int p = 0; p < progressCount; p++) {
                if (p > 0 && progressIntervalMs > 0) Thread.Sleep(progressIntervalMs);
                if (verboseMode) {
                    int pct = ((p + 1) * 100) / progressCount;
                    Console.WriteLine("tests/test_v.py::test_item_" + p.ToString() + " PASSED [" + pct.ToString().PadLeft(3) + "%]");
                } else {
                    Console.Write(".");
                }
                Console.Out.Flush();
            }
            if (!verboseMode) {
                Console.WriteLine();
                Console.Out.Flush();
            }
        }
        int chattyMs;
        if (int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_CHATTY_MS"), out chattyMs) && chattyMs > 0) {
            string chattyText = Environment.GetEnvironmentVariable("WD_FAKE_CHATTY_TEXT");
            if (string.IsNullOrEmpty(chattyText)) chattyText = "still working";
            bool toErr = Environment.GetEnvironmentVariable("WD_FAKE_CHATTY_STDERR") == "1";
            DateTime chatEnd = DateTime.UtcNow.AddMilliseconds(chattyMs);
            while (DateTime.UtcNow < chatEnd) {
                if (toErr) {
                    Console.Error.WriteLine(chattyText);
                    Console.Error.Flush();
                } else {
                    Console.WriteLine(chattyText);
                    Console.Out.Flush();
                }
                Thread.Sleep(150);
            }
        }
        int cpuBurnMs;
        if (int.TryParse(Environment.GetEnvironmentVariable("WD_FAKE_CPU_BURN_MS"), out cpuBurnMs) && cpuBurnMs > 0) {
            var sw = System.Diagnostics.Stopwatch.StartNew();
            long acc = 0;
            while (sw.ElapsedMilliseconds < cpuBurnMs) {
                for (int i = 0; i < 50000; i++) { acc += (i * 31) ^ 7; }
            }
            if (acc == -1) Console.WriteLine(acc);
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
         inherit_bridge: bool = False, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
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
    if extra_args:
        args.extend(extra_args)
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


def _pid_alive(pid: int) -> bool:
    check = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         f"if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{ exit 0 }} else {{ exit 1 }}"],
        capture_output=True, text=True, timeout=15,
    )
    return check.returncode == 0


def _real_python() -> str:
    candidates = []
    where = subprocess.run(["where.exe", "python"], capture_output=True, text=True, timeout=15)
    if where.returncode == 0:
        candidates.extend(line.strip() for line in where.stdout.splitlines() if line.strip())
    py_launcher = subprocess.run(["py", "-0p"], capture_output=True, text=True, timeout=15)
    if py_launcher.returncode == 0:
        for line in py_launcher.stdout.splitlines():
            idx = line.find(":\\")
            if idx > 0:
                candidates.append(line[idx - 1:].strip())
    for cand in candidates:
        if "WindowsApps" not in cand and Path(cand).is_file():
            return cand
    return shutil.which("python") or ""


def _real_python_with_pytest() -> str:
    candidates = []
    first = _real_python()
    if first:
        candidates.append(first)
    for extra in (
        Path(r"C:\Python\project2-master\.venv\Scripts\python.exe"),
        Path(r"C:\Python\project2\.venv\Scripts\python.exe"),
    ):
        if extra.is_file() and str(extra) not in candidates:
            candidates.append(str(extra))
    for cand in candidates:
        probe = subprocess.run([cand, "-c", "import pytest"], capture_output=True, text=True, timeout=15)
        if probe.returncode == 0:
            return cand
    return ""


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_live_partial_line_stdout_is_visible_before_child_exits(tmp_path: Path, shell: str, fake_exe: Path) -> None:
    root = tmp_path / "bridge"
    _claim(root, lease=30)
    run_dir = tmp_path / "run"
    tuple_path = _tuple(run_dir, fake_exe)
    emitted = run_dir / "emitted.signal"
    release = run_dir / "release.signal"
    env = _env({
        "AGENT_BRIDGE_OWNER_TOKEN": TOKEN,
        "WD_FAKE_PARTIAL_STDOUT": "...partial-live",
        "WD_FAKE_EMITTED_PATH": str(emitted),
        "WD_FAKE_WAIT_SIGNAL": str(release),
        "WD_FAKE_WAIT_BOUND_MS": "20000",
        "WD_FAKE_EXIT": "0",
    })
    proc = subprocess.Popen(
        [shutil.which(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(RUNNER), "-Phase", "FULL", "-RunLabel", "SHORT",
         "-TupleFile", str(tuple_path), "-ClaimTaskId", TASK,
         "-OwnerSessionId", SESSION, "-RuntimeRoot", str(root),
         "-BridgeBin", str(BIN), "-RenewIntervalSeconds", "5"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        import time
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not emitted.exists():
            assert proc.poll() is None, proc.communicate()[1]
            time.sleep(0.05)
        assert emitted.exists()
        stdout_log = run_dir / "SHORT.stdout.log"
        live_seen = ""
        poll_deadline = time.monotonic() + 5.0
        while time.monotonic() < poll_deadline:
            if stdout_log.exists():
                live_seen = stdout_log.read_text(encoding="utf-8")
                if live_seen == "...partial-live":
                    break
            time.sleep(0.05)
        assert live_seen == "...partial-live", f"expected live partial line before exit, saw {live_seen!r}"
        assert proc.poll() is None, "child should still be alive when partial line is observed"
    finally:
        release.write_text("go", encoding="utf-8")
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, out + err
    meta = _load(run_dir / "SHORT.json")
    assert meta["timed_out"] is False and meta["stdout_bytes"] == len("...partial-live")


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_idle_timeout_distinguishes_blocked_hang_from_quiet_cpu_and_cleans_only_owned_tree(
    tmp_path: Path, shell: str, fake_exe: Path
) -> None:
    root = tmp_path / "bridge"
    _claim(root, lease=30)

    # Start an unrelated bystander outside the runner's Job Object to prove owned-only cleanup.
    bystander_env = _env({"WD_FAKE_IS_GRANDCHILD": "1", "WD_FAKE_SLEEP_MS": "60000"})
    bystander = subprocess.Popen([str(fake_exe)], env=bystander_env)
    try:
        # 1. Blocked/hung silent child with a spawned grandchild -> idle_timeout + blocked_or_hung + owned tree dead.
        gc_pid_file = tmp_path / "hung" / "grandchild.pid"
        hung = _run(
            shell, tmp_path / "hung", root, fake_exe, "FULL",
            extra_args=["-IdleTimeoutSeconds", "2", "-PerTestTimeoutSeconds", "15"],
            extra_env={
                "WD_FAKE_PARTIAL_STDOUT": "before-hang",
                "WD_FAKE_SPAWN_GRANDCHILD_PID_PATH": str(gc_pid_file),
                "WD_FAKE_SLEEP_MS": "60000",
                "WD_FAKE_EXIT": "0",
            },
        )
        assert hung.returncode != 0
        assert "timed out (idle_timeout)" in hung.stderr
        hung_meta = _load(tmp_path / "hung" / "SHORT.json")
        assert hung_meta["timed_out"] is True
        assert hung_meta["timeout_reason"] == "idle_timeout"
        assert hung_meta["idle_diagnostic"] == "blocked_or_hung"
        assert hung_meta["exit_code"] != 0
        assert hung_meta["tree_cleanup_completed"] is True
        assert hung_meta["active_job_processes_before_cleanup"] >= 2
        assert (tmp_path / "hung" / "SHORT.stdout.log").read_text(encoding="utf-8") == "before-hang"
        gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
        assert not _pid_alive(gc_pid), f"owned grandchild {gc_pid} survived idle timeout cleanup"
        assert bystander.poll() is None and _pid_alive(bystander.pid), "unrelated bystander was harmed"

        # 2. Productive quiet CPU-bound child longer than idle (2s) but shorter than per-test (10s)
        #    MUST NOT be killed as idle -> completes GREEN and records quiet_cpu_extensions!
        productive_cpu = _run(
            shell, tmp_path / "cpu-productive", root, fake_exe, "FULL",
            extra_args=["-IdleTimeoutSeconds", "2", "-PerTestTimeoutSeconds", "10"],
            extra_env={
                "WD_FAKE_PARTIAL_STDOUT": "before-productive-cpu",
                "WD_FAKE_CPU_BURN_MS": "3000",
                "WD_FAKE_EXIT": "0",
            },
        )
        assert productive_cpu.returncode == 0, productive_cpu.stdout + productive_cpu.stderr
        prod_meta = _load(tmp_path / "cpu-productive" / "SHORT.json")
        assert prod_meta["timed_out"] is False
        assert prod_meta["exit_code"] == 0
        assert prod_meta["quiet_cpu_extensions"] >= 1
        assert (tmp_path / "cpu-productive" / "SHORT.stdout.log").read_text(encoding="utf-8") == "before-productive-cpu"
        assert bystander.poll() is None and _pid_alive(bystander.pid), "unrelated bystander was harmed"

        # 3. Runaway quiet CPU spin loop (> per-test 4s) is NOT killed at 2s idle,
        #    but IS terminated cleanly at 4s per_test_timeout with cpu_active_no_test_progress!
        runaway_cpu = _run(
            shell, tmp_path / "cpu-runaway", root, fake_exe, "FULL",
            extra_args=["-IdleTimeoutSeconds", "2", "-PerTestTimeoutSeconds", "4"],
            extra_env={
                "WD_FAKE_PARTIAL_STDOUT": "before-runaway-cpu",
                "WD_FAKE_CPU_BURN_MS": "20000",
                "WD_FAKE_EXIT": "0",
            },
        )
        assert runaway_cpu.returncode != 0
        assert "timed out (per_test_timeout)" in runaway_cpu.stderr
        runaway_meta = _load(tmp_path / "cpu-runaway" / "SHORT.json")
        assert runaway_meta["timed_out"] is True
        assert runaway_meta["timeout_reason"] == "per_test_timeout"
        assert runaway_meta["idle_diagnostic"] == "cpu_active_no_test_progress"
        assert runaway_meta["quiet_cpu_extensions"] >= 1
        assert runaway_meta["tree_cleanup_completed"] is True
        assert (tmp_path / "cpu-runaway" / "SHORT.stdout.log").read_text(encoding="utf-8") == "before-runaway-cpu"
        assert bystander.poll() is None and _pid_alive(bystander.pid), "unrelated bystander was harmed"
    finally:
        bystander.terminate()
        try:
            bystander.wait(timeout=5)
        except subprocess.TimeoutExpired:
            bystander.kill()


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_stdout_dots_and_words_cannot_defeat_per_test_timeout_without_lifecycle(
    tmp_path: Path, shell: str, fake_exe: Path
) -> None:
    root = tmp_path / "bridge"
    _claim(root, lease=30)

    # 1. Exact Lead 5.8s repro: single child emitting "." every 0.65s under 2s per-test limit
    #    MUST time out nonzero (stdout patterns never reset per-test timing!).
    dots = _run(
        shell, tmp_path / "dots", root, fake_exe, "FULL",
        extra_args=["-IdleTimeoutSeconds", "15", "-PerTestTimeoutSeconds", "2"],
        extra_env={
            "WD_FAKE_LIFECYCLE_MODE": "skip",
            "WD_FAKE_PROGRESS_COUNT": "10",
            "WD_FAKE_PROGRESS_INTERVAL_MS": "650",
            "WD_FAKE_EXIT": "0",
        },
    )
    assert dots.returncode != 0
    assert "timed out (per_test_timeout)" in dots.stderr
    dots_meta = _load(tmp_path / "dots" / "SHORT.json")
    assert dots_meta["timed_out"] is True
    assert dots_meta["timeout_reason"] == "per_test_timeout"
    assert dots_meta["lifecycle_seen"] is False
    assert dots_meta["exit_code"] != 0
    assert dots_meta["tree_cleanup_completed"] is True
    assert "." in (tmp_path / "dots" / "SHORT.stdout.log").read_text(encoding="utf-8")

    # 2. Chatty stdout words + spawned grandchild -> per_test_timeout + owned grandchild dead.
    gc_pid_file = tmp_path / "chatty" / "grandchild.pid"
    chatty = _run(
        shell, tmp_path / "chatty", root, fake_exe, "FULL",
        extra_args=["-IdleTimeoutSeconds", "15", "-PerTestTimeoutSeconds", "2"],
        extra_env={
            "WD_FAKE_LIFECYCLE_MODE": "skip",
            "WD_FAKE_SPAWN_GRANDCHILD_PID_PATH": str(gc_pid_file),
            "WD_FAKE_CHATTY_MS": "15000",
            "WD_FAKE_CHATTY_TEXT": "still working without completing",
            "WD_FAKE_EXIT": "0",
        },
    )
    assert chatty.returncode != 0
    assert "timed out (per_test_timeout)" in chatty.stderr
    chatty_meta = _load(tmp_path / "chatty" / "SHORT.json")
    assert chatty_meta["timed_out"] is True
    assert chatty_meta["timeout_reason"] == "per_test_timeout"
    assert chatty_meta["exit_code"] != 0
    assert chatty_meta["tree_cleanup_completed"] is True
    chatty_log = (tmp_path / "chatty" / "SHORT.stdout.log").read_text(encoding="utf-8")
    assert "still working without completing" in chatty_log
    gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
    assert not _pid_alive(gc_pid), f"owned grandchild {gc_pid} survived per-test timeout cleanup"

    # 3. Chatty stderr -> per_test_timeout (stderr resets idle, never test lifecycle).
    chatty_err = _run(
        shell, tmp_path / "chatty-err", root, fake_exe, "FULL",
        extra_args=["-IdleTimeoutSeconds", "15", "-PerTestTimeoutSeconds", "2"],
        extra_env={
            "WD_FAKE_LIFECYCLE_MODE": "skip",
            "WD_FAKE_CHATTY_MS": "15000",
            "WD_FAKE_CHATTY_TEXT": "stderr heartbeat",
            "WD_FAKE_CHATTY_STDERR": "1",
            "WD_FAKE_EXIT": "0",
        },
    )
    assert chatty_err.returncode != 0
    assert "timed out (per_test_timeout)" in chatty_err.stderr
    chatty_err_meta = _load(tmp_path / "chatty-err" / "SHORT.json")
    assert chatty_err_meta["timed_out"] is True and chatty_err_meta["timeout_reason"] == "per_test_timeout"
    assert "stderr heartbeat" in (tmp_path / "chatty-err" / "SHORT.stderr.log").read_text(encoding="utf-8")


def _run_real_pytest(
    shell: str, run_dir: Path, repo: Path, root: Path, py_exe: Path,
    test_paths: list[str], extra_args: list[str], *, extra_addopts: str = "",
) -> subprocess.CompletedProcess[str]:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "audit").mkdir()
    hook_plugin = repo / "hook_plugin_d15.py"
    if not hook_plugin.exists():
        _write(hook_plugin, "\n".join([
            "import os",
            "def pytest_sessionfinish(session, exitstatus):",
            "    p = os.environ.get('WD_D15_HOOK_REPORT')",
            "    if p:",
            "        open(p, 'w', encoding='utf-8').write('{\"kind\":\"summary\",\"refused\":0}\\n')",
            "",
        ]))
    pin = repo / "pin.txt"
    if not pin.exists():
        _write(pin, "pin\n")
    addopts = "-p no:cacheprovider -p hook_plugin_d15"
    if extra_addopts:
        addopts = addopts + " " + extra_addopts
    tuple_path = run_dir / "TUPLE.json"
    tuple_path.write_text(json.dumps({
        "repo": str(repo),
        "head": "real-pytest-fixture",
        "python": str(py_exe),
        "python_sha256": _sha256(py_exe.read_bytes()),
        "material_files": ["pin.txt"],
        "expected_hashes": {"pin.txt": _sha256(pin.read_bytes())},
        "hook_path": str(hook_plugin),
        "hook_sha256": _sha256(hook_plugin.read_bytes()),
        "hook_audit": str(run_dir / "audit"),
        "test_paths": test_paths,
        "basetemp": str(run_dir / "basetemp"),
        "pythonpath": str(repo),
        "pytest_addopts": addopts,
    }), encoding="utf-8")
    args = [
        "-File", str(RUNNER),
        "-Phase", "FOCUSED",
        "-RunLabel", "SHORT",
        "-TupleFile", str(tuple_path),
        "-ClaimTaskId", TASK,
        "-OwnerSessionId", SESSION,
        "-RuntimeRoot", str(root),
        "-BridgeBin", str(BIN),
        "-RenewIntervalSeconds", "5",
        *extra_args,
    ]
    return _ps(shell, args, _env({"AGENT_BRIDGE_OWNER_TOKEN": TOKEN}), timeout=90)


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "collection-fallback"])
def test_startup_deadline_without_lifecycle(
    tmp_path: Path, shell: str, fake_exe: Path, explicit: bool
) -> None:
    root = tmp_path / "bridge"
    claim = _claim(root, lease=30)
    args = ["-IdleTimeoutSeconds", "60", "-PerTestTimeoutSeconds", "45",
            "-CollectionTimeoutSeconds", "30"]
    if explicit:
        args.extend(["-StartupTimeoutSeconds", "2"])
    run_dir = tmp_path / "startup"
    # Both children skip configure. Only the explicit case stays active after
    # startup. Its output must not refresh the startup clock.
    env = {"WD_FAKE_LIFECYCLE_MODE": "skip", "WD_FAKE_EXIT": "0",
           "WD_FAKE_WAIT_RUNNING": str(run_dir / "SHORT.running.json")}
    if explicit:
        env["WD_FAKE_CHATTY_MS"] = env["WD_FAKE_WAIT_BOUND_MS"] = "65000"
        env["WD_FAKE_WAIT_SIGNAL"] = str(run_dir / "never.signal")
    else:
        env["WD_FAKE_WAIT_CLAIM"] = str(claim)
        env["WD_FAKE_WAIT_NEEDLE"] = _load(claim)["last_heartbeat_utc"]
    result = _run(
        shell, run_dir, root, fake_exe, "FULL", extra_args=args,
        extra_env=env,
    )
    assert result.returncode != 0
    meta = _load(run_dir / "SHORT.json")
    assert meta["startup_timeout_seconds"] == (2 if explicit else 30)
    assert meta["collection_timeout_seconds"] == 30
    assert meta["lifecycle_seen"] is False
    assert meta["lifecycle_state"] == "startup"
    assert meta["tree_cleanup_completed"] is True
    assert meta["timed_out"] is explicit
    assert meta["stdout_bytes"] > 0 if explicit else meta["renew_count"] >= 1
    if explicit:
        assert meta["timeout_reason"] == "startup_timeout"
        assert meta["exit_code"] != 0
    else:
        assert not meta["timeout_reason"]
        assert meta["exit_code"] == 0
        assert meta["plugin_provenance_verified"] is False
        assert meta["plugin_provenance_error"] == "missing_configure"


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_startup_clock_is_separate_from_collection(tmp_path: Path, shell: str) -> None:
    # Evaluate only the actual runner's parameter selection and two clock branches.
    # No child jobs, process termination or wall-clock sleeps.
    probe = tmp_path / "clock.ps1"
    _write(probe, r"""
param([string]$Runner)
$ErrorActionPreference = 'Stop'
$tokens = $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Runner, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw $errors[0] }
$source = $ast.Extent.Text
$start = $source.IndexOf('$hasExplicitCollectionTimeout =')
$end = $source.IndexOf('function Get-WdSha256Hex', $start)
$selection = $source.Substring($start, $end - $start)
$start = $source.IndexOf('$collectElapsed = [Math]')
$end = $source.LastIndexOf('} else {', $source.IndexOf('# collected / between_items', $start))
$clock = $source.Substring($start, $end - $start)
$check = [scriptblock]::Create(@'
param([int]$StartupTimeoutSeconds, [int]$CollectionTimeoutSeconds, [int]$PerTestTimeoutSeconds)
$phaseTimedOut = $false
$candidateTimeoutReason = ''
'@ + [Environment]::NewLine + $selection + 'if ($lifecycleState -eq "collecting") {' + $clock + '}' + [Environment]::NewLine + @'
if ($phaseTimedOut -isnot [bool] -or $phaseTimedOut -ne [bool]$candidateTimeoutReason) {
    throw 'phase flag and timeout reason disagree'
}
$candidateTimeoutReason
'@)
$tickFreq = 1000
$child = @{StartTicks=0}
$collectionStartTicks = 4102
$lifecycleState = 'startup'
$nowTicks = 4101
if ((& $check -PerTestTimeoutSeconds 3) -ne 'per_test_timeout') {throw 'legacy item'}
if ((& $check -CollectionTimeoutSeconds 2 -PerTestTimeoutSeconds 15) -ne 'startup_timeout') {throw 'legacy startup'}
$limits = @{StartupTimeoutSeconds=30; CollectionTimeoutSeconds=2; PerTestTimeoutSeconds=3}
if (& $check @limits) {throw 'premature startup'}
$nowTicks = 30000
if ((& $check @limits) -ne 'startup_timeout') {throw 'unbounded startup'}
$lifecycleState = 'collecting'
$nowTicks = 6101
if (& $check @limits) {throw 'premature collection'}
$nowTicks = 6102
if ((& $check @limits) -ne 'collection_timeout') {throw 'collection'}
$limits = @{StartupTimeoutSeconds=2; CollectionTimeoutSeconds=30; PerTestTimeoutSeconds=15}
$lifecycleState = 'startup'
$nowTicks = 1999
if (& $check @limits) {throw 'short startup fired early'}
$nowTicks = 2000
if ((& $check @limits) -ne 'startup_timeout') {throw 'short startup ignored'}
$lifecycleState = 'collecting'
$collectionStartTicks = 1500
$nowTicks = $collectionStartTicks + 29999
if (& $check @limits) {throw 'long collection fired early'}
$nowTicks++
if ((& $check @limits) -ne 'collection_timeout') {throw 'long collection ignored'}

# Run the real idle and phase checks at the same tick with a harmless child.
$start = $source.IndexOf('$effectiveIdleSeconds = [Math]')
$end = $source.IndexOf('if ($renewActive -and', $start)
$loop = $source.Substring($start, $end - $start)
$child = [pscustomobject]@{StartTicks=0}
$child | Add-Member ScriptMethod GetJobCpuTimeMs { 0 }
$child | Add-Member ScriptMethod GetActiveJobProcesses { 1 }
$child | Add-Member ScriptMethod TerminateOwnedTree { $true }
$nowTicks = 2000
$lastIdleActivityTicks = 0
$lifecycleState = 'startup'
$startupBound = 2
$hasExplicitStartupTimeout = $true
$probe = [scriptblock]::Create('param($IdleTimeoutSeconds)
$timeoutReason = ""
do {
' + $loop + '
} while ($false)
if (-not $timedOut -or $renewStop -ne $timeoutReason) {throw "inconsistent timeout"}
$timeoutReason')
if ((& $probe 2) -ne 'idle_timeout') {throw 'idle must win a tie'}
if ((& $probe 3) -ne 'startup_timeout') {throw 'startup must win before idle'}
""")
    result = _ps(shell, ["-File", str(probe), str(RUNNER)], _env())
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_real_pytest_lifecycle_bounds_stuck_chatty_item_passes_two_items_and_distinguishes_collection(
    tmp_path: Path, shell: str
) -> None:
    py_path = _real_python_with_pytest()
    assert py_path, "real non-WindowsApps Python with pytest is required"
    py_exe = Path(py_path)
    root = tmp_path / "bridge"
    _claim(root, lease=30)

    repo = tmp_path / "pytest-repo"
    (repo / "tests").mkdir(parents=True)

    # Bound discovery to the fixture even when pytest temp files live in a checkout.
    _write(repo / "pytest.ini", "[pytest]\n")

    # Budget Python startup separately so the short collection limit tests collection.
    # 1. Single chatty/stuck real pytest item printing "." continuously to raw stdout + spawning grandchild ->
    #    MUST hit per_test_timeout with exact nodeid and clean up owned grandchild!
    gc_pid_file = tmp_path / "real-stuck-gc.pid"
    _write(repo / "tests" / "test_stuck.py", "\n".join([
        "import subprocess, sys, time",
        "def test_single_chatty_dots_item(capsys):",
        f"    gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])",
        f"    open({str(gc_pid_file)!r}, 'w', encoding='utf-8').write(str(gc.pid))",
        "    end = time.monotonic() + 15.0",
        "    with capsys.disabled():",
        "        while time.monotonic() < end:",
        "            sys.stdout.write('.')",
        "            sys.stdout.flush()",
        "            time.sleep(0.2)",
        "",
    ]))
    stuck = _run_real_pytest(
        shell, tmp_path / "real-stuck", repo, root, py_exe,
        ["tests/test_stuck.py"],
        ["-StartupTimeoutSeconds", "30", "-IdleTimeoutSeconds", "15", "-PerTestTimeoutSeconds", "2", "-CollectionTimeoutSeconds", "15"],
    )
    assert stuck.returncode != 0
    assert "timed out (per_test_timeout)" in stuck.stderr
    stuck_meta = _load(tmp_path / "real-stuck" / "SHORT.json")
    assert stuck_meta["timed_out"] is True
    assert stuck_meta["timeout_reason"] == "per_test_timeout"
    assert stuck_meta["lifecycle_seen"] is True
    assert stuck_meta["lifecycle_state"] == "item_running"
    assert stuck_meta["timed_out_nodeid"] == "tests/test_stuck.py::test_single_chatty_dots_item"
    assert stuck_meta["tree_cleanup_completed"] is True
    assert "." in (tmp_path / "real-stuck" / "SHORT.stdout.log").read_text(encoding="utf-8")
    gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
    assert not _pid_alive(gc_pid), f"real pytest grandchild {gc_pid} survived per_test_timeout"

    # 2. Two separate passing items (2.0s + 2.0s = 4.0s total > 3s per-test limit) -> PASSES GREEN!
    _write(repo / "tests" / "test_two_items.py", "\n".join([
        "import time",
        "def test_item_one():",
        "    time.sleep(1.8)",
        "def test_item_two():",
        "    time.sleep(1.8)",
        "",
    ]))
    two_items = _run_real_pytest(
        shell, tmp_path / "real-two", repo, root, py_exe,
        ["tests/test_two_items.py"],
        ["-StartupTimeoutSeconds", "30", "-IdleTimeoutSeconds", "15", "-PerTestTimeoutSeconds", "3", "-CollectionTimeoutSeconds", "15"],
    )
    assert two_items.returncode == 0, two_items.stdout + two_items.stderr
    two_meta = _load(tmp_path / "real-two" / "SHORT.json")
    assert two_meta["timed_out"] is False
    assert two_meta["startup_timeout_seconds"] == 30
    assert two_meta["per_test_timeout_seconds"] == 3
    assert two_meta["exit_code"] == 0
    assert two_meta["lifecycle_seen"] is True
    assert two_meta["collected_items"] == 2
    assert two_meta["completed_items"] == 2

    # 3a. Slow collection (2.6s) + fast test (0.1s) under short PerTestTimeoutSeconds=2 but CollectionTimeoutSeconds=15 ->
    #     distinguished as collection phase and PASSES GREEN!
    _write(repo / "tests" / "test_slow_collect.py", "\n".join([
        "import time",
        "time.sleep(2.6)",
        "def test_fast_after_collect():",
        "    time.sleep(0.1)",
        "",
    ]))
    slow_col = _run_real_pytest(
        shell, tmp_path / "real-slow-collect", repo, root, py_exe,
        ["tests/test_slow_collect.py"],
        ["-StartupTimeoutSeconds", "30", "-IdleTimeoutSeconds", "15", "-PerTestTimeoutSeconds", "2", "-CollectionTimeoutSeconds", "15"],
    )
    assert slow_col.returncode == 0, slow_col.stdout + slow_col.stderr
    slow_col_meta = _load(tmp_path / "real-slow-collect" / "SHORT.json")
    assert slow_col_meta["timed_out"] is False
    assert slow_col_meta["lifecycle_seen"] is True
    assert slow_col_meta["collected_items"] == 1
    assert slow_col_meta["completed_items"] == 1
    assert slow_col_meta["collection_duration_seconds"] >= 2.0

    # 3b. Hung collection printing output continuously under CollectionTimeoutSeconds=2 ->
    #     fires distinct collection_timeout (NOT idle_timeout, NOT per_test_timeout)!
    _write(repo / "tests" / "test_hung_collect.py", "\n".join([
        "import sys, time",
        "for _ in range(50):",
        "    sys.__stdout__.write('collecting\\n')",
        "    sys.__stdout__.flush()",
        "    time.sleep(0.2)",
        "def test_never_reached():",
        "    assert True",
        "",
    ]))
    hung_col = _run_real_pytest(
        shell, tmp_path / "real-hung-collect", repo, root, py_exe,
        ["tests/test_hung_collect.py"],
        ["-StartupTimeoutSeconds", "30", "-IdleTimeoutSeconds", "15", "-PerTestTimeoutSeconds", "15", "-CollectionTimeoutSeconds", "2"],
        extra_addopts="-s",
    )
    assert hung_col.returncode != 0
    assert "timed out (collection_timeout)" in hung_col.stderr
    hung_col_meta = _load(tmp_path / "real-hung-collect" / "SHORT.json")
    assert hung_col_meta["startup_timeout_seconds"] == 30
    assert hung_col_meta["collection_timeout_seconds"] == 2
    assert hung_col_meta["timed_out"] is True
    assert hung_col_meta["timeout_reason"] == "collection_timeout"
    assert hung_col_meta["lifecycle_state"] == "collecting"
    assert hung_col_meta["tree_cleanup_completed"] is True
    assert "collecting" in (tmp_path / "real-hung-collect" / "SHORT.stdout.log").read_text(encoding="utf-8")


def _build_selector_repo(base: Path) -> Path:
    repo = base / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / "tests" / "tools").mkdir(parents=True)
    shutil.copyfile(REPO / "tools" / "select_affected_tests.py", repo / "tools" / "select_affected_tests.py")
    _write(repo / "tools" / "mod_a.py", "VALUE = 1\n")
    _write(repo / "tests" / "tools" / "test_mod_a.py", "from tools import mod_a\ndef test_a(): assert mod_a.VALUE == 1\n")
    for idx in range(1, 7):
        _write(repo / "tests" / "tools" / f"test_narrow_{idx}.py", f"def test_{idx}(): assert True\n")
    _write(repo / "tests" / "conftest.py", "# broad impact\n")
    _write(repo / "pin.txt", "pin\n")
    _write(repo / "hook.py", "hook\n")
    return repo


def _run_tiered(
    shell: str, run_dir: Path, repo: Path, root: Path, exe: Path, phase: str,
    extra_args: list[str], *, selector_py: str, test_paths: list[str] | None = None,
    tuple_extra: dict | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "audit").mkdir()
    args_report = run_dir / "child-args.txt"
    tuple_path = run_dir / "TUPLE.json"
    tuple_body = {
        "repo": str(repo),
        "head": "fixture",
        "python": str(exe),
        "python_sha256": _sha256(exe.read_bytes()),
        "material_files": ["pin.txt"],
        "expected_hashes": {"pin.txt": _sha256((repo / "pin.txt").read_bytes())},
        "hook_path": str(repo / "hook.py"),
        "hook_sha256": _sha256((repo / "hook.py").read_bytes()),
        "hook_audit": str(run_dir / "audit"),
        "test_paths": test_paths or ["tests"],
        "basetemp": str(run_dir / "basetemp"),
        "pythonpath": str(repo),
        "pytest_addopts": "-p no:cacheprovider",
    }
    if tuple_extra:
        tuple_body.update(tuple_extra)
    tuple_path.write_text(json.dumps(tuple_body), encoding="utf-8")
    args = [
        "-File", str(RUNNER),
        "-Phase", phase,
        "-RunLabel", "SHORT",
        "-TupleFile", str(tuple_path),
        "-ClaimTaskId", TASK,
        "-OwnerSessionId", SESSION,
        "-RuntimeRoot", str(root),
        "-BridgeBin", str(BIN),
        "-RenewIntervalSeconds", "5",
        "-SelectorPython", selector_py,
        *extra_args,
    ]
    res = _ps(shell, args, _env({
        "AGENT_BRIDGE_OWNER_TOKEN": TOKEN,
        "WD_FAKE_ARGS_REPORT": str(args_report),
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "tiered-ok",
    }), timeout=90)
    return res, args_report


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_two_tier_selector_narrows_1_to_5_files_and_escalates_broad_count_or_explicit_batch(
    tmp_path: Path, shell: str, fake_exe: Path
) -> None:
    sel_py = _real_python()
    assert sel_py, "real python executable required for selector test"
    root = tmp_path / "bridge"
    _claim(root, lease=30)
    repo = _build_selector_repo(tmp_path)

    # 1. Narrow 1-file change -> FOCUSED targeting only the selected affected test.
    narrow, narrow_args = _run_tiered(
        shell, tmp_path / "narrow", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFiles", "tools/mod_a.py"], selector_py=sel_py,
    )
    assert narrow.returncode == 0, narrow.stdout + narrow.stderr
    narrow_meta = _load(tmp_path / "narrow" / "SHORT.json")
    assert narrow_meta["requested_phase"] == "FOCUSED"
    assert narrow_meta["phase"] == "FOCUSED"
    assert narrow_meta["test_paths"] == ["tests/tools/test_mod_a.py"]
    assert narrow_meta["tier_decision"]["mode"] == "focused"
    assert narrow_meta["tier_decision"]["selector_invoked"] is True
    assert narrow_meta["tier_decision"]["selector_full_suite"] is False
    assert "test_mod_a.py" in narrow_args.read_text(encoding="utf-8")

    # 2. Broad-impact file (conftest.py) -> fail-closed escalation to FULL.
    broad, broad_args = _run_tiered(
        shell, tmp_path / "broad", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFiles", "tests/conftest.py"], selector_py=sel_py,
    )
    assert broad.returncode == 0, broad.stdout + broad.stderr
    broad_meta = _load(tmp_path / "broad" / "SHORT.json")
    assert broad_meta["requested_phase"] == "FOCUSED"
    assert broad_meta["phase"] == "FULL"
    assert broad_meta["test_paths"] == ["tests"]
    assert broad_meta["tier_decision"]["mode"] == "escalated_full"
    assert "broad-impact" in broad_meta["tier_decision"]["escalation_reason"]
    assert str(repo / "tests") in broad_args.read_text(encoding="utf-8")

    # 3. >5 changed files (6 narrow test files) -> escalates to FULL without under-running.
    six_files = [f"tests/tools/test_narrow_{i}.py" for i in range(1, 7)]
    six_run, _ = _run_tiered(
        shell, tmp_path / "six-real", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFiles", ",".join(six_files)], selector_py=sel_py,
    )
    assert six_run.returncode == 0, six_run.stdout + six_run.stderr
    six_meta = _load(tmp_path / "six-real" / "SHORT.json")
    assert six_meta["phase"] == "FULL"
    assert six_meta["test_paths"] == ["tests"]
    assert six_meta["tier_decision"]["mode"] == "escalated_full"
    assert "changed_file_count_exceeded" in six_meta["tier_decision"]["escalation_reason"]

    # 4. Explicit batch -> escalates even a single narrow file to FULL.
    batch, _ = _run_tiered(
        shell, tmp_path / "batch", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFiles", "tools/mod_a.py", "-ExplicitBatch"], selector_py=sel_py,
    )
    assert batch.returncode == 0, batch.stdout + batch.stderr
    batch_meta = _load(tmp_path / "batch" / "SHORT.json")
    assert batch_meta["phase"] == "FULL"
    assert batch_meta["test_paths"] == ["tests"]
    assert batch_meta["tier_decision"]["explicit_batch"] is True
    assert batch_meta["tier_decision"]["escalation_reason"] == "explicit_batch"

    # 5. Legacy FOCUSED caller without selector flags preserves tuple test_paths verbatim.
    legacy, legacy_args = _run_tiered(
        shell, tmp_path / "legacy", repo, root, fake_exe, "FOCUSED",
        [], selector_py=sel_py, test_paths=["tests/tools/test_mod_a.py"],
    )
    assert legacy.returncode == 0, legacy.stdout + legacy.stderr
    legacy_meta = _load(tmp_path / "legacy" / "SHORT.json")
    assert legacy_meta["phase"] == "FOCUSED"
    assert legacy_meta["test_paths"] == ["tests/tools/test_mod_a.py"]
    assert legacy_meta["tier_decision"]["mode"] == "focused_explicit_paths"
    assert legacy_meta["tier_decision"]["selector_invoked"] is False
    assert "test_mod_a.py" in legacy_args.read_text(encoding="utf-8")

    # 6. Unsafe -ChangedFromGit flag injection fails closed before child starts.
    bad_ref, _ = _run_tiered(
        shell, tmp_path / "bad-ref", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFromGit", "--output=evil"], selector_py=sel_py,
    )
    assert bad_ref.returncode != 0 and "Invalid -ChangedFromGit ref" in bad_ref.stderr
    assert not (tmp_path / "bad-ref" / "SHORT.running.json").exists()

    # 7. Real small-PR git diff invocation (-ChangedFromGit AND TUPLE.json changed_from_git fallback).
    git = shutil.which("git")
    assert git, "git is required for -ChangedFromGit test"
    git_env = _env({"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})
    for cmd in (
        [git, "-C", str(repo), "init"],
        [git, "-C", str(repo), "add", "."],
        [git, "-C", str(repo), "commit", "-m", "base"],
    ):
        r = subprocess.run(cmd, env=git_env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stdout + r.stderr
    base_sha = subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=15).strip()
    _write(repo / "tools" / "mod_a.py", "VALUE = 2\n")
    for cmd in (
        [git, "-C", str(repo), "add", "tools/mod_a.py"],
        [git, "-C", str(repo), "commit", "-m", "small PR"],
    ):
        r = subprocess.run(cmd, env=git_env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stdout + r.stderr

    pr_sha = subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=15).strip()

    # 7a. CLI -ChangedFromGit <base_sha> takes FOCUSED tier with only tests/tools/test_mod_a.py.
    git_cli, git_cli_args = _run_tiered(
        shell, tmp_path / "git-cli", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFromGit", base_sha], selector_py=sel_py, tuple_extra={"head": pr_sha},
    )
    assert git_cli.returncode == 0, git_cli.stdout + git_cli.stderr
    git_cli_meta = _load(tmp_path / "git-cli" / "SHORT.json")
    assert git_cli_meta["phase"] == "FOCUSED"
    assert git_cli_meta["test_paths"] == ["tests/tools/test_mod_a.py"]
    assert git_cli_meta["tier_decision"]["changed_files"] == ["tools/mod_a.py"]
    assert "test_mod_a.py" in git_cli_args.read_text(encoding="utf-8")

    # 7b. Existing automation style (TUPLE.json changed_from_git without extra CLI args) ALSO takes FOCUSED tier!
    git_tuple, git_tuple_args = _run_tiered(
        shell, tmp_path / "git-tuple", repo, root, fake_exe, "FOCUSED",
        [], selector_py=sel_py, tuple_extra={"head": pr_sha, "changed_from_git": base_sha},
    )
    assert git_tuple.returncode == 0, git_tuple.stdout + git_tuple.stderr
    git_tuple_meta = _load(tmp_path / "git-tuple" / "SHORT.json")
    assert git_tuple_meta["phase"] == "FOCUSED"
    assert git_tuple_meta["test_paths"] == ["tests/tools/test_mod_a.py"]
    assert "test_mod_a.py" in git_tuple_args.read_text(encoding="utf-8")

    # 7c. Adding broad-impact conftest.py to the PR commit escalates -ChangedFromGit fail-closed to FULL.
    _write(repo / "tests" / "conftest.py", "# broad change\n")
    for cmd in (
        [git, "-C", str(repo), "add", "tests/conftest.py"],
        [git, "-C", str(repo), "commit", "-m", "broad change"],
    ):
        r = subprocess.run(cmd, env=git_env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stdout + r.stderr
    broad_sha = subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=15).strip()
    git_broad, _ = _run_tiered(
        shell, tmp_path / "git-broad", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFromGit", base_sha], selector_py=sel_py, tuple_extra={"head": broad_sha},
    )
    assert git_broad.returncode == 0, git_broad.stdout + git_broad.stderr
    git_broad_meta = _load(tmp_path / "git-broad" / "SHORT.json")
    assert git_broad_meta["phase"] == "FULL"
    # 7d. Uncommitted working-tree changes fail-closed escalate -ChangedFromGit to FULL.
    _write(repo / "tools" / "uncommitted.py", "DIRTY = True\n")
    git_dirty, _ = _run_tiered(
        shell, tmp_path / "git-dirty", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFromGit", base_sha], selector_py=sel_py, tuple_extra={"head": broad_sha},
    )
    assert git_dirty.returncode == 0, git_dirty.stdout + git_dirty.stderr
    git_dirty_meta = _load(tmp_path / "git-dirty" / "SHORT.json")
    assert git_dirty_meta["phase"] == "FULL"
    assert git_dirty_meta["test_paths"] == ["tests"]
    assert git_dirty_meta["tier_decision"]["escalation_reason"] == "uncommitted_changes_present"


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_focused_selector_drops_inherited_bridge_env_and_records_provenance(
    tmp_path: Path, shell: str, fake_exe: Path
) -> None:
    sel_py = _real_python()
    assert sel_py, "real python executable required for selector env isolation test"
    root = tmp_path / "bridge"
    _claim(root, lease=30)
    repo = _build_selector_repo(tmp_path)
    sel_env_report = tmp_path / "selector-env.txt"
    probe_selector = repo / "tools" / "select_affected_tests.py"
    probe_selector.write_text(
        "\n".join([
            "import json, os",
            f"keys = {list(_CHILD_ENV_FORBIDDEN)!r}",
            "lines = [f'{k}={1 if os.environ.get(k) else 0}' for k in keys]",
            f"open({str(sel_env_report)!r}, 'w', encoding='utf-8').write('\\n'.join(lines) + '\\n')",
            "print(json.dumps({'full_suite': False, 'tests': ['tests/tools/test_mod_a.py'], 'reason': 'affected-only'}))",
            "",
        ]),
        encoding="utf-8",
    )
    expected_sel_sha = _sha256(probe_selector.read_bytes())

    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "audit").mkdir()
    tuple_path = run_dir / "TUPLE.json"
    tuple_path.write_text(json.dumps({
        "repo": str(repo),
        "head": "fixture",
        "python": str(fake_exe),
        "python_sha256": _sha256(fake_exe.read_bytes()),
        "material_files": ["pin.txt"],
        "expected_hashes": {"pin.txt": _sha256((repo / "pin.txt").read_bytes())},
        "hook_path": str(repo / "hook.py"),
        "hook_sha256": _sha256((repo / "hook.py").read_bytes()),
        "hook_audit": str(run_dir / "audit"),
        "test_paths": ["tests"],
        "basetemp": str(run_dir / "basetemp"),
        "pythonpath": str(repo),
        "pytest_addopts": "-p no:cacheprovider",
    }), encoding="utf-8")

    module_path = os.environ.get("PSModulePath", "")
    module_path = module_path + ";fixture-selector-modules" if module_path else "fixture-selector-modules"
    args = [
        "-File", str(RUNNER),
        "-Phase", "FOCUSED",
        "-RunLabel", "SHORT",
        "-TupleFile", str(tuple_path),
        "-ClaimTaskId", TASK,
        "-OwnerSessionId", SESSION,
        "-RuntimeRoot", str(root),
        "-BridgeBin", str(BIN),
        "-RenewIntervalSeconds", "5",
        "-SelectorPython", sel_py,
        "-ChangedFiles", "tools/mod_a.py",
    ]
    res = _ps(shell, args, _env({
        "AGENT_BRIDGE_OWNER_TOKEN": TOKEN,
        "AGENT_BRIDGE_SENTINEL": "fixture-agent",
        "WD_BRIDGE_BIN": "fixture-bin-env",
        "WD_BRIDGE_SENTINEL": "fixture-bridge",
        "WD_PAIRED_WAKE_SENTINEL": "fixture-wake",
        "WD_REBOOT_EXPECTED_MANIFEST_HASH": "fixture-manifest",
        "PSModulePath": module_path,
        "WD_FAKE_EXIT": "0",
        "WD_FAKE_STDOUT": "selector-isolated",
    }), timeout=90)
    assert res.returncode == 0, res.stdout + res.stderr
    seen = dict(line.split("=", 1) for line in sel_env_report.read_text(encoding="utf-8").splitlines())
    assert [seen[name] for name in _CHILD_ENV_FORBIDDEN] == ["0"] * len(_CHILD_ENV_FORBIDDEN), seen
    meta = _load(run_dir / "SHORT.json")
    assert meta["phase"] == "FOCUSED"
    assert meta["tier_decision"]["selector_python"] == sel_py
    assert meta["tier_decision"]["selector_script_sha256"] == expected_sel_sha
    assert meta["exit_code_captured"] is True
    assert meta["stdout_pump_error"] == "" and meta["stderr_pump_error"] == ""


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_real_pytest_loads_reviewed_lifecycle_plugin_despite_repo_root_shadow_and_isolates_nested_pytest(
    tmp_path: Path, shell: str
) -> None:
    py_path = _real_python_with_pytest()
    assert py_path, "real non-WindowsApps Python with pytest is required"
    py_exe = Path(py_path)
    root = tmp_path / "bridge"
    _claim(root, lease=30)

    repo = tmp_path / "shadow-repo"
    (repo / "tests").mkdir(parents=True)
    nested_dir = tmp_path / "nested-pytest"
    nested_dir.mkdir(parents=True)
    # Keep nested collection out of the parent checkout and sibling pytest temp trees.
    _write(nested_dir / "pytest.ini", "[pytest]\n")
    _write(nested_dir / "test_nested_ok.py", "def test_inner():\n    assert 1 + 1 == 2\n")

    # Benign repo-root module proving normal cwd (sys.path[0]) imports remain intact for SUT tests.
    _write(repo / "repo_local_helper.py", "EXPECTED_ANSWER = 42\n")

    # Benign shadowing module at repo root + pyproject.toml pythonpath=['.'] that WOULD have
    # shadowed PYTHONPATH under 'python -m pytest -p wd_qualification_progress'.
    shadow_marker = tmp_path / "shadow-imported.txt"
    _write(repo / "pyproject.toml", "[tool.pytest.ini_options]\npythonpath = [\".\"]\n")
    _write(repo / "wd_qualification_progress.py", "\n".join([
        f"open({str(shadow_marker)!r}, 'w', encoding='utf-8').write('shadowed')",
        "def pytest_configure(config):",
        "    pass",
        "",
    ]))

    _write(repo / "tests" / "test_shadow_and_nested.py", "\n".join([
        "import os, subprocess, sys",
        "import repo_local_helper",
        "import wd_qualification_progress as loaded_plugin",
        "def test_provenance_and_nested_isolation(tmp_path):",
        "    assert repo_local_helper.EXPECTED_ANSWER == 42",
        "    assert 'WD_QUAL_LIFECYCLE_LOG' not in os.environ",
        f"    assert os.path.normcase(os.path.abspath(loaded_plugin.__file__)) != os.path.normcase({str(repo / 'wd_qualification_progress.py')!r})",
        f"    inner = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '--confcutdir', {str(nested_dir)!r}, {str(nested_dir / 'test_nested_ok.py')!r}, '--basetemp', str(tmp_path / 'inner_bt')], capture_output=True, text=True, timeout=30)",
        "    assert inner.returncode == 0, inner.stdout + inner.stderr",
        "",
    ]))

    res = _run_real_pytest(
        shell, tmp_path / "shadow-run", repo, root, py_exe,
        ["tests/test_shadow_and_nested.py"],
        ["-IdleTimeoutSeconds", "30", "-PerTestTimeoutSeconds", "30", "-CollectionTimeoutSeconds", "30"],
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not shadow_marker.exists(), "repo-root wd_qualification_progress.py shadowed the runner plugin"

    reviewed_plugin = (REPO / "tools" / "windows" / "wd_qualification_progress.py").resolve()
    reviewed_sha = _sha256(reviewed_plugin.read_bytes())
    meta = _load(tmp_path / "shadow-run" / "SHORT.json")
    assert meta["plugin_provenance_verified"] is True
    assert meta["plugin_provenance_error"] == ""
    assert Path(meta["actual_plugin_path"]).resolve() == reviewed_plugin
    assert Path(meta["progress_plugin_path"]).resolve() == reviewed_plugin
    assert meta["actual_plugin_sha256"] == reviewed_sha
    assert meta["progress_plugin_sha256"] == reviewed_sha
    assert meta["configure_pid"] > 0
    assert meta["collected_items"] == 1
    assert meta["completed_items"] == 1

    lc_path = Path(meta["lifecycle_log"])
    rows = [json.loads(line) for line in lc_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))
    assert [row["event"] for row in rows] == [
        "configure",
        "session_start",
        "collection_start",
        "collection_finish",
        "item_start",
        "item_finish",
        "session_finish",
    ]
    assert rows[0]["pid"] == meta["configure_pid"]
    assert Path(rows[0]["plugin_file"]).resolve() == reviewed_plugin
    assert rows[0]["plugin_sha256"] == reviewed_sha
    assert rows[4]["nodeid"] == "tests/test_shadow_and_nested.py::test_provenance_and_nested_isolation"
    assert rows[5]["nodeid"] == "tests/test_shadow_and_nested.py::test_provenance_and_nested_isolation"
    assert rows[6]["exitstatus"] == 0

    # Also verify Windows venv\Scripts\python.exe (venvlauncher.exe -> inner python.exe child PID
    # inside the owned Win32 Job Object) passes kernel Job-Object PID provenance verification.
    venv_dir = tmp_path / "fast-venv"
    venv_build = subprocess.run(
        [str(py_exe), "-m", "venv", "--without-pip", "--system-site-packages", str(venv_dir)],
        capture_output=True, text=True, timeout=30,
    )
    assert venv_build.returncode == 0, venv_build.stdout + venv_build.stderr
    venv_py = venv_dir / "Scripts" / "python.exe"
    assert venv_py.is_file()
    venv_res = _run_real_pytest(
        shell, tmp_path / "shadow-venv-run", repo, root, venv_py,
        ["tests/test_shadow_and_nested.py"],
        ["-IdleTimeoutSeconds", "30", "-PerTestTimeoutSeconds", "30", "-CollectionTimeoutSeconds", "30"],
    )
    assert venv_res.returncode == 0, venv_res.stdout + venv_res.stderr
    assert not shadow_marker.exists()
    venv_meta = _load(tmp_path / "shadow-venv-run" / "SHORT.json")
    assert venv_meta["plugin_provenance_verified"] is True
    assert venv_meta["plugin_provenance_error"] == ""
    assert Path(venv_meta["actual_plugin_path"]).resolve() == reviewed_plugin
    assert venv_meta["actual_plugin_sha256"] == reviewed_sha
    assert venv_meta["configure_pid"] > 0
    assert venv_meta["collected_items"] == 1 and venv_meta["completed_items"] == 1


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_runner_fails_closed_on_unknown_or_mismatched_plugin_provenance(
    tmp_path: Path, shell: str, fake_exe: Path
) -> None:
    root = tmp_path / "bridge"
    _claim(root, lease=30)

    cases = [
        ("skip", "missing_configure"),
        ("wrong_path", "plugin_path_mismatch"),
        ("wrong_sha", "plugin_sha256_mismatch"),
        ("wrong_pid", "configure_pid_mismatch"),
        ("configure_not_first", "configure_not_first"),
        ("duplicate_configure", "duplicate_configure"),
    ]
    for mode, expected_err in cases:
        run_dir = tmp_path / f"prov-{mode}"
        # Create a repo-root file so wrong_path points to an existing leaf on disk and still fails closed.
        if mode == "wrong_path":
            (run_dir / "repo").mkdir(parents=True, exist_ok=True)
            _write(run_dir / "repo" / "wd_qualification_progress.py", "# unreviewed repo copy\n")
        res = _run(
            shell, run_dir, root, fake_exe, "FULL",
            extra_env={
                "WD_FAKE_LIFECYCLE_MODE": mode,
                "WD_FAKE_STDOUT": f"exit-zero-{mode}",
                "WD_FAKE_EXIT": "0",
            },
        )
        assert res.returncode != 0, f"mode={mode} unexpectedly succeeded: {res.stdout}\n{res.stderr}"
        assert f"Lifecycle plugin provenance unverified ({expected_err})" in res.stderr, (mode, res.stderr)
        meta = _load(run_dir / "SHORT.json")
        assert meta["exit_code"] == 0
        assert meta["plugin_provenance_verified"] is False
        assert meta["plugin_provenance_error"] == expected_err


def _init_git_selector_repo(tmp_path: Path) -> tuple[Path, str, dict[str, str], str]:
    git = shutil.which("git")
    assert git, "git is required"
    repo = _build_selector_repo(tmp_path)
    _write(repo / "tools" / "__init__.py", "")
    git_env = _env({
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    })
    for cmd in (
        [git, "-C", str(repo), "init"],
        [git, "-C", str(repo), "add", "."],
        [git, "-C", str(repo), "commit", "-m", "base"],
    ):
        r = subprocess.run(cmd, env=git_env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stdout + r.stderr
    base_sha = subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=15).strip()
    return repo, git, git_env, base_sha


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_focused_git_diff_includes_renamed_away_path_so_old_importer_test_is_selected(
    tmp_path: Path, shell: str, fake_exe: Path
) -> None:
    sel_py = _real_python_with_pytest()
    assert sel_py, "real non-WindowsApps Python with pytest is required"
    py_exe = Path(sel_py)
    root = tmp_path / "bridge"
    _claim(root, lease=30)
    repo, git, git_env, base_sha = _init_git_selector_repo(tmp_path)

    # Rename tools/mod_a.py -> tools/mod_b.py and add test_mod_b.py, while test_mod_a.py still imports tools.mod_a!
    r_mv = subprocess.run([git, "-C", str(repo), "mv", "tools/mod_a.py", "tools/mod_b.py"], env=git_env, capture_output=True, text=True, timeout=30)
    assert r_mv.returncode == 0, r_mv.stdout + r_mv.stderr
    _write(repo / "tests" / "tools" / "test_mod_b.py", "from tools import mod_b\ndef test_b(): assert mod_b.VALUE == 1\n")
    for cmd in (
        [git, "-C", str(repo), "add", "-A"],
        [git, "-C", str(repo), "commit", "-m", "rename mod_a to mod_b without updating test_mod_a"],
    ):
        r = subprocess.run(cmd, env=git_env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stdout + r.stderr
    rename_sha = subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=15).strip()

    # 1. Tier selection MUST include both renamed-away tools/mod_a.py and new tools/mod_b.py,
    #    selecting BOTH tests/tools/test_mod_a.py and tests/tools/test_mod_b.py.
    res, args_report = _run_tiered(
        shell, tmp_path / "rename-tier", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFromGit", base_sha], selector_py=sel_py, tuple_extra={"head": rename_sha},
    )
    assert res.returncode == 0, res.stdout + res.stderr
    meta = _load(tmp_path / "rename-tier" / "SHORT.json")
    assert meta["phase"] == "FOCUSED"
    assert "tools/mod_a.py" in meta["tier_decision"]["changed_files"]
    assert "tools/mod_b.py" in meta["tier_decision"]["changed_files"]
    assert "tests/tools/test_mod_a.py" in meta["test_paths"]
    assert "tests/tools/test_mod_b.py" in meta["test_paths"]
    assert "test_mod_a.py" in args_report.read_text(encoding="utf-8")

    # 2. Real pytest FOCUSED run catches the broken tools.mod_a import instead of passing false-green!
    hook_plugin = tmp_path / "ext_hook" / "hook_plugin_d15.py"
    hook_plugin.parent.mkdir(parents=True, exist_ok=True)
    _write(hook_plugin, "\n".join([
        "import os",
        "def pytest_sessionfinish(session, exitstatus):",
        "    p = os.environ.get('WD_D15_HOOK_REPORT')",
        "    if p:",
        "        open(p, 'w', encoding='utf-8').write('{\"kind\":\"summary\",\"refused\":0}\\n')",
        "",
    ]))
    real_dir = tmp_path / "rename-real-pytest"
    real_dir.mkdir(parents=True, exist_ok=True)
    (real_dir / "audit").mkdir()
    real_tuple = real_dir / "TUPLE.json"
    real_tuple.write_text(json.dumps({
        "repo": str(repo),
        "head": rename_sha,
        "python": str(py_exe),
        "python_sha256": _sha256(py_exe.read_bytes()),
        "material_files": ["pin.txt"],
        "expected_hashes": {"pin.txt": _sha256((repo / "pin.txt").read_bytes())},
        "hook_path": str(hook_plugin),
        "hook_sha256": _sha256(hook_plugin.read_bytes()),
        "hook_audit": str(real_dir / "audit"),
        "test_paths": ["tests"],
        "basetemp": str(real_dir / "basetemp"),
        "pythonpath": f"{hook_plugin.parent};{repo}",
        "pytest_addopts": "-p no:cacheprovider -p hook_plugin_d15",
    }), encoding="utf-8")
    real_res = _ps(shell, [
        "-File", str(RUNNER),
        "-Phase", "FOCUSED",
        "-RunLabel", "SHORT",
        "-TupleFile", str(real_tuple),
        "-ClaimTaskId", TASK,
        "-OwnerSessionId", SESSION,
        "-RuntimeRoot", str(root),
        "-BridgeBin", str(BIN),
        "-RenewIntervalSeconds", "5",
        "-SelectorPython", sel_py,
        "-ChangedFromGit", base_sha,
    ], _env({"AGENT_BRIDGE_OWNER_TOKEN": TOKEN}), timeout=90)
    assert real_res.returncode != 0, "FOCUSED falsely passed green when renamed-away module broke test_mod_a.py"
    real_meta = _load(real_dir / "SHORT.json")
    assert "tests/tools/test_mod_a.py" in real_meta["test_paths"]
    assert real_meta["exit_code"] != 0


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_runner_refuses_checkout_head_mismatch_before_child_starts_and_records_verified_head(
    tmp_path: Path, shell: str, fake_exe: Path
) -> None:
    sel_py = _real_python()
    assert sel_py, "real python required"
    root = tmp_path / "bridge"
    _claim(root, lease=30)
    repo, git, git_env, commit_a = _init_git_selector_repo(tmp_path)

    _write(repo / "tools" / "mod_a.py", "VALUE = 2\n")
    for cmd in (
        [git, "-C", str(repo), "add", "tools/mod_a.py"],
        [git, "-C", str(repo), "commit", "-m", "commit B"],
    ):
        r = subprocess.run(cmd, env=git_env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stdout + r.stderr
    commit_b = subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=15).strip()
    assert commit_a != commit_b

    # 1. FOCUSED run with checkout at commit_b but tuple.head == commit_a MUST fail closed before child starts.
    mismatch_foc, foc_args = _run_tiered(
        shell, tmp_path / "mismatch-focused", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFromGit", commit_a], selector_py=sel_py, tuple_extra={"head": commit_a},
    )
    assert mismatch_foc.returncode != 0
    assert "does not match tuple.head" in mismatch_foc.stderr
    assert not foc_args.exists(), "child process started despite checkout HEAD != tuple.head"
    assert not (tmp_path / "mismatch-focused" / "SHORT.running.json").exists()
    assert not (tmp_path / "mismatch-focused" / "SHORT.json").exists()

    # 2. FULL run on a git checkout with tuple.head == commit_a != commit_b ALSO fails closed before child starts.
    mismatch_full, full_args = _run_tiered(
        shell, tmp_path / "mismatch-full", repo, root, fake_exe, "FULL",
        [], selector_py=sel_py, tuple_extra={"head": commit_a},
    )
    assert mismatch_full.returncode != 0
    assert "does not match tuple.head" in mismatch_full.stderr
    assert not full_args.exists()
    assert not (tmp_path / "mismatch-full" / "SHORT.json").exists()

    # 3. Matching tuple.head == commit_b succeeds and records verified actual commit SHA.
    matched, _ = _run_tiered(
        shell, tmp_path / "matched-focused", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFromGit", commit_a], selector_py=sel_py, tuple_extra={"head": commit_b},
    )
    assert matched.returncode == 0, matched.stdout + matched.stderr
    matched_meta = _load(tmp_path / "matched-focused" / "SHORT.json")
    assert matched_meta["head"] == commit_b
    assert matched_meta["verified_head"] == commit_b
    assert matched_meta["tuple_head"] == commit_b
    assert matched_meta["head_verified"] is True


@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: s.split(".")[0])
def test_focused_git_status_catches_untracked_files_even_when_git_config_hides_untracked(
    tmp_path: Path, shell: str, fake_exe: Path
) -> None:
    sel_py = _real_python()
    assert sel_py, "real python required"
    root = tmp_path / "bridge"
    _claim(root, lease=30)
    repo, git, git_env, commit_a = _init_git_selector_repo(tmp_path)

    _write(repo / "tools" / "mod_a.py", "VALUE = 3\n")
    for cmd in (
        [git, "-C", str(repo), "add", "tools/mod_a.py"],
        [git, "-C", str(repo), "commit", "-m", "narrow change"],
    ):
        r = subprocess.run(cmd, env=git_env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stdout + r.stderr
    commit_b = subprocess.check_output([git, "-C", str(repo), "rev-parse", "HEAD"], text=True, timeout=15).strip()

    # Configure repo to hide untracked files by default (status.showUntrackedFiles=no) and drop an untracked file.
    r_cfg = subprocess.run([git, "-C", str(repo), "config", "status.showUntrackedFiles", "no"], env=git_env, capture_output=True, text=True, timeout=15)
    assert r_cfg.returncode == 0, r_cfg.stdout + r_cfg.stderr
    _write(repo / "tests" / "untracked_conftest_helper.py", "HIDDEN = True\n")

    res, _ = _run_tiered(
        shell, tmp_path / "hidden-untracked", repo, root, fake_exe, "FOCUSED",
        ["-ChangedFromGit", commit_a], selector_py=sel_py, tuple_extra={"head": commit_b},
    )
    assert res.returncode == 0, res.stdout + res.stderr
    meta = _load(tmp_path / "hidden-untracked" / "SHORT.json")
    assert meta["phase"] == "FULL"
    assert meta["test_paths"] == ["tests"]
    assert meta["tier_decision"]["mode"] == "escalated_full"
    assert meta["tier_decision"]["escalation_reason"] == "uncommitted_changes_present"
    assert "selector_python" in meta["tier_decision"]
    assert "selector_script_sha256" in meta["tier_decision"]


