# SPDX-License-Identifier: BUSL-1.1
"""Scheduled capacity cycle admission: one task run stays inside the task limit.

The cost-table checks run everywhere. The entry-path tests (Windows) drive the
real Invoke-WdCapacityObserver.ps1 with a fixture release: the real collector
and SQLite store under a logical clock, offline provider reads (no provider
process is started), and sleeps standing in for slow providers. A tightened
-CycleLimitSeconds scales the scenarios down; it can only make admission
stricter. Timing claims are limited to what these fixtures show, as stated in
each test's docstring.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import types

import pytest

from tools import bridge_capacity_collector as collector
from tools import wd_agy_capacity

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "ops/windows/reboot/Invoke-WdCapacityObserver.ps1"
INSTALLER = ROOT / "ops/windows/reboot/Install-WdCapacityObserver.ps1"
HOSTS = [host for host in ("powershell", "pwsh") if sys.platform == "win32" and shutil.which(host)]
NOW = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
DEFERRALS = "capacity-cycle-deferrals.json"


def _runner_text():
    return RUNNER.read_text(encoding="utf-8")


def _runner_costs():
    """Cold start, the SQLite model, and each stage's read with teardown, as the runner states them."""
    text = _runner_text()
    cold = float(re.search(r"\$coldStart = ([0-9.]+)", text).group(1))
    steps, wait = re.search(r"\$connection = (\d+) \* ([0-9.]+)", text).groups()
    stages = {name: re.search(r"'%s' \{ return \$coldStart \+ (\d+) \* \$connection \+ ([0-9.]+) \}" % name,
                              text).groups() for name in ("gemini", "grok", "codex")}
    pin = re.search(r"if\(\$PinUnavailable\)\{return \$coldStart \+ (\d+) \* \$connection\}", text).group(1)
    sqlite = dict(steps=int(steps), wait=float(wait), pin_connections=int(pin),
                  connections={name: int(value[0]) for name, value in stages.items()})
    return cold, sqlite, {name: float(value[1]) for name, value in stages.items()}


def _codex_teardown_trace():
    """Cleanup of the Codex metadata child on the whole-call timeout path.

    The child never exits and every bounded wait expires at once. The trace lists
    ("bounded_wait", seconds), "kill", and "unbounded_wait" (a wait on the child
    without a timeout), in order.
    """
    trace = []

    class NeverExits:
        returncode = None
        stdin = types.SimpleNamespace(close=lambda: None)

        def kill(self):
            trace.append("kill")

        async def wait(self):
            trace.append("unbounded_wait")
            return -9

    def wait_for(awaitable, timeout=None):
        trace.append(("bounded_wait", float(timeout)))
        awaitable.close()

        async def expired():
            raise asyncio.TimeoutError

        return expired()

    client = collector.MetadataClient("unused")
    client.process = NeverExits()
    collector.asyncio = types.SimpleNamespace(**{**vars(asyncio), "wait_for": wait_for})
    try:
        asyncio.run(client.__aexit__(asyncio.CancelledError, asyncio.CancelledError(), None))
    finally:
        collector.asyncio = asyncio
    return trace


def test_stage_costs_cover_the_collector_worst_case_at_this_release():
    """Each admitted stage's cost covers the collector's own bounded waits.

    Derived from the collector in this tree: provider read timeout, kill and reap
    waits, the Gemini job drain and reader joins, the Codex whole-call timeout and
    every wait its child cleanup reaches after that timeout, and the SQLite busy
    timeout at each lock a store write takes. Two collector versions are known: in
    the first the wait after the Codex kill has no bound (a stated limit); the
    reap fix bounds it, and the Codex cost covers that version.
    """
    cold, sqlite, reads = _runner_costs()
    kill_wait = float(re.search(r"proc\.wait\(timeout=([0-9.]+)\)",
                                inspect.getsource(wd_agy_capacity._kill_and_reap)).group(1))
    grace = wd_agy_capacity.READER_JOIN_GRACE_SECONDS
    timeouts = collector.WORKER_USAGE_TIMEOUT_SECONDS
    assert reads["gemini"] >= timeouts["gemini"] + 2 * kill_wait + wd_agy_capacity.JOB_DRAIN_TIMEOUT_SECONDS + 4 * grace
    assert reads["grok"] >= timeouts["grok"] + 2 * kill_wait + 2 * grace

    source = inspect.getsource(collector)
    whole_call = [float(x) for x in re.findall(r"asyncio\.wait_for\(run\(\), timeout=([0-9.]+)\)", source)]
    assert whole_call == [45.0]
    trace = _codex_teardown_trace()
    waits = [step[1] for step in trace if isinstance(step, tuple)]
    if "unbounded_wait" in trace:
        assert trace == [("bounded_wait", 2.0), "kill", "unbounded_wait"]
    else:
        assert [step if step == "kill" else step[0] for step in trace] == ["bounded_wait", "kill", "bounded_wait"]
    assert reads["codex"] >= whole_call[0] + sum(waits)
    # asyncio.run's shutdown would join executor threads; the collector starts none.
    assert "run_in_executor" not in source and "to_thread" not in source

    # The busy timeout applies to each lock a write takes in turn: shared (schema
    # and reads), reserved (write), exclusive (commit).
    connects = re.findall(r"sqlite3\.connect\(([^\n]*)", source)
    busy = [float(re.search(r"timeout=([0-9.]+)\)", line).group(1)) for line in connects]
    assert busy and sqlite["wait"] >= max(busy) and sqlite["steps"] >= 3
    assert cold >= 3.8  # slowest measured collector cold start below normal priority, see the runner


