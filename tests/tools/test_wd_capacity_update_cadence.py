# SPDX-License-Identifier: BUSL-1.1
"""Drive the scheduled entry point with logical ticks and offline provider inputs."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tools import bridge_capacity_collector as collector

ROOT = Path(__file__).resolve().parents[2]
HOSTS = [host for host in ("powershell", "pwsh") if sys.platform == "win32" and shutil.which(host)]
NOW = datetime(2026, 12, 7, 11, 5, tzinfo=timezone.utc)

COLLECTOR_SHIM = """\
from datetime import datetime
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent))
import capacity_collector_impl as collector
import wd_agy_capacity

root = Path(__file__).resolve().parents[1]
clock = json.loads((root / "tick.json").read_text(encoding="utf-8"))
now = datetime.fromisoformat(clock["now"])
args = sys.argv[1:]
worker = "--worker-usage" in args
provider = args[args.index("--worker-usage") + 1] if worker else "codex"
flag = "--worker-executable" if worker else "--codex-executable"
executable = str(Path(args[args.index(flag) + 1]).relative_to(root)) if flag in args else None
print(json.dumps({"dispatch": provider, "executable": executable}))

# Exercise the real worker reader and SQLite state with synthetic CLI responses.
# The Codex branch is a dispatch witness with no app-server process.
if not worker:
    assert "--scheduled" in args and args[args.index("--provider") + 1] == "codex"
    sys.exit(0)

def fake_usage(path):
    if provider == "gemini":
        if clock["gemini_unavailable"]:
            return b"", "nonzero_exit"
        return (root / "gemini-usage.json").read_bytes(), None
    assert provider == "grok" and Path(path).name == "grok.exe"
    return b'{"windows":[{"used_percent":10,"resets_at":"2026-12-07T12:05:00Z"}]}', None

collector._utc_now = lambda: now
wd_agy_capacity.read_usage_json = fake_usage
sys.exit(collector.main(args))
"""


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _prepare_observer(root, python):
    tools = root / "tools"
    tools.mkdir()
    for module in ("bridge_capacity_advisor.py", "wd_agy_capacity.py", "wd_grok_capacity.py"):
        shutil.copyfile(ROOT / "tools" / module, tools / module)
    shutil.copyfile(ROOT / "tools/bridge_capacity_collector.py", tools / "capacity_collector_impl.py")
    (tools / "bridge_capacity_collector.py").write_text(COLLECTOR_SHIM, encoding="utf-8")
    shutil.copyfile(ROOT / "tests/tools/fixtures/wd_agy_capacity/usage_live_20261207.json",
                    root / "gemini-usage.json")

    store = root / "observer.sqlite"
    manifest = dict(schema="wd.capacity-observer-install.v1", execution_mode="metadata_only",
                    python=str(python), python_sha256=_digest(python), store=str(store),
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

    pin = root / "manifest.json"
    pin.write_text(json.dumps(manifest), encoding="utf-8")
    return pin, store


@pytest.mark.parametrize("host", HOSTS or [None])
def test_scheduled_update_retains_stale_quota_until_a_successful_due_read(tmp_path, host):
    """Simulate selected one-minute triggers without claiming Task Scheduler continuity."""
    if host is None:
        pytest.skip("Windows PowerShell required")
    python = Path(sys._base_executable)
    if "windowsapps" in {part.lower() for part in python.parts}:
        python = Path(os.environ["LOCALAPPDATA"]) / "Programs/Python/Python313/python.exe"
    if not python.is_file():
        pytest.skip("native Python executable unavailable")

    pin, store = _prepare_observer(tmp_path, python)
    command = [host, "-NoProfile", "-NonInteractive", "-File",
               str(ROOT / "ops/windows/reboot/Invoke-WdCapacityObserver.ps1"),
               "-ManifestPath", str(pin), "-ManifestSha256", _digest(pin)]

    def tick(minute, gemini_path, expected_state, *, grok_state="observed", native_unavailable=False):
        now = NOW + timedelta(minutes=minute)
        (tmp_path / "tick.json").write_text(
            json.dumps(dict(now=now.isoformat(), gemini_unavailable=native_unavailable)),
            encoding="utf-8",
        )
        proc = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        rows = [json.loads(line) for line in proc.stdout.splitlines()]
        assert [row for row in rows if "dispatch" in row] == [
            dict(dispatch="gemini", executable=gemini_path),
            dict(dispatch="grok", executable="provider-tools\\grok.exe"),
            dict(dispatch="codex", executable="provider-tools\\codex.exe"),
        ]
        assert {row["provider"]: row["state"] for row in rows if "state" in row} == {
            "gemini": expected_state,
            "grok": grok_state,
        }
        gemini, = [row for row in collector.status(store, now=now)["worker_observations"]
                   if row["provider"] == "gemini"]
        return gemini["observed_at"], {window["freshness"] for window in gemini["windows"]}

    upstream = tmp_path / "agy.exe"
    fallback = "provider-tools\\agy.exe"
    assert tick(0, fallback, "observed") == (NOW.isoformat(), {"fresh"})
    upstream.write_bytes(b"updated vendor bytes")
    observed = (NOW + timedelta(minutes=5)).isoformat()
    assert tick(5, fallback, "observed") == (observed, {"fresh"})

    (tmp_path / fallback).write_bytes(b"damaged fallback")
    assert tick(6, None, "executable_pin_unavailable", grok_state="not_due") == (observed, {"stale"})
    upstream.write_bytes(b"agy")
    assert tick(7, upstream.name, "not_due", grok_state="not_due") == (observed, {"stale"})
    assert tick(10, upstream.name, "usage_nonzero_exit", native_unavailable=True) == (observed, {"stale"})
    recovered = (NOW + timedelta(minutes=15)).isoformat()
    assert tick(15, upstream.name, "observed") == (recovered, {"fresh"})

    # No invocation at minute 20. Reading the store must age the last good sample.
    missed = collector.status(store, now=NOW + timedelta(minutes=21))["worker_observations"]
    assert {row["provider"] for row in missed} == {"gemini", "grok"}
    for row in missed:
        assert row["observed_at"] == row["last_attempt"] == recovered
        assert {(w["freshness"], w["reason"]) for w in row["windows"]} == {
            ("stale", "observation_or_reset_expired")
        }

    resumed = NOW + timedelta(minutes=22)
    assert tick(22, upstream.name, "observed") == (resumed.isoformat(), {"fresh"})
    for row in collector.status(store, now=resumed)["worker_observations"]:
        assert row["observed_at"] == resumed.isoformat()
        assert {w["freshness"] for w in row["windows"]} == {"fresh"}
