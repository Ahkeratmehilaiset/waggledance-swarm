# SPDX-License-Identifier: BUSL-1.1
"""One Scheduled observer host per store, across releases, with inert provider fixtures.

Task Scheduler's IgnoreNew and two-minute limit end only the launcher; a host that outlives it
must not overlap the next minute's run on the same store. Nothing here registers a task or starts
a provider: the collector shim dispatches to synthetic usage readers.
"""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "ops/windows/reboot/Invoke-WdCapacityObserver.ps1"
HOSTS = [host for host in ("powershell", "pwsh") if sys.platform == "win32" and shutil.which(host)]
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

COLLECTOR_SHIM = """\
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).parent))
import capacity_collector_impl as collector
import wd_agy_capacity

release = Path(__file__).resolve().parents[1]
shared = Path(os.environ["WD_TEST_SHARED"])
now = datetime.fromisoformat(json.loads((shared / "tick.json").read_text(encoding="utf-8"))["now"])
args = sys.argv[1:]
worker = "--worker-usage" in args
provider = args[args.index("--worker-usage") + 1] if worker else "codex"
print(json.dumps({"dispatch": provider, "release": release.name}), flush=True)
if not worker:
    sys.exit(0)

def fake_usage(path):
    if provider == "gemini" and os.environ.get("WD_TEST_BLOCK") == "1":
        (shared / "gemini-started").write_text(release.name, encoding="utf-8")
        deadline = time.monotonic() + 60
        while not (shared / "gemini-release").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
    if provider == "gemini":
        return (shared / "gemini-usage.json").read_bytes(), None
    return b'{"windows":[{"used_percent":10,"resets_at":"2026-12-09T13:00:00Z"}]}', None

collector._utc_now = lambda: now
wd_agy_capacity.read_usage_json = fake_usage
sys.exit(collector.main(args))
"""


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _python():
    python = Path(sys._base_executable)
    if "windowsapps" in {part.lower() for part in python.parts}:
        python = Path(os.environ["LOCALAPPDATA"]) / "Programs/Python/Python313/python.exe"
    return python


def _release(root, name, python, store):
    """A minimal pinned release; two of them share one store like an upgrade does."""
    release = root / name
    tools = release / "tools"
    tools.mkdir(parents=True)
    for module in ("bridge_capacity_advisor.py", "wd_agy_capacity.py", "wd_grok_capacity.py"):
        shutil.copyfile(ROOT / "tools" / module, tools / module)
    shutil.copyfile(ROOT / "tools/bridge_capacity_collector.py", tools / "capacity_collector_impl.py")
    (tools / "bridge_capacity_collector.py").write_text(COLLECTOR_SHIM, encoding="utf-8")
    runner = release / "ops/windows/reboot/Invoke-WdCapacityObserver.ps1"
    runner.parent.mkdir(parents=True)
    shutil.copyfile(RUNNER, runner)
    manifest = dict(schema="wd.capacity-observer-install.v1", execution_mode="metadata_only",
                    python=str(python), python_sha256=_digest(python), store=str(store),
                    files={str(p.relative_to(release)): _digest(p) for p in (*tools.iterdir(), runner)},
                    provider_fallbacks={})
    fallback = release / "provider-tools"
    fallback.mkdir()
    for kind in ("agy", "grok", "codex"):
        exe = fallback / (kind + ".exe")
        exe.write_bytes(kind.encode())
        manifest[kind] = str(exe)
        manifest[kind + "_sha256"] = _digest(exe)
        manifest["provider_fallbacks"][kind] = "provider-tools\\" + exe.name
    pin = release / "manifest.json"
    pin.write_text(json.dumps(manifest), encoding="utf-8")
    return [str(runner), "-ManifestPath", str(pin), "-ManifestSha256", _digest(pin)]