def test_store_connections_per_stage_match_the_cost_table(tmp_path, monkeypatch, capsys):
    """Each scheduled stage's real collector path opens the store connections the runner costs.

    Worker and Codex stages with a verified executable, and both without one (the
    collector then only records the failed pin). Provider reads are inert.
    """
    _, sqlite, _ = _runner_costs()
    opened = []
    connect = sqlite3.connect

    def counting(*args, **kwargs):
        opened.append(args[0] if args else kwargs["database"])
        return connect(*args, **kwargs)

    class Client:
        def __init__(self, executable):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def request(self, method, params=None):
            if method == "account/read":
                return {"account": {"type": "chatgpt"}}
            if method == "account/rateLimits/read":
                return {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 25, "resetsAt": 1796000000}}}
            return {"data": [{"model": "fixture-model", "supportedReasoningEfforts": []}], "nextCursor": None}

    monkeypatch.setattr(collector, "sqlite3", types.SimpleNamespace(**{**vars(sqlite3), "connect": counting}))
    monkeypatch.setattr(collector, "collect_worker_windows", lambda provider, executable: ([], "fixture", None))
    monkeypatch.setattr(collector, "MetadataClient", Client)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))

    def connections(run, expected_code=None):
        opened.clear()
        result = run()
        if expected_code is not None:
            assert result == expected_code
        return len(opened)

    store = tmp_path / "observer.sqlite"
    worker = {name: connections(lambda name=name: collector.poll_worker_usage(store, name, "fixture.exe"))
              for name in ("gemini", "grok")}
    worker_pin = {name: connections(lambda name=name: collector.poll_worker_usage(store, name, None))
                  for name in ("gemini", "grok")}
    codex = connections(lambda: collector.main(["--store", str(store), "--provider", "codex", "--scheduled",
                                                "--codex-executable", "fixture.exe"]), 0)
    codex_pin = connections(lambda: collector.main(["--store", str(tmp_path / "pin.sqlite"), "--provider", "codex",
                                                    "--scheduled"]), 2)
    capsys.readouterr()
    assert dict(worker, codex=codex) == sqlite["connections"] == dict(gemini=2, grok=2, codex=2)
    assert max(*worker_pin.values(), codex_pin) == sqlite["pin_connections"] == 1


def test_cycle_limit_is_the_installed_task_limit_and_only_tightens():
    minutes = int(re.search(r"-ExecutionTimeLimit \(New-TimeSpan -Minutes (\d+)\)",
                            INSTALLER.read_text(encoding="utf-8")).group(1))
    low, high, default = (int(x) for x in re.search(
        r"\[ValidateRange\((\d+),(\d+)\)\]\[int\]\$CycleLimitSeconds=(\d+)", _runner_text()).groups())
    assert minutes * 60 == high == default and low >= 1


