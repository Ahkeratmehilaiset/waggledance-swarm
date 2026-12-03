# SPDX-License-Identifier: BUSL-1.1
"""Check offline step 1 restart contract oracles.

These tests verify synthetic fixture consistency and canonical debt parity
through the canonical bridge log reader (`read_bridge_log`) and
`bridge_next_action._open_requests_for_agent`. They never start a waiter,
persist a real cursor/lease, or exercise live pilot delivery; actual waiter and
restart behavior remains explicitly unmeasured.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path

import pytest

from tools.bridge_next_action import _open_requests_for_agent
from waggledance.core.bridge_log_reader import BridgeReadStatus, read_bridge_log
from waggledance.core.bridge_request_contract import (
    reply_matches_request,
    request_content,
    timestamp,
)


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "wake_step1_restart_cases.json"
ORACLE = json.loads(FIXTURE.read_text(encoding="utf-8"))
SCENARIOS = {scenario["case"]: scenario for scenario in ORACLE["scenarios"]}
ALLOWED_DELIVERY_REASONS = {
    "initial_offer",
    "pre_cursor_crash_redelivery",
    "timed_reminder_15m",
}


def _rows(scenario):
    return {row["id"]: row["event"] for row in scenario["canonical_rows"]}


def _checkpoints(scenario_or_case):
    scenario = SCENARIOS[scenario_or_case] if isinstance(scenario_or_case, int) else scenario_or_case
    return {step["action"]: step for step in scenario["checkpoints"]}


def _expand_timelines():
    """Return every primary scenario plus any branched alternate endings as full timelines."""
    timelines = []
    for scenario in ORACLE["scenarios"]:
        timelines.append((str(scenario["case"]), scenario))
        for ending in scenario.get("alternate_endings", []):
            row_ids = [row["id"] for row in scenario["canonical_rows"]]
            cp_names = [step["action"] for step in scenario["checkpoints"]]
            row_cut = row_ids.index(ending["branch_after_row"]) + 1
            cp_cut = cp_names.index(ending["branch_after_checkpoint"]) + 1
            branched = {
                "case": scenario["case"],
                "name": ending["name"],
                "lane": scenario["lane"],
                "canonical_rows": (
                    scenario["canonical_rows"][:row_cut] + ending["additional_canonical_rows"]
                ),
                "checkpoints": scenario["checkpoints"][:cp_cut] + ending["checkpoints"],
                "expected_final_open_debt": ending["expected_final_open_debt"],
            }
            timelines.append((f"{scenario['case']}:{ending['name']}", branched))
    return timelines


TIMELINES = _expand_timelines()


def _bound_answer(request, reply):
    return (
        reply["type"] == "message"
        and reply["status"] == "answered"
        and reply_matches_request(request, reply, request["to"])
    )


def _canonical_open_debt_via_reader(tmp_path: Path, prefix: dict[str, dict], lane: str, label: str):
    """Serialize prefix to JSONL and read back through canonical read_bridge_log."""
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in label)
    case_dir = tmp_path / safe
    case_dir.mkdir(parents=True, exist_ok=True)
    log_path = case_dir / "events.jsonl"
    gen_path = case_dir / "generation.json"
    gen_path.write_text('{"generation":"fixture-step1-g1"}', encoding="utf-8")
    raw = b"".join(
        json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\n"
        for event in prefix.values()
    )
    log_path.write_bytes(raw)
    read_result = read_bridge_log(
        log_path,
        generation_path=gen_path,
        max_bytes=4 * 1024**2,
        max_rows=1000,
    )
    assert read_result.status == BridgeReadStatus.OK, read_result.reason
    assert len(read_result.rows) == len(prefix)

    id_by_request_id = {
        row["request_id"]: row_id
        for row_id, row in prefix.items()
        if row.get("request_id")
    }
    open_events = _open_requests_for_agent(agent=lane, events=read_result.rows)
    return [id_by_request_id[event["request_id"]] for event in open_events]


def _is_edge_row(row_id, prefix, lane):
    row = prefix[row_id]
    if row.get("type") != "message" or row.get("to") != lane:
        return False
    requester = row.get("in_reply_to_requester") or {}
    if row.get("status") == "answered" and requester.get("agent") == lane:
        keys = list(prefix)
        return any(
            _bound_answer(prefix[req_id], row)
            for req_id in keys[: keys.index(row_id)]
            if prefix[req_id].get("request_id") and prefix[req_id]["agent"] == lane
        )
    if (
        not row.get("request_id")
        and row.get("agent") == "operator"
        and row.get("status") == "info"
    ):
        return True
    return False


def _is_quiet_row(row):
    payload = row.get("payload") or {}
    if row.get("type") == "message" and row.get("status") == "notice":
        return payload.get("notification") == "informational"
    if row.get("type") == "message" and row.get("status") == "superseded":
        return bool(row.get("in_reply_to_request_id"))
    return False


def test_oracle_describes_exactly_the_three_offline_cases_and_clean_encoding():
    raw_bytes = FIXTURE.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    assert ORACLE["schema"] == "wd.test-fixture.wake-step1-restart.v1"
    assert ORACLE["authority_effect"] == "none"
    assert ORACLE["plan"]["section"] == "v4 step 1 test data cases 15-17"
    assert ORACLE["plan"]["section"].isascii()
    assert ORACLE["level_retry_after_ms"] == 900_000
    assert ORACLE["max_level_offers_per_request"] == 2
    assert [scenario["case"] for scenario in ORACLE["scenarios"]] == [15, 16, 17]
    assert [ending["name"] for ending in SCENARIOS[17]["alternate_endings"]] == [
        "boot_backlog_bound_answer_completion"
    ]
    unmeasured_text = " ".join(ORACLE["unmeasured"]).lower()
    assert "actual waiter" in unmeasured_text
    assert "restart" in unmeasured_text
    assert "live pilot" in unmeasured_text


@pytest.mark.parametrize(
    ("timeline_id", "scenario"),
    TIMELINES,
    ids=[timeline_id for timeline_id, _ in TIMELINES],
)
def test_expected_offers_delivery_ids_and_canonical_debt_fit_prefix(
    tmp_path, timeline_id, scenario
):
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

    initial_delivery_id: dict[str, str] = {}
    initial_offer_ms: dict[str, int] = {}
    distinct_deliveries: dict[str, list[str]] = {}
    quiet_replays = Counter()
    quiet_rows_seen = Counter()

    for idx, (step, fence) in enumerate(zip(scenario["checkpoints"], fences, strict=True)):
        assert isinstance(step["cursor_persisted"], bool)
        assert (event_times[fence] - start).total_seconds() * 1000 <= step["at_ms"] + 1e-6
        if step.get("scan_after") is not None:
            assert positions[step["scan_after"]] <= fence

        prefix = {key: rows[key] for key in keys[: fence + 1]}
        expected = step["expected"]
        assert expected["open_debt"] == _canonical_open_debt_via_reader(
            tmp_path, prefix, scenario["lane"], f"{timeline_id}_{idx}_{step['action']}"
        )

        offers = expected["offers"]
        offer_rows = [offer["row"] for offer in offers]
        assert len(set(offer_rows)) == len(offer_rows)

        for offer in offers:
            row_id = offer["row"]
            delivery_id = offer["delivery_id"]
            reason = offer["delivery_reason"]
            assert row_id in prefix
            assert isinstance(delivery_id, str) and delivery_id
            assert reason in ALLOWED_DELIVERY_REASONS

            seen_ids = distinct_deliveries.setdefault(row_id, [])
            if reason == "initial_offer":
                assert row_id not in initial_delivery_id
                assert offer["attempt"] == 1
                initial_delivery_id[row_id] = delivery_id
                initial_offer_ms[row_id] = step["at_ms"]
                seen_ids.append(delivery_id)
            elif reason == "pre_cursor_crash_redelivery":
                assert step["cursor_persisted"] is False
                assert offer["attempt"] == 1
                assert delivery_id == initial_delivery_id[row_id]
            elif reason == "timed_reminder_15m":
                assert offer["kind"] == "level"
                assert offer["attempt"] == 2
                assert delivery_id != initial_delivery_id[row_id]
                assert delivery_id not in seen_ids
                assert step["at_ms"] - initial_offer_ms[row_id] == ORACLE["level_retry_after_ms"]
                seen_ids.append(delivery_id)

            if offer["kind"] == "level":
                assert row_id in expected["open_debt"]
                assert len(seen_ids) <= ORACLE["max_level_offers_per_request"]
            else:
                assert offer["kind"] == "edge"
                assert len(seen_ids) == 1
                assert _is_edge_row(row_id, prefix, scenario["lane"])

            if offer["via"] == "boot_backlog":
                assert row_id in step["boot_backlog_rows"]
            else:
                assert offer["via"] == "waiter"

        for row_id in expected["quiet_replay"]:
            quiet_replays[row_id] += 1
            assert quiet_replays[row_id] == 1
            assert row_id in initial_delivery_id
            assert _is_edge_row(row_id, prefix, scenario["lane"])
            assert row_id not in offer_rows

        for row_id in expected["quiet_rows"]:
            quiet_rows_seen[row_id] += 1
            assert quiet_rows_seen[row_id] == 1
            assert row_id in prefix
            assert row_id not in offer_rows
            assert _is_quiet_row(prefix[row_id])

    assert scenario["checkpoints"][-1]["expected"]["open_debt"] == scenario["expected_final_open_debt"]
    assert scenario["expected_final_open_debt"] == _canonical_open_debt_via_reader(
        tmp_path, rows, scenario["lane"], f"{timeline_id}_final"
    )


def test_case15_restart_before_and_after_cursor_reminder_and_no_third_offer():
    steps = _checkpoints(15)
    first = steps["first_poll"]
    pre_cursor = steps["restart_before_cursor_save"]
    post_cursor = steps["restart_after_cursor_save"]
    before_retry = steps["before_retry_boundary"]
    retry = steps["retry_while_still_due"]
    no_third = steps["beyond_second_retry_window_no_third_offer"]

    assert first["cursor_persisted"] is False
    assert [offer["row"] for offer in first["expected"]["offers"]] == [
        "pending_request",
        "self_answer_edge",
    ]
    first_by_row = {offer["row"]: offer for offer in first["expected"]["offers"]}

    assert pre_cursor["cursor_persisted"] is False
    assert pre_cursor["scan_after"] is None
    pre_by_row = {offer["row"]: offer for offer in pre_cursor["expected"]["offers"]}
    for row_id in ("pending_request", "self_answer_edge"):
        assert pre_by_row[row_id]["delivery_id"] == first_by_row[row_id]["delivery_id"]
        assert pre_by_row[row_id]["attempt"] == 1
        assert pre_by_row[row_id]["delivery_reason"] == "pre_cursor_crash_redelivery"

    assert steps["interrupted_before_answer"]["expected"]["open_debt"] == ["pending_request"]
    assert post_cursor["cursor_persisted"] is True
    assert post_cursor["expected"]["offers"] == []
    assert post_cursor["expected"]["open_debt"] == ["pending_request"]

    assert before_retry["at_ms"] - first["at_ms"] == ORACLE["level_retry_after_ms"] - 1
    assert before_retry["expected"]["offers"] == []
    assert retry["at_ms"] - first["at_ms"] == ORACLE["level_retry_after_ms"]
    assert retry["expected"]["offers"] == [
        {
            "row": "pending_request",
            "kind": "level",
            "via": "waiter",
            "attempt": 2,
            "delivery_id": "deliv-15-pending-reminder-15m",
            "delivery_reason": "timed_reminder_15m",
        }
    ]
    assert retry["expected"]["offers"][0]["delivery_id"] != first_by_row["pending_request"]["delivery_id"]
    assert retry["expected"]["quiet_replay"] == ["self_answer_edge"]

    assert no_third["at_ms"] - retry["at_ms"] == ORACLE["level_retry_after_ms"]
    assert no_third["expected"] == {
        "offers": [],
        "open_debt": ["pending_request"],
        "quiet_replay": [],
        "quiet_rows": [],
    }

    assert steps["bound_answer_visible"]["expected"]["open_debt"] == []
    assert steps["after_answer_restart"]["expected"] == {
        "offers": [],
        "open_debt": [],
        "quiet_replay": [],
        "quiet_rows": [],
    }


def test_case16_nonrequest_edges_stay_silent_beyond_rate_and_reminder_windows():
    steps = _checkpoints(16)
    first = steps["first_poll"]
    assert [offer["row"] for offer in first["expected"]["offers"]] == [
        "self_answer_edge",
        "operator_remark_edge",
    ]
    assert first["expected"]["quiet_rows"] == ["quiet_notice"]

    retry_scans = [step for action, step in steps.items() if action != "first_poll"]
    assert steps["after_nonrequest_rate_window"]["at_ms"] - first["at_ms"] > 60_000
    assert steps["beyond_reminder_window"]["at_ms"] - first["at_ms"] > ORACLE["level_retry_after_ms"]
    assert all(step["scan_after"] == "own_request" for step in retry_scans)
    assert all(step["visible_through"] == "quiet_notice" for step in retry_scans)
    assert all(
        step["expected"] == {"offers": [], "open_debt": [], "quiet_replay": [], "quiet_rows": []}
        for step in retry_scans
    )


def test_case17_both_endings_close_debt_and_stay_quiet_on_restart_via_canonical_reader(tmp_path):
    timelines = dict(TIMELINES)
    superseded_timeline = timelines["17"]
    bound_answer_timeline = timelines["17:boot_backlog_bound_answer_completion"]

    # Both endings share the exact same boot backlog prefix through wrong_nonce_answer.
    assert superseded_timeline["canonical_rows"][:3] == bound_answer_timeline["canonical_rows"][:3]
    assert superseded_timeline["checkpoints"][:4] == bound_answer_timeline["checkpoints"][:4]

    # Ending 1 (retained): requester supersession after single +15m reminder and no third offer.
    sup_steps = _checkpoints(superseded_timeline)
    boot = sup_steps["boot_backlog_written"]
    overlap = sup_steps["first_turn_overlap"]
    before_rem = sup_steps["before_boot_reminder_boundary"]
    reminder = sup_steps["unanswered_boot_backlog_reminder"]
    no_third = sup_steps["beyond_boot_reminder_no_third_offer"]
    closeout = sup_steps["closeout_visible"]
    closeout_restart = sup_steps["after_closeout_restart"]

    assert boot["expected"]["offers"] == [
        {
            "row": "backlog_request",
            "kind": "level",
            "via": "boot_backlog",
            "attempt": 1,
            "delivery_id": "deliv-17-boot-initial",
            "delivery_reason": "initial_offer",
        }
    ]
    assert overlap["scan_after"] is None and overlap["visible_through"] == "backlog_request"
    for action in (
        "first_turn_overlap",
        "receipt_visible",
        "wrong_nonce_visible",
        "before_boot_reminder_boundary",
    ):
        assert sup_steps[action]["expected"]["offers"] == []
        assert sup_steps[action]["expected"]["open_debt"] == ["backlog_request"]

    assert before_rem["at_ms"] - boot["at_ms"] == ORACLE["level_retry_after_ms"] - 1
    assert reminder["at_ms"] - boot["at_ms"] == ORACLE["level_retry_after_ms"]
    assert reminder["expected"]["offers"] == [
        {
            "row": "backlog_request",
            "kind": "level",
            "via": "waiter",
            "attempt": 2,
            "delivery_id": "deliv-17-boot-reminder-15m",
            "delivery_reason": "timed_reminder_15m",
        }
    ]
    assert reminder["expected"]["offers"][0]["delivery_id"] != boot["expected"]["offers"][0]["delivery_id"]
    assert no_third["at_ms"] - reminder["at_ms"] == ORACLE["level_retry_after_ms"]
    assert no_third["expected"] == {
        "offers": [],
        "open_debt": ["backlog_request"],
        "quiet_replay": [],
        "quiet_rows": [],
    }
    assert closeout["expected"] == {
        "offers": [],
        "open_debt": [],
        "quiet_replay": [],
        "quiet_rows": ["requester_closeout"],
    }
    assert closeout_restart["scan_after"] is None
    assert closeout_restart["expected"] == {
        "offers": [],
        "open_debt": [],
        "quiet_replay": [],
        "quiet_rows": [],
    }

    # Verify requester supersession closure via canonical bridge log reader.
    sup_rows = _rows(superseded_timeline)
    assert _canonical_open_debt_via_reader(
        tmp_path,
        {k: sup_rows[k] for k in ("backlog_request", "received_ack", "wrong_nonce_answer")},
        superseded_timeline["lane"],
        "case17_before_closeout",
    ) == ["backlog_request"]
    assert (
        _canonical_open_debt_via_reader(
            tmp_path, sup_rows, superseded_timeline["lane"], "case17_after_closeout"
        )
        == []
    )

    # Ending 2 (added): successful bound_answer clears debt and stays quiet on restart.
    ans_steps = _checkpoints(bound_answer_timeline)
    ans_visible = ans_steps["bound_answer_visible"]
    ans_restart = ans_steps["after_answer_restart"]
    ans_beyond = ans_steps["after_answer_beyond_reminder"]
    ans_rows = _rows(bound_answer_timeline)

    assert _bound_answer(ans_rows["backlog_request"], ans_rows["bound_answer"])
    assert not _bound_answer(ans_rows["backlog_request"], ans_rows["wrong_nonce_answer"])
    assert ans_visible["at_ms"] == 4800
    assert ans_visible["expected"] == {
        "offers": [],
        "open_debt": [],
        "quiet_replay": [],
        "quiet_rows": [],
    }
    assert ans_restart["scan_after"] is None
    assert ans_restart["expected"] == {
        "offers": [],
        "open_debt": [],
        "quiet_replay": [],
        "quiet_rows": [],
    }
    assert ans_beyond["scan_after"] is None
    assert ans_beyond["at_ms"] - boot["at_ms"] > ORACLE["level_retry_after_ms"]
    assert ans_beyond["expected"] == {
        "offers": [],
        "open_debt": [],
        "quiet_replay": [],
        "quiet_rows": [],
    }

    # Verify bound-answer closure via canonical bridge log reader.
    assert _canonical_open_debt_via_reader(
        tmp_path,
        {k: ans_rows[k] for k in ("backlog_request", "received_ack", "wrong_nonce_answer")},
        bound_answer_timeline["lane"],
        "case17_before_bound_answer",
    ) == ["backlog_request"]
    assert (
        _canonical_open_debt_via_reader(
            tmp_path, ans_rows, bound_answer_timeline["lane"], "case17_after_bound_answer"
        )
        == []
    )
