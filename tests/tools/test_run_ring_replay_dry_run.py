# SPDX-License-Identifier: BUSL-1.1
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tools.run_ring_replay_dry_run import replay


SPEC = dict(run="dry", head="a"*40, slice="case", requirement="b"*64,
            route=["origin", "reader", "builder", "second", "origin"], deadline_ms=100)


def walk(outcomes):
    events = []
    for i, outcome in enumerate(outcomes):
        state = replay(SPEC, events, 99)
        events.append(dict(pin=state["pin"], step=state["step"], lane=state["next"],
                           prev=state["prev"], at_ms=i, outcome=outcome, evidence="c"*64))
    return events


@pytest.mark.parametrize("route", [
    ["OPEN", "CLEAR"],
    ["OPEN", "CLAIM", "ACCEPT"],
    ["OPEN", "CLAIM", "DISPUTE", "SUPPORTED"],
    ["OPEN", "CLAIM", "DISPUTE", "DISPUTED"],
    ["OPEN", "CLAIM", "DISPUTE", "UNCLEAR"],
])
def test_return_requires_origin_and_delivery_before_deadline(route):
    events = walk(route + ["RETURN"])
    assert replay(SPEC, events[:-1], 99)["status"] == "WAIT"
    assert replay(SPEC, events[:-1], 100)["status"] == "MISSING"
    result = replay(SPEC, events, 101)
    assert (result["status"], result["result"], result["next"]) == ("RETURNED", route[-1], None)
    assert replay(SPEC, events + [events[-1]], 101) == {"status": "INVALID"}


@pytest.mark.parametrize(("key", "value"), [
    ("pin", "0"*64), ("lane", "other"), ("step", True), ("prev", "d"*64),
    ("at_ms", 100), ("at_ms", -1), ("at_ms", True), ("evidence", "abc"),
    ("outcome", "ACCEPT"), ("other", 0),
])
def test_invalid_event(key, value):
    events = walk(["OPEN", "CLEAR", "RETURN"])
    events[1][key] = value
    assert replay(SPEC, events, 100) == {"status": "INVALID"}


def test_identity_and_time():
    events = walk(["OPEN", "CLEAR", "RETURN"])
    assert replay(SPEC, events, 1) == {"status": "INVALID"}
    assert replay(dict(SPEC, run="other"), events, 99) == {"status": "INVALID"}
    assert replay(dict(SPEC, route=["a"]*5), [], 1) == {"status": "INVALID"}
    events[-1]["at_ms"] = 0
    assert replay(SPEC, events, 99) == {"status": "INVALID"}


def test_cli():
    script = Path(__file__).resolve().parents[2] / "tools/run_ring_replay_dry_run.py"
    def run(text):
        return subprocess.run([sys.executable, str(script)], input=text, capture_output=True, text=True)
    data = json.dumps(dict(spec=SPEC, events=[], now_ms=0))
    good = run(data)
    assert good.returncode == 0 and json.loads(good.stdout)["status"] == "WAIT"
    for text in ("[]", "bad", '{"now_ms":77,' + data[1:]):
        bad = run(text)
        assert bad.returncode == 2 and json.loads(bad.stdout) == {"status": "INVALID"}