COLLECTOR_SHIM = """\
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).parent))
import capacity_collector_impl as collector
import wd_agy_capacity

root = Path(__file__).resolve().parents[1]
tick = json.loads((root / "tick.json").read_text(encoding="utf-8"))
now = datetime.fromisoformat(tick["now"])
args = sys.argv[1:]
provider = args[args.index("--worker-usage") + 1] if "--worker-usage" in args else "codex"
delay = float(tick.get("delay", {}).get(provider, 0))
print(json.dumps({"dispatch": provider}), flush=True)

# One logical clock for both due rules (worker rows and the Codex poll budget).
collector._utc_now = lambda: now
collector.utcnow = lambda: now.isoformat()
_reserve = collector.reserve_poll
collector.reserve_poll = lambda path, now=None: _reserve(path, now=datetime.fromisoformat(tick["now"]))


def fake_usage(path):
    time.sleep(delay)  # a slow provider read; only reached when the stage is due
    if provider == "gemini":
        return (root / "gemini-usage.json").read_bytes(), None
    return b'{"windows":[{"used_percent":10,"resets_at":"2026-12-09T20:00:00Z"}]}', None


class FixtureMetadataClient:
    def __init__(self, executable):
        assert Path(executable).name == "codex.exe"

    async def __aenter__(self):
        await asyncio.sleep(delay)  # only reached when the poll budget was reserved
        if "codex" in tick.get("fail", []):
            raise collector.InputError("fixture metadata failure")
        return self

    async def __aexit__(self, *_):
        return False

    async def request(self, method, params=None):
        if method == "account/read":
            return {"account": {"type": "chatgpt"}}
        if method == "account/rateLimits/read":
            return {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 25, "resetsAt": 1796000000}}}
        return {"data": [{"model": "fixture-model", "supportedReasoningEfforts": []}], "nextCursor": None}


wd_agy_capacity.read_usage_json = fake_usage
collector.MetadataClient = FixtureMetadataClient
sys.exit(collector.main(args))
"""


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _python():
    python = Path(sys._base_executable)
    if "windowsapps" in {part.lower() for part in python.parts}:
        python = Path(os.environ["LOCALAPPDATA"]) / "Programs/Python/Python313/python.exe"
    if not python.is_file():
        pytest.skip("native Python executable unavailable")
    return python


class Release:
    """A pinned fixture release; each tick is one scheduled run of the real runner."""

    def __init__(self, root: Path, host: str, runner: Path = RUNNER):
        self.root, self.host, self.runner = root, host, runner
        tools = root / "tools"
        tools.mkdir()
        for module in ("bridge_capacity_advisor.py", "wd_agy_capacity.py", "wd_grok_capacity.py"):
            shutil.copyfile(ROOT / "tools" / module, tools / module)
        shutil.copyfile(ROOT / "tools/bridge_capacity_collector.py", tools / "capacity_collector_impl.py")
        (tools / "bridge_capacity_collector.py").write_text(COLLECTOR_SHIM, encoding="utf-8")
        shutil.copyfile(ROOT / "tests/tools/fixtures/wd_agy_capacity/usage_live_20261207.json",
                        root / "gemini-usage.json")
        python = _python()
        self.store = root / "observer.sqlite"
        manifest = dict(schema="wd.capacity-observer-install.v1", execution_mode="metadata_only",
                        python=str(python), python_sha256=_digest(python), store=str(self.store),
                        files={str(path.relative_to(root)): _digest(path)
                               for path in (*tools.iterdir(), root / "gemini-usage.json")},
                        provider_fallbacks={})
        fallback = root / "provider-tools"
        fallback.mkdir()
        for name in ("agy", "grok", "codex"):
            upstream = root / (name + ".exe")
            upstream.write_bytes(name.encode())
            shutil.copyfile(upstream, fallback / upstream.name)
            manifest[name] = str(upstream)
            manifest[name + "_sha256"] = _digest(upstream)
            manifest["provider_fallbacks"][name] = str((fallback / upstream.name).relative_to(root))
        self.manifest = root / "manifest.json"
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")
        self.env = dict(os.environ, CODEX_HOME=str(root / "codex-home"))

    @property
    def deferrals(self):
        path = self.root / DEFERRALS
        return json.loads(path.read_text(encoding="utf-8"))["deferred"] if path.exists() else None

    def write_deferrals(self, deferred):
        """The record an earlier cycle leaves when it does not start these stages."""
        (self.root / DEFERRALS).write_text(json.dumps(dict(
            schema="wd.capacity-cycle-deferrals.v1", deferred=deferred,
            updated_at_utc=NOW.isoformat())), encoding="utf-8")

    def tick(self, minute, *, limit=None, delay=None, fail=(), timeout=150):
        now = NOW + timedelta(minutes=minute)
        (self.root / "tick.json").write_text(
            json.dumps(dict(now=now.isoformat(), delay=delay or {}, fail=list(fail))), encoding="utf-8")
        command = [self.host, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                   str(self.runner), "-ManifestPath", str(self.manifest), "-ManifestSha256", _digest(self.manifest)]
        if limit is not None:
            command += ["-CycleLimitSeconds", str(limit)]
        started = time.monotonic()
        proc = subprocess.run(command, cwd=self.root, env=self.env, capture_output=True, text=True, timeout=timeout)
        seconds = time.monotonic() - started
        rows = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        return dict(code=proc.returncode, stderr=proc.stderr, seconds=seconds, rows=rows, now=now,
                    dispatch=[row["dispatch"] for row in rows if "dispatch" in row],
                    decisions=[(row["cycle_admission"], row["provider"]) for row in rows if "cycle_admission" in row])

    def status(self, now):
        value = collector.status(self.store, now=now)
        workers = {row["provider"]: row for row in value.get("worker_observations", [])}
        return value, workers

    def observed(self, now):
        """When each stage was last observed: worker rows, and the last Codex success."""
        value, workers = self.status(now)
        return dict({name: row["observed_at"] for name, row in workers.items()},
                    codex=value["collection"].get("codex", {}).get("last_success"))


