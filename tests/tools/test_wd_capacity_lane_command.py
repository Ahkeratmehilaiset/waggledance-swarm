# SPDX-License-Identifier: BUSL-1.1
"""Exercise the installed lane reader with synthetic quota data and no live lane or provider calls."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from test_wd_capacity_packaging import HOSTS, ROOT, _build_release, sha
from tools import bridge_capacity_collector, wd_agy_capacity


REBOOT = Path("ops/windows/reboot")
READER = REBOOT / "Get-WdCapacityStatus.ps1"
GATEWAY = REBOOT / "Get-WdInstalledCapacity.ps1"
FILL_RESET_FILES = (Path("tools/wd_capacity_pacing.py"), Path("tools/lane_profile_catalog.py"))
POOL_MEMBERS = {
    "codex-account-1": {"codex-lead-1", "codex-tools-1"},
    "claude-account-1": {"claude-rco-1", "claude-rco-2", "fable-5"},
    "gemini-account-1": {"gemini-build-1"},
    "grok-account-1": {"grok-build-1"},
}
LANES = set.union(*POOL_MEMBERS.values())


@pytest.fixture
def installed(tmp_path, monkeypatch):
    root, release = _build_release(tmp_path)
    manifest_path = release / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    for relative in (
        Path("tools/wd_capacity_lane_view.py"), Path("tools/wd_capacity_pool_map.py"),
        REBOOT / "wd-fleet.json", REBOOT / "wd-worker-lanes.json", REBOOT / "wd-capacity-pools.json",
    ):
        target = release / relative
        shutil.copyfile(ROOT / relative, target)
        manifest["files"][str(relative)] = sha(target)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    pointer = root / "current.json"
    fields = json.loads(pointer.read_bytes())
    fields["manifest_sha256"] = sha(manifest_path)
    pointer.write_text(json.dumps(fields), encoding="utf-8")

    resets_at = datetime.now(timezone.utc) + timedelta(days=1)
    bridge_capacity_collector.save_observation(root / "observations.sqlite", {
        "provider": "codex", "observed_at": datetime.now(timezone.utc).isoformat(),
        "source_ref": "codex:account/rateLimits/read", "account_pool": "codex-account-1",
        "pool_identity_state": "verified_binding", "pool_binding": {"expires_at_utc": resets_at.isoformat()},
        "payload": {"rateLimits": {"limitId": "codex", "primary": {
            "usedPercent": 41, "windowDurationMins": 300, "resetsAt": int(resets_at.timestamp()),
        }}},
    })
    raw = json.dumps({"windows": [{"used_percent": 23, "resets_at": resets_at.isoformat()}]}).encode()
    monkeypatch.setattr(wd_agy_capacity, "read_usage_json", lambda _path: (raw, None))
    result = bridge_capacity_collector.poll_worker_usage(
        root / "observations.sqlite", "grok", str(tmp_path / "grok.exe")
    )
    assert result == "observed"

    probe = tmp_path / "lane-reader.ps1"
    probe.write_text(
        "param($Reader,$Root,$Lane)\n"
        "function Get-CimInstance { @() }\n"
        "$params = @{InstallRoot=$Root; View='Lanes'; Json=$true}\n"
        "if ($Lane) { $params.Agent = $Lane }\n"
        "& $Reader @params\nexit $LASTEXITCODE\n",
        encoding="ascii",
    )
    return root, release, probe


def run_reader(host, installed, lane=None):
    root, release, probe = installed
    command = [host, "-NoProfile", "-NonInteractive", "-File", str(probe), str(release / READER), str(root)]
    if lane:
        command.append(lane)
    before = {p: sha(p) for p in root.rglob("*") if p.is_file()}
    run = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=30)
    assert before == {p: sha(p) for p in root.rglob("*") if p.is_file()}
    return run


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("lane", [None, *sorted(LANES)], ids=lambda lane: lane or "all")
def test_installed_lane_view_returns_declared_membership_and_quota(host, lane, installed):
    run = run_reader(host, installed, lane)
    assert run.returncode == 0, (run.stdout, run.stderr)
    view = json.loads(run.stdout)
    assert view["schema"] == "wd.capacity-lane-view.v1"
    assert view["execution_allowed"] is False
    rows = {row["lane"]: row for row in view["lanes"]}
    assert len(rows) == len(view["lanes"])
    assert set(rows) == ({lane} if lane else LANES)
    expected = {ref: members for ref, members in POOL_MEMBERS.items() if not lane or lane in members}
    pools = {p["pool_ref"]: p for p in view["pools"]}
    assert len(pools) == len(view["pools"])
    assert {ref: set(p["lanes"]) for ref, p in pools.items()} == expected
    for name, row in rows.items():
        assert name in expected[row["pool_ref"]]
        assert row["mapping_source"] == "operator_declared"
    for ref, pool in pools.items():
        if ref == "codex-account-1":
            window, = pool["windows"]
            assert window["source"] == "codex:account/rateLimits/read"
            assert window["freshness"] == "fresh" and window["remaining_percent"] == 59
        elif ref == "grok-account-1":
            window, = pool["windows"]
            assert window["source"] == "grok-usage-probe"
            assert window["freshness"] == "fresh"
            assert window["remaining_percent"] == 77
        else:
            assert pool["windows"] == []
            assert pool["reason"] == "no_observation"


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("victim", [REBOOT / "wd-capacity-pools.json", Path("tools/wd_capacity_lane_view.py")])
def test_installed_lane_view_refuses_changed_pinned_leaf(host, victim, installed):
    _, release, _ = installed
    with (release / victim).open("ab") as stream:
        stream.write(b"\n")
    run = run_reader(host, installed, "codex-tools-1")
    assert run.returncode == 2, (run.stdout, run.stderr)
    error = json.loads(run.stdout)
    assert error["state"] == "unknown"
    assert error["reason"] == "unverified_capacity_locator"
    assert error["source_verified"] is False and error["execution_allowed"] is False
    assert "lanes" not in error and "pools" not in error


@pytest.fixture
def fill_reset_entry(installed):
    root, release, _ = installed
    gateway = root.parent / "Get-WdCapacityStatus.ps1"
    shutil.copyfile(ROOT / GATEWAY, gateway)
    probe = root.parent / "installed-entry.ps1"
    probe.write_text(
        "param($Gateway,$Root,$View,$Json)\n"
        "function Get-CimInstance { @() }\n"
        "$params = @{InstallRoot=$Root}\n"
        "if ($View -ne 'default') { $params.View = $View; $params.Agent = 'codex-tools-1' }\n"
        "if ($Json -eq 'json') { $params.Json = $true }\n"
        "& $Gateway @params\nexit $LASTEXITCODE\n",
        encoding="ascii",
    )
    return root, release, gateway, probe


def pin_fill_reset(entry, files=FILL_RESET_FILES):
    root, release, _, _ = entry
    manifest_path = release / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    for relative in files:
        target = release / relative
        shutil.copyfile(ROOT / relative, target)
        manifest["files"][str(relative)] = sha(target)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    pointer = root / "current.json"
    fields = json.loads(pointer.read_bytes())
    fields["manifest_sha256"] = sha(manifest_path)
    pointer.write_text(json.dumps(fields), encoding="utf-8")


def run_installed_entry(host, entry, view, output="table"):
    root, _, gateway, probe = entry
    before = {path: sha(path) for path in root.rglob("*") if path.is_file()}
    run = subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-File", str(probe), str(gateway), str(root), view, output],
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    assert before == {path: sha(path) for path in root.rglob("*") if path.is_file()}
    return run


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("output", ["table", "json"])
def test_installed_fill_reset_uses_reviewed_summary(host, output, fill_reset_entry):
    pin_fill_reset(fill_reset_entry)
    run = run_installed_entry(host, fill_reset_entry, "FillReset", output)
    assert run.returncode == 0, (run.stdout, run.stderr)
    if output == "table":
        assert run.stdout.startswith("CAPACITY FILL & RESET SUMMARY")
        assert "codex-tools-1 | codex" in run.stdout
        assert "41.0% | 59.0%" in run.stdout
        assert "codex-lead-1 | codex" not in run.stdout
    else:
        view = json.loads(run.stdout)
        assert view["schema"] == "wd.capacity-fill-reset.v1"
        assert view["execution_allowed"] is False
        assert view["authority"] == "none"
        row, = view["lanes"]
        assert row["lane"] == "codex-tools-1"
        assert row["remaining_percent"] == 59


@pytest.mark.parametrize("host", HOSTS)
def test_installed_fill_reset_refuses_legacy_release_but_keeps_existing_views(host, fill_reset_entry):
    for view, schema in [("default", "wd.capacity-status.v1"), ("Lanes", "wd.capacity-lane-view.v1")]:
        run = run_installed_entry(host, fill_reset_entry, view, "json")
        assert run.returncode == 0, (run.stdout, run.stderr)
        assert json.loads(run.stdout)["schema"] == schema
    run = run_installed_entry(host, fill_reset_entry, "FillReset", "json")
    assert run.returncode == 2, (run.stdout, run.stderr)
    view = json.loads(run.stdout)
    assert view["state"] == "unknown"
    assert view["execution_allowed"] is False
    assert "lanes" not in view


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("victim", FILL_RESET_FILES)
def test_installed_fill_reset_refuses_changed_pinned_code(host, victim, fill_reset_entry):
    pin_fill_reset(fill_reset_entry)
    _, release, _, _ = fill_reset_entry
    with (release / victim).open("ab") as stream:
        stream.write(b"\n")
    run = run_installed_entry(host, fill_reset_entry, "FillReset", "json")
    assert run.returncode == 2, (run.stdout, run.stderr)
    error = json.loads(run.stdout)
    assert error["reason"] == "unverified_capacity_locator"
    assert error["source_verified"] is False and error["execution_allowed"] is False
