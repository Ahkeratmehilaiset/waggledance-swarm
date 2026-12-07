# SPDX-License-Identifier: BUSL-1.1
"""Exercise offline admission and duty classification against the RCO2 corpus."""

from datetime import datetime
import json
from pathlib import Path

import pytest

from tools.wd_capacity_replay import admission, classify_duty


CORPUS = Path(__file__).with_name("fixtures") / "capacity_floor_duty"
ADMISSION = json.loads((CORPUS / "admission_cases.json").read_text(encoding="utf-8"))
CLASSIFICATION = json.loads((CORPUS / "duty_classification_cases.json").read_text(encoding="utf-8"))
AS_OF = datetime.fromisoformat(ADMISSION["as_of"])


def pool_report(case):
    if "pool_report_text" in case:
        try:
            return json.loads(case["pool_report_text"])
        except json.JSONDecodeError:
            return None
    return case["pool_report"]


@pytest.mark.parametrize("case", ADMISSION["cases"], ids=lambda case: case["name"])
def test_admission_corpus(case):
    result = admission(
        pool_report(case), case["duty"], case["controls"], lane_pool=case["lane_pool"], as_of=AS_OF,
    )

    assert result["eligible"] is case["expected"]["eligible"]
    assert result["scope"] == case["expected"]["scope"]
    assert set(result).isdisjoint(ADMISSION["forbidden_output_keys"])


@pytest.mark.parametrize("case", CLASSIFICATION["cases"], ids=lambda case: case["name"])
def test_duty_classification_corpus(case):
    item = case["item"]

    assert classify_duty(
        item, CLASSIFICATION["lane"], recognized_rcos=CLASSIFICATION["recognized_rcos"],
        local_action="action" in item,
    ) == case["expected"]


@pytest.mark.parametrize("duty", ADMISSION["invalid_duty_names"])
def test_unknown_duty_is_rejected(duty):
    with pytest.raises(ValueError, match="unknown capacity duty"):
        admission(None, duty, {"provider_refusal": False, "hold": False}, lane_pool=None, as_of=AS_OF)


def test_bridge_event_cannot_supply_a_lane_local_action():
    item = {"agent": "codex-lead-1", "to": "claude-rco-2", "type": "message", "action": "veto_scan"}

    assert classify_duty(item, "claude-rco-2") is None