def _host(host):
    if host is None:
        pytest.skip("Windows PowerShell required")
    return host


def _at(minute):
    return (NOW + timedelta(minutes=minute)).isoformat()


@pytest.mark.parametrize("host", HOSTS or [None])
def test_healthy_cycles_keep_the_usual_order_and_write_no_deferral_record(tmp_path, host):
    """Fast providers: every stage every run, in the usual order, as before the change."""
    release = Release(tmp_path, _host(host))
    for minute, expected in ((0, "observed"), (1, "not_due"), (5, "observed")):
        run = release.tick(minute)
        assert run["code"] == 0, run["stderr"]
        assert run["dispatch"] == ["gemini", "grok", "codex"]
        assert run["decisions"] == []
        assert {row["provider"]: row["state"] for row in run["rows"]
                if row.get("provider") in ("gemini", "grok") and "state" in row} == {
            "gemini": expected, "grok": expected}
        assert release.deferrals is None
        status, _ = release.status(run["now"])
        assert status["collection"]["codex"]["last_attempt"] == _at(minute - minute % 5)
        assert release.observed(run["now"]) == dict(gemini=_at(minute - minute % 5), grok=_at(minute - minute % 5),
                                                    codex=_at(minute - minute % 5))


@pytest.mark.parametrize("host", HOSTS or [None])
def test_deferred_stage_keeps_its_observation_and_due_entitlement_and_runs_first(tmp_path, host):
    """A 100 s limit and a 20 s Gemini read: Gemini (89.2 s worst case), then Grok (59.1 s) fit; Codex (84 s) does not.

    The deferred Codex stage starts nothing and writes nothing, so its last
    observation and poll budget stay as they were; the next run starts with it
    and the collector still finds it due.
    """
    release = Release(tmp_path, _host(host))
    first = release.tick(0)
    assert first["code"] == 0 and first["dispatch"] == ["gemini", "grok", "codex"]
    before, _ = release.status(first["now"])
    codex_before = [row for row in before["observations"] if row["provider"] == "codex"]
    assert codex_before and codex_before[0]["observed_at"] == NOW.isoformat()

    run = release.tick(5, limit=100, delay=dict(gemini=20))
    assert run["code"] == 0, run["stderr"]
    assert run["dispatch"] == ["gemini", "grok"]
    assert run["decisions"] == [("deferred", "codex")]
    assert release.deferrals == ["codex"]
    status, _ = release.status(run["now"])
    assert release.observed(run["now"]) == dict(gemini=_at(5), grok=_at(5), codex=_at(0))
    assert status["collection"]["codex"]["last_attempt"] == NOW.isoformat()
    assert status["failed_providers"] == []
    assert [row for row in status["observations"] if row["provider"] == "codex"][0]["sequence"] == codex_before[0]["sequence"]

    run = release.tick(6)
    assert run["code"] == 0, run["stderr"]
    assert run["dispatch"] == ["codex", "gemini", "grok"] and run["decisions"] == []
    assert release.deferrals == []
    status, _ = release.status(run["now"])
    assert status["collection"]["codex"]["last_attempt"] == _at(6)
    assert release.observed(run["now"])["codex"] == _at(6)