@pytest.fixture
def observer(tmp_path):
    python = _python()
    if not python.is_file():
        pytest.skip("native Python executable unavailable")
    shared = tmp_path / "shared"
    shared.mkdir()
    shutil.copyfile(ROOT / "tests/tools/fixtures/wd_agy_capacity/usage_live_20261207.json",
                    shared / "gemini-usage.json")
    (shared / "tick.json").write_text(json.dumps(dict(now=NOW.isoformat())), encoding="utf-8")
    store = tmp_path / "observer.sqlite"
    return dict(shared=shared, store=store,
                old=_release(tmp_path, "release-old", python, store),
                new=_release(tmp_path, "release-new", python, store))


def _env(observer, block):
    env = dict(os.environ, WD_TEST_SHARED=str(observer["shared"]))
    env["WD_TEST_BLOCK"] = "1" if block else "0"
    return env


def _dispatches(stdout):
    return [json.loads(line)["dispatch"] for line in stdout.splitlines() if line.startswith('{"dispatch"')]


def _start_blocked_host(host, observer, release):
    first = subprocess.Popen([host, "-NoProfile", "-NonInteractive", "-File", *observer[release]],
                             env=_env(observer, True), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 60
    while not (observer["shared"] / "gemini-started").exists():
        assert first.poll() is None, first.communicate()
        assert time.monotonic() < deadline, "first host never reached its provider read"
        time.sleep(0.05)
    return first


@pytest.mark.parametrize("host", HOSTS or [None])
@pytest.mark.parametrize("second_release", ["old", "new"])
def test_second_scheduled_host_on_the_same_store_does_nothing_while_the_first_lives(tmp_path, host, observer,
                                                                                     second_release):
    """The first host stands for one that outlived its launcher; the second is the next minute's run."""
    if host is None:
        pytest.skip("Windows PowerShell required")
    first = _start_blocked_host(host, observer, "old")
    try:
        second = subprocess.run([host, "-NoProfile", "-NonInteractive", "-File", *observer[second_release]],
                                env=_env(observer, False), capture_output=True, text=True, timeout=60)
    finally:
        (observer["shared"] / "gemini-release").write_text("go", encoding="utf-8")
        out, err = first.communicate(timeout=60)
    assert second.returncode == 0, (second.stdout, second.stderr)
    assert _dispatches(second.stdout) == [], second.stdout
    assert "already running for this store" in second.stderr
    assert first.returncode == 0, (out, err)
    assert _dispatches(out) == ["gemini", "grok", "codex"]

    # The flight ends with the host: the next run proceeds and the store cadence is unchanged.
    third = subprocess.run([host, "-NoProfile", "-NonInteractive", "-File", *observer["new"]],
                           env=_env(observer, False), capture_output=True, text=True, timeout=60)
    assert third.returncode == 0, (third.stdout, third.stderr)
    assert _dispatches(third.stdout) == ["gemini", "grok", "codex"]
    states = {json.loads(line)["provider"]: json.loads(line)["state"]
              for line in third.stdout.splitlines() if '"state"' in line}
    assert states == {"gemini": "not_due", "grok": "not_due"}


@pytest.mark.parametrize("host", HOSTS or [None])
def test_flight_left_by_an_exited_holder_is_taken_over(tmp_path, host, observer):
    """A holder that exits without releasing (a crash) leaves an abandoned mutex, never a wedge."""
    if host is None:
        pytest.skip("Windows PowerShell required")
    key = hashlib.sha256(str(observer["store"].resolve()).upper().encode("utf-8")).hexdigest().upper()
    crash = ("$m=[Threading.Mutex]::new($false,'Local\\WD-CapacityObserverScheduled-" + key + "');"
             "if(-not $m.WaitOne(0)){exit 9};[Environment]::Exit(0)")
    holder = subprocess.run([host, "-NoProfile", "-NonInteractive", "-Command", crash],
                            capture_output=True, text=True, timeout=60)
    assert holder.returncode == 0, holder.stderr
    run = subprocess.run([host, "-NoProfile", "-NonInteractive", "-File", *observer["new"]],
                         env=_env(observer, False), capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, (run.stdout, run.stderr)
    assert _dispatches(run.stdout) == ["gemini", "grok", "codex"]
