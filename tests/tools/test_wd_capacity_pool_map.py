# SPDX-License-Identifier: BUSL-1.1
import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tools.wd_capacity_pool_map import load_pool_map


DATA = Path(__file__).resolve().parents[2] / "ops/windows/reboot"
MAP = DATA / "wd-capacity-pools.json"
ROSTER = {
    "codex-lead-1": "codex",
    "codex-tools-1": "codex",
    "fable-5": "claude",
    "claude-rco-1": "claude",
    "claude-rco-2": "claude",
    "gemini-build-1": "gemini",
    "grok-build-1": "grok",
}


def load_example(path):
    digest = hashlib.sha256(path.read_bytes()).hexdigest().upper()
    return load_pool_map(path, expected_sha256=digest, roster=ROSTER)


def test_require_roster_coverage():
    pools = load_example(MAP)["pools"]
    assert {lane: pool["provider"] for pool in pools for lane in pool["lanes"]} == ROSTER
    assert {p["pool_ref"]: (p["provider"], p["external_use"]) for p in pools} == {
        "codex-account-1": ("codex", True),
        "claude-account-1": ("claude", True),
        "gemini-account-1": ("gemini", False),
        "grok-account-1": ("grok", False),
    }


def test_reject_pin_mismatch(tmp_path):
    original = MAP.read_bytes()
    path = tmp_path / "pools.json"
    path.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        load_pool_map(path, expected_sha256=hashlib.sha256(original).hexdigest(), roster=ROSTER)


def test_reject_duplicate_lane(tmp_path):
    doc = json.loads(MAP.read_bytes())
    doc["pools"].append(dict(doc["pools"][0], pool_ref="another-account"))
    path = tmp_path / "pools.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate pool assignment"):
        load_example(path)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("lanes", ["foreign"], "roster"),
        ("provider", "claude", "roster"),
        ("external_use", "false", "invalid capacity pool map"),
        ("pool_ref", "claude-account-1", "duplicate pool_ref"),
    ],
)
def test_reject_invalid_declaration(tmp_path, field, value, reason):
    doc = json.loads(MAP.read_bytes())
    doc["pools"][0][field] = value
    path = tmp_path / "pools.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        load_example(path)


def test_reject_duplicate_json_keys(tmp_path):
    path = tmp_path / "pools.json"
    path.write_text('{"pools":[],"pools":[]}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate JSON key"):
        load_example(path)


def test_unmapped_workers_visible_without_invented_pool(tmp_path):
    doc = json.loads(MAP.read_bytes())
    doc["pools"] = [pool for pool in doc["pools"] if pool["provider"] in ("claude", "codex")]
    path = tmp_path / "pools.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert load_example(path) == doc

    # Contract fixture for the opt-in view when two workers have no declared pool.
    unknown = dict(model=None, effort=None, source=None, observed_at=None,
                   freshness="unknown", reason="no_readback")
    membership = {lane: p["pool_ref"] for p in doc["pools"] for lane in p["lanes"]}
    lanes = [
        dict(lane=lane, provider=provider, session_ref=None, pool_ref=membership.get(lane),
             mapping_source="operator_declared" if lane in membership else "unknown",
             declared_profile=unknown, requested=unknown, read_back=unknown, effective=unknown,
             controllable_boundary="unknown", auth_state="unknown", activity_state="unknown")
        for lane, provider in ROSTER.items()
    ]
    view = dict(schema="wd.capacity-lane-view.v1", observed_at="2026-12-07T08:36:56Z",
                execution_allowed=False, lanes=lanes, pools=[
                    dict(p, mapping_source="operator_declared", windows=[], reason="not_sampled")
                    for p in doc["pools"]
                ])
    schema = json.loads((DATA / "wd-capacity-lane-view.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    validator.validate(view)
    assert {row["lane"] for row in lanes if row["pool_ref"] is None} == {"grok-build-1", "gemini-build-1"}
    assert not validator.is_valid(dict(view, execution_allowed=True))