@pytest.mark.parametrize("host", HOSTS or [None])
def test_stage_that_cannot_fit_is_not_started_and_keeps_its_entitlement_and_place(tmp_path, host):
    """Insufficient time before the first stage: nothing is started.

    With -CycleLimitSeconds 1 (and a 2 s Gemini read that is never reached) no
    stage fits, so none starts and the store file stays byte-identical: no poll
    reservation, no row. Each stage keeps its place, Codex (deferred earlier)
    first. A 70 s limit then fits only Grok's 59.1 s worst case; Grok runs and
    the others keep their places. The next viable run starts with Codex, and
    every stage that was not started is still due and observed.
    """
    release = Release(tmp_path, _host(host))
    first = release.tick(0)
    assert first["code"] == 0 and first["dispatch"] == ["gemini", "grok", "codex"]
    release.write_deferrals(["codex"])
    store = _digest(release.store)

    run = release.tick(5, limit=1, delay=dict(gemini=2))
    assert run["code"] == 0, run["stderr"]
    assert run["dispatch"] == []
    assert run["decisions"] == [("insufficient_time", "codex"), ("insufficient_time", "gemini"),
                                ("insufficient_time", "grok")]
    assert _digest(release.store) == store
    assert release.deferrals == ["codex", "gemini", "grok"]

    run = release.tick(5, limit=70)
    assert run["code"] == 0, run["stderr"]
    assert run["dispatch"] == ["grok"]
    assert run["decisions"] == [("insufficient_time", "codex"), ("insufficient_time", "gemini")]
    assert release.deferrals == ["codex", "gemini"]
    assert release.observed(run["now"]) == dict(gemini=_at(0), grok=_at(5), codex=_at(0))

    run = release.tick(6)
    assert run["code"] == 0, run["stderr"]
    assert run["dispatch"] == ["codex", "gemini", "grok"] and run["decisions"] == []
    assert release.deferrals == []
    assert release.observed(run["now"]) == dict(gemini=_at(6), grok=_at(5), codex=_at(6))


@pytest.mark.parametrize("host", HOSTS or [None])
def test_all_providers_slow_every_stage_progresses_without_starvation(tmp_path, host):
    """Every provider read takes 10 s when due, under a 100 s limit.

    Gemini (89.2 s worst case) and Codex (84 s) never fit after another stage, so
    the stage left over runs first in the next run. Every run stays under the
    limit, no stage is ever short of time, and each provider is observed within
    one run of becoming due, in both five-minute rounds.
    """
    release = Release(tmp_path, _host(host))
    slow = dict(gemini=10, grok=10, codex=10)
    expected = {0: (["gemini", "grok"], "codex", dict(gemini=_at(0), grok=_at(0), codex=None)),
                1: (["codex", "grok"], "gemini", dict(gemini=_at(0), grok=_at(0), codex=_at(1))),
                5: (["gemini", "grok"], "codex", dict(gemini=_at(5), grok=_at(5), codex=_at(1))),
                6: (["codex", "grok"], "gemini", dict(gemini=_at(5), grok=_at(5), codex=_at(6)))}
    for minute, (dispatch, left, observed) in expected.items():
        run = release.tick(minute, limit=100, delay=slow)
        assert run["code"] == 0, run["stderr"]
        assert run["dispatch"] == dispatch
        assert run["decisions"] == [("deferred", left)]
        assert release.deferrals == [left]
        assert run["seconds"] < 100
        assert release.observed(run["now"]) == observed


@pytest.mark.parametrize("host", HOSTS or [None])
def test_codex_failure_at_the_front_still_runs_the_other_stages(tmp_path, host):
    release = Release(tmp_path, _host(host))
    release.write_deferrals(["codex"])
    run = release.tick(0, fail=["codex"])
    assert run["dispatch"] == ["codex", "gemini", "grok"]
    assert run["code"] == 2, run["stderr"]
    status, _ = release.status(run["now"])
    assert status["failed_providers"] == ["codex"]
    assert release.deferrals == []


