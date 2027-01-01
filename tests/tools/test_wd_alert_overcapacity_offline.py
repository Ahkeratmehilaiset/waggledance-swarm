# SPDX-License-Identifier: BUSL-1.1
"""Keep excess ledger counts visible as a latched anomaly at startup.

No sender and no live ledger. The startup script is not launched. The test
runs only Assert-WdPassiveAlert and the three helpers it calls, with the
same DateKind String guard the script uses when that parameter exists.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from tools import wd_bridge_mind_session as session

AGENT = "codex-lead-1"
THREAD = "aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb"
AS_OF = datetime(2026, 12, 30, 17, 0, tzinfo=timezone.utc)
_START = "    function Assert-WdMindObject("
_END = "    function Assert-WdMindDirectStatus("


def _ledger(count: int) -> bytes:
    body = {
        "schema": "wd.continuity-alert-ledger.v1",
        "agent": AGENT,
        "thread_id": THREAD,
        "entries": [
            {"key": hashlib.sha256(b"own-%d" % index).hexdigest(), "status": "published"}
            for index in range(count)
        ],
    }
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def _view(folder: Path) -> dict:
    return session._alert_passive_status(
        ledger_dir=folder, thread_id=THREAD, agent=AGENT, as_of=AS_OF
    )


def _validator_text() -> str:
    source = (_REPO / "ops/windows/reboot/Invoke-WdMindStartupRead.ps1").read_text(encoding="utf-8")
    start = source.index(_START)
    end = source.index(_END)
    if end <= start:
        raise AssertionError("startup validator span is empty")
    return source[start:end]


def _pwsh() -> str:
    found = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if found:
        return found
    pytest.skip("pwsh not found")


def _startup(tmp_path: Path, view: dict) -> str:
    folder = tmp_path / "startup-check"
    folder.mkdir(parents=True)
    view_path = folder / "view.json"
    view_path.write_text(json.dumps(view), encoding="utf-8")
    script = folder / "check.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        + _validator_text()
        + "\n"
        + "$utf8 = [System.Text.UTF8Encoding]::new($false)\n"
        + "$raw = [System.IO.File]::ReadAllText($env:OVER83_VIEW, $utf8)\n"
        + "$jsonArgs = @{ ErrorAction = 'Stop' }\n"
        + "if ((Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')) {\n"
        + "    $jsonArgs.DateKind = 'String'\n"
        + "}\n"
        + "$alert = $raw | ConvertFrom-Json @jsonArgs\n"
        + "try {\n"
        + "    Assert-WdPassiveAlert $alert $env:OVER83_LANE $env:OVER83_ASOF\n"
        + "    Write-Output 'accepted'\n"
        + "} catch {\n"
        + "    if ([string]$_.Exception.Message -eq 'shape') { Write-Output 'shape'; exit 0 }\n"
        + "    Write-Error $_.Exception.Message\n"
        + "    exit 1\n"
        + "}\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["OVER83_VIEW"] = str(view_path)
    env["OVER83_LANE"] = str(view["lane"])
    env["OVER83_ASOF"] = str(view["as_of_utc"])
    completed = subprocess.run(
        [_pwsh(), "-NoProfile", "-NonInteractive", "-File", str(script)],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, (completed.returncode, completed.stdout, completed.stderr)
    return completed.stdout.strip().splitlines()[-1]


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "lane" / ".codex-audit" / "wd-turn-loop"
    path.mkdir(parents=True)
    return path


def test_startup_accepts_over_capacity_only_as_latched_unknown(folder: Path, tmp_path: Path) -> None:
    source = _REPO / "ops/windows/reboot/Invoke-WdMindStartupRead.ps1"
    before_source = source.read_bytes()
    outcomes = {}
    for count in (256, 257):
        ledger = folder / ("continuity-alert-v1-" + THREAD + ".json")
        raw = _ledger(count)
        ledger.write_bytes(raw)
        view = _view(folder)
        assert ledger.read_bytes() == raw
        assert view["observation_status"] == ("UNKNOWN" if count > 256 else "OBSERVED")
        assert view["reason"] == ("ledger_over_capacity" if count > 256 else "observed")
        assert view["used_slots"] == count
        assert view["latched_overflow"] is True
        assert view["overflow_record"] == "ABSENT"
        assert view["dropped_count_lower_bound"] is None
        outcomes[count] = _startup(tmp_path / str(count), view)
    assert outcomes[256] == "accepted"
    assert outcomes[257] == "accepted"
    for i, patch in enumerate([
        dict(observation_status="OBSERVED", reason="observed"),
        dict(latched_overflow=False), dict(used_slots=256), dict(used_slots=4097),
        dict(queue_depth=257, uncertain_slots=1),
    ]):
        assert _startup(tmp_path / f"bad{i}", dict(view, **patch)) == "shape"
    assert source.read_bytes() == before_source
