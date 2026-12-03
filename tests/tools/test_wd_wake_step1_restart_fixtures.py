# SPDX-License-Identifier: BUSL-1.1
"""Check offline restart oracles. These tests never start a waiter or a lane."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path

import pytest

from waggledance.core.bridge_request_contract import (
    reply_matches_request,
    request_content,
    timestamp,
)


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "wake_step1_restart_cases.json"
ORACLE = json.loads(FIXTURE.read_text(encoding="utf-8"))
SCENARIOS = {scenario["case"]: scenario for scenario in ORACLE["scenarios"]}


def _rows(scenario):
    return {row["id"]: row["event"] for row in scenario["canonical_rows"]}


def _checkpoints(case):
    return {step["action"]: step for step in SCENARIOS[case]["checkpoints"]}


def _bound_answer(request, reply):
    return (
        reply["type"] == "message"
        and reply["status"] == "answered"
        and reply_matches_request(request, reply, request["to"])
    )


def _open_debt(prefix, lane):
    entries = list(prefix.items())
    return [
        row_id
        for index, (row_id, row) in enumerate(entries)
        if row.get("request_id")
        and row["status"] == "requested"
        and row["to"] == lane
        and not any(_bound_answer(row, reply) for _, reply in entries[index + 1 :])
    ]


def _is_answer_edge(row_id, prefix, lane):
    keys = list(prefix)
    return any(
        _bound_answer(request, prefix[row_id])
        for request_id in keys[: keys.index(row_id)]
        if (request := prefix[request_id]).get("request_id") and request["agent"] == lane
    )


def test_oracle_describes_exactly_the_three_offline_cases():
    assert ORACLE["schema"] == "wd.test-fixture.wake-step1-restart.v1"
    assert ORACLE["authority_effect"] == "none"
    assert [scenario["case"] for scenario in ORACLE["scenarios"]] == [15, 16, 17]
    assert ORACLE["unmeasured"]


@pytest.mark.parametrize("scenario", ORACLE["scenarios"], ids=lambda case: str(case["case"]))
def test_expected_offers_and_debt_fit_the_canonical_prefix(scenario):
    rows = _rows(scenario)
    assert len(rows) == len(scenario["canonical_rows"])
    keys = list(rows)
    positions = {key: index for index, key in enumerate(keys)}
    start = timestamp(ORACLE["clock_start_utc"])
    event_times = [timestamp(row["ts_utc"]) for row in rows.values()]
    assert all(value is not None and value >= start for value in event_times)
    assert event_times == sorted(event_times)
    for row in rows.values():
        if row.get("request_id"):
            assert row["request_digest"] == hashlib.sha256(
                request_content(row).encode("utf-8")
            ).hexdigest()

    names = [step["action"] for step in scenario["checkpoints"]]
    clocks = [step["at_ms"] for step in scenario["checkpoints"]]
    fences = [positions[step["visible_through"]] for step in scenario["checkpoints"]]
    assert len(names) == len(set(names))
    assert clocks == sorted(set(clocks))
    assert fences == sorted(fences)
    offered = Counter()
    quiet = Counter()

    for step, fence in zip(scenario["checkpoints"], fences, strict=True):
        assert (event_times[fence] - start).total_seconds() * 1000 <= step["at_ms"] + 1e-6
        if step.get("scan_after") is not None:
            assert positions[step["scan_after"]] <= fence
        prefix = {key: rows[key] for key in keys[: fence + 1]}
        expected = step["expected"]
        assert expected["open_debt"] == _open_debt(prefix, scenario["lane"])

        offers = expected["offers"]
        assert len({offer["row"] for offer in offers}) == len(offers)
        for offer in offers:
            row_id = offer["row"]
            assert row_id in prefix
            offered[row_id] += 1
            assert offer["attempt"] == offered[row_id]
            if offer["kind"] == "level":
                assert row_id in expected["open_debt"]
            else:
                assert offer["kind"] == "edge"
                assert offered[row_id] == 1
                assert _is_answer_edge(row_id, prefix, scenario["lane"])
            if offer["via"] == "boot_backlog":
                assert row_id in step["boot_backlog_rows"]
            else:
                assert offer["via"] == "waiter"

        for row_id in expected["quiet_replay"]:
            quiet[row_id] += 1
            assert quiet[row_id] == 1 and offered[row_id] == 1
            assert _is_answer_edge(row_id, prefix, scenario["lane"])
            assert row_id not in {offer["row"] for offer in offers}

    assert scenario["checkpoints"][-1]["expected"]["open_debt"] == scenario["expected_final_open_debt"]
    assert scenario["expected_final_open_debt"] == _open_debt(rows, scenario["lane"])


def test_interrupted_turn_retries_only_open_bound_work_at_the_retry_boundary():
    steps = _checkpoints(15)
    first = steps["first_poll"]
    retry = steps["retry_while_still_due"]
    assert [offer["row"] for offer in first["expected"]["offers"]] == [
        "pending_request", "self_answer_edge",
    ]
    assert steps["interrupted_before_answer"]["expected"]["open_debt"] == ["pending_request"]
    assert steps["waiter_restarted"]["expected"]["offers"] == []
    assert retry["at_ms"] - first["at_ms"] == ORACLE["level_retry_after_ms"]
    assert steps["before_retry_boundary"]["expected"]["offers"] == []
    assert retry["scan_after"] == retry["visible_through"] == "received_ack"
    assert retry["expected"]["offers"] == [
        {"row": "pending_request", "kind": "level", "via": "waiter", "attempt": 2}
    ]
    assert retry["expected"]["quiet_replay"] == ["self_answer_edge"]
    assert steps["after_answer_restart"]["expected"]["offers"] == []


def test_nonrequest_edge_is_not_reoffered_when_restart_rereads_it():
    steps = _checkpoints(16)
    assert steps["first_poll"]["expected"]["offers"] == [
        {"row": "self_answer_edge", "kind": "edge", "via": "waiter", "attempt": 1}
    ]
    retry_scans = [step for action, step in steps.items() if action != "first_poll"]
    assert retry_scans[-1]["at_ms"] - steps["first_poll"]["at_ms"] > 60_000
    assert all(step["scan_after"] == "own_request" for step in retry_scans)
    assert all(step["visible_through"] == "quiet_notice" for step in retry_scans)
    assert all(
        step["expected"] == {"offers": [], "open_debt": [], "quiet_replay": []}
        for step in retry_scans
    )


def test_boot_offer_survives_cursor_overlap_and_only_bound_answer_clears_debt():
    steps = _checkpoints(17)
    assert steps["boot_backlog_written"]["expected"]["offers"] == [
        {"row": "backlog_request", "kind": "level", "via": "boot_backlog", "attempt": 1}
    ]
    overlap = steps["first_turn_overlap"]
    assert overlap["scan_after"] is None and overlap["visible_through"] == "backlog_request"
    for action in ("first_turn_overlap", "receipt_visible", "wrong_nonce_visible"):
        assert steps[action]["expected"]["offers"] == []
        assert steps[action]["expected"]["open_debt"] == ["backlog_request"]
    assert steps["bound_answer_visible"]["expected"]["open_debt"] == []