@pytest.mark.parametrize("host", HOSTS or [None])
def test_unreadable_or_foreign_deferral_record_falls_back_to_the_usual_order(tmp_path, host):
    release = Release(tmp_path, _host(host))
    record = tmp_path / DEFERRALS
    record.write_text("not json", encoding="utf-8")
    run = release.tick(0)
    assert run["code"] == 0 and run["dispatch"] == ["gemini", "grok", "codex"]
    assert "deferral record unreadable" in run["stderr"]
    assert record.read_text(encoding="utf-8") == "not json"

    record.write_text(json.dumps(dict(schema="wd.capacity-cycle-deferrals.v1",
                                      deferred=["codex", "codex", "claude", 7, "grok"])), encoding="utf-8")
    run = release.tick(1)
    assert run["code"] == 0 and run["dispatch"] == ["codex", "grok", "gemini"]
    assert release.deferrals == []


@pytest.mark.parametrize("host", HOSTS or [None])
def test_deferral_record_behind_a_reparse_point_is_refused_before_any_stage(tmp_path, host):
    release = Release(tmp_path, _host(host))
    target = tmp_path / "elsewhere"
    target.mkdir()
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / DEFERRALS), str(target)],
                          capture_output=True, text=True)
    if made.returncode != 0:
        pytest.skip("junction unavailable")
    run = release.tick(0)
    assert run["code"] != 0
    assert run["dispatch"] == []
    assert "reparse point" in run["stderr"]
    assert list(target.iterdir()) == []


def _stage_hash_delay_runner(tmp_path: Path) -> Path:
    """Copy RUNNER and inject an optional per-executable hash sleep read from tick.json."""
    source = _runner_text()
    needle = "function Get-ObserverProviderExecutable([string]$Kind) {"
    hook = (
        needle
        + "\n    $tickFile = Join-Path $root 'tick.json'"
        + "\n    if([IO.File]::Exists($tickFile)){"
        + "\n        $tickObj = [IO.File]::ReadAllText($tickFile) | ConvertFrom-Json"
        + "\n        if($null -ne $tickObj.PSObject.Properties['hash_delay']){"
        + "\n            $hdProp = $tickObj.hash_delay.PSObject.Properties[$Kind]"
        + "\n            if($null -ne $hdProp -and [double]$hdProp.Value -gt 0){"
        + "\n                Start-Sleep -Milliseconds ([int]([double]$hdProp.Value * 1000))"
        + "\n            }"
        + "\n        }"
        + "\n    }"
    )
    assert source.count(needle) == 1
    staged = tmp_path / "Invoke-WdCapacityObserver-hash-delay.ps1"
    staged.write_text(source.replace(needle, hook, 1), encoding="utf-8")
    return staged


@pytest.mark.parametrize("host", HOSTS or [None])
def test_post_hash_head_stall_rotates_and_does_not_starve_fitting_stage(tmp_path, host):
    """When executable hashing pushes the head deferred stage over the post-hash deadline, it rotates behind fitting deferred work.

    Under a 99 s limit, Gemini (89.2 s worst case) fits before hashing, incurs a
    14 s executable-hash delay, and then fails the post-hash check while leaving too
    little time for deferred Codex (84 s) in that tick. Rotating Gemini behind Codex
    lets Codex run first on the next tick and succeed instead of starving behind
    Gemini's repeated hash stall.
    """
    staged = _stage_hash_delay_runner(tmp_path)
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    release = Release(release_dir, _host(host), runner=staged)
    first = release.tick(0)
    assert first["code"] == 0 and first["dispatch"] == ["gemini", "grok", "codex"]
    release.write_deferrals(["gemini", "codex"])

    def tick_with_hash_delay(minute, hash_delay):
        now = NOW + timedelta(minutes=minute)
        (release.root / "tick.json").write_text(
            json.dumps(dict(now=now.isoformat(), delay={}, fail=[], hash_delay=hash_delay)),
            encoding="utf-8",
        )
        command = [
            release.host, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(release.runner), "-ManifestPath", str(release.manifest),
            "-ManifestSha256", _digest(release.manifest), "-CycleLimitSeconds", "99",
        ]
        proc = subprocess.run(command, cwd=release.root, env=release.env,
                              capture_output=True, text=True, timeout=150)
        rows = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        return dict(
            code=proc.returncode, stderr=proc.stderr, rows=rows, now=now,
            dispatch=[row["dispatch"] for row in rows if "dispatch" in row],
            decisions=[(row["cycle_admission"], row["provider"]) for row in rows if "cycle_admission" in row],
        )

    stalled = tick_with_hash_delay(5, dict(agy=14.0, codex=0.1, grok=0.0))
    assert stalled["code"] == 0, stalled["stderr"]
    assert stalled["dispatch"] == ["grok"]
    assert stalled["decisions"] == [("insufficient_time", "gemini"), ("insufficient_time", "codex")]
    assert release.deferrals == ["codex", "gemini"]
    assert release.observed(stalled["now"]) == dict(gemini=_at(0), grok=_at(5), codex=_at(0))

    recovered = tick_with_hash_delay(6, dict(agy=14.0, codex=0.1, grok=0.0))
    assert recovered["code"] == 0, recovered["stderr"]
    assert recovered["dispatch"][0] == "codex"
    assert release.observed(recovered["now"])["codex"] == _at(6)


