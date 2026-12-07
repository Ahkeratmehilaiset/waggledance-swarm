"""Worker wake, operator 2026-12-07: the first inbox monitor of a worker must not skip a
request written between the worker's session start and the monitor's first arm.

Uses the pinned monitor rig of test_wd_monitor_indexed_route on the plain (not indexed) route,
which is the route the worker role files name.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from test_wd_monitor_indexed_route import AGENT, CONTROL, REQUEST, Rig  # noqa: F401
from test_wd_reboot_bundle import LANE_TEST_SHELLS, ROOT

LIBRARY = ROOT / "ops/windows/reboot/WdWorkerLanes.ps1"


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def lane_env(rig):
    # A worker window never has the fleet's paired wake run (the launcher sets it only for fleet
    # lanes), and the lane that runs these tests may have one.
    return {key: value for key, value in rig.environment.items() if not key.upper().startswith("WD_PAIRED_")}


def first_monitor(ps, rig):
    """One pass of the worker's inbox monitor with its default cursor, as the role files arm it."""
    options = [ps, "-NoProfile", "-NonInteractive", "-File", str(rig.monitor), "-Agent", AGENT,
               "-RuntimeRoot", str(rig.runtime), "-TargetedOnly", "-IncludeWakeRequests", "-Json",
               "-PollIntervalMs", "50", "-MaxIterations", "1"]
    done = subprocess.run(options, env=lane_env(rig), capture_output=True, text=True, timeout=60)
    return done.returncode, [json.loads(line) for line in done.stdout.splitlines() if line.strip()], done.stderr


def pin(ps, rig):
    bridge_bin = rig.bundle / "tools-bootstrap/.agent-bridge/bin"
    script = (f". '{LIBRARY}'; Initialize-WdWorkerInboxCursor -BridgeBin '{bridge_bin}' "
              f"-RuntimeRoot '{rig.runtime}' -Agent '{AGENT}'")
    done = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script],
                          env=lane_env(rig), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.parametrize("ps", LANE_TEST_SHELLS)
def test_without_the_pin_a_first_monitor_skips_a_request_written_before_it(ps, rig):
    # The gap Lead reproduced on PR 2251: a fresh cursor starts at the end of the log.
    rig.append(REQUEST)
    code, rows, errors = first_monitor(ps, rig)
    assert code == 0 and rows == [], errors
    rig.append(CONTROL)
    code, rows, errors = first_monitor(ps, rig)
    assert code == 0 and rows == [CONTROL], errors


@pytest.mark.parametrize("ps", LANE_TEST_SHELLS)
def test_a_cursor_pinned_before_the_session_delivers_the_request_and_what_follows(ps, rig):
    assert pin(ps, rig) == "PINNED"
    # The session is published here; a request arrives before the lane arms its monitor.
    rig.append(REQUEST)
    code, rows, errors = first_monitor(ps, rig)
    assert code == 0 and rows == [REQUEST], errors
    # After the arm: the next row is delivered once, the request is not repeated.
    rig.append(CONTROL)
    code, rows, errors = first_monitor(ps, rig)
    assert code == 0 and rows == [CONTROL], errors
    # A later start keeps the lane's own cursor.
    assert pin(ps, rig) == "OK"