@pytest.mark.parametrize("host", HOSTS or [None])
def test_repeated_deferral_yields_non_deferred_stage_at_cadence_bound(tmp_path, host):
    """When an already-deferred stage is deferred a second time after earlier work ran, non-deferred stages yield at the 60 s cadence bound.

    With ["gemini", "codex"] deferred from an earlier cycle and a 22 s Gemini read
    under a 105 s limit, Codex (84 s worst case) cannot fit and is deferred again.
    Non-deferred Grok (59.1 s worst case) would fit inside 105 s, but admitting it
    could push the run past the 60 s Task Scheduler repetition interval (IgnoreNew)
    and skip the next start for starving Codex. Grok therefore yields at the 60 s
    cadence bound, the cycle finishes well under 60 s, and Codex runs first next.
    """
    release = Release(tmp_path, _host(host))
    first = release.tick(0)
    assert first["code"] == 0 and first["dispatch"] == ["gemini", "grok", "codex"]
    release.write_deferrals(["gemini", "codex"])

    run = release.tick(5, limit=105, delay=dict(gemini=22, grok=20, codex=1))
    assert run["code"] == 0, run["stderr"]
    assert run["dispatch"] == ["gemini"]
    assert run["decisions"] == [("deferred", "codex"), ("deferred", "grok")]
    decision_deadlines = {
        row["provider"]: row["deadline_s"]
        for row in run["rows"] if "cycle_admission" in row
    }
    assert decision_deadlines["codex"] > 90.0
    assert decision_deadlines["grok"] <= 57.0
    assert run["seconds"] < 60
    assert release.deferrals == ["codex", "grok"]
    assert release.observed(run["now"]) == dict(gemini=_at(5), grok=_at(0), codex=_at(0))

    next_run = release.tick(6, limit=105, delay=dict(gemini=22, grok=1, codex=1))
    assert next_run["code"] == 0, next_run["stderr"]
    assert next_run["dispatch"][0] == "codex"
    assert "grok" in next_run["dispatch"]
    assert release.observed(next_run["now"]) == dict(gemini=_at(5), grok=_at(6), codex=_at(6))


REALTIME = os.environ.get("WD_CAPACITY_CYCLE_REALTIME") == "1"
SLOW_REALTIME = dict(gemini=65, grok=22, codex=40)


@pytest.mark.skipif(not REALTIME, reason="set WD_CAPACITY_CYCLE_REALTIME=1 for the two-minute real-time run")
@pytest.mark.parametrize("host", HOSTS[-1:] or [None])
def test_real_time_slow_cycles_stay_inside_the_task_limit(tmp_path, host):
    """Production limit (120 s) with slow reads of 65, 22 and 40 s when due.

    Each read is within its stage's modeled worst case. The runner before this
    change starts all three in one run (127 s of reads plus startup). Here the
    first run starts only Gemini: Grok's 59.1 s and Codex's 84 s worst cases no
    longer fit after it. The next run starts Grok and Codex and leaves Gemini,
    which is not due, for later.
    """
    release = Release(tmp_path, _host(host))
    first = release.tick(0, delay=SLOW_REALTIME, timeout=200)
    assert first["code"] == 0, first["stderr"]
    assert first["dispatch"] == ["gemini"]
    assert first["decisions"] == [("deferred", "grok"), ("deferred", "codex")]
    assert first["seconds"] < 120
    second = release.tick(2, delay=SLOW_REALTIME, timeout=200)
    assert second["code"] == 0, second["stderr"]
    assert second["dispatch"] == ["grok", "codex"] and second["decisions"] == [("deferred", "gemini")]
    assert second["seconds"] < 120
    assert release.observed(second["now"]) == dict(gemini=_at(0), grok=_at(2), codex=_at(2))
    print(json.dumps(dict(first_seconds=round(first["seconds"], 1), second_seconds=round(second["seconds"], 1))))
