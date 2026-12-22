# SPDX-License-Identifier: BUSL-1.1
"""Draft plans must use one verified history for the gate and transcript."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tools.idle_consensus_draft_pr import build_draft_pr_plan
from tools.idle_consensus_to_pr import ConsensusToPrGateError
from waggledance.core.idle_consensus_charter import DEFAULT_CHARTER_PATH, load_charter

PIN = "WD_BRIDGE_EXPECTED_HISTORY"
DAY = "2026-05-18"
FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "idle_protocol"
LINE_SEPARATOR = chr(0x2028)


def _session_rows(note: str = "plain") -> list[bytes]:
    payloads = json.loads((FIXTURES / "soft_convergence.json").read_text(encoding="utf-8"))["events"]
    return [
        _row({"ts_utc": f"{DAY}T00:00:{index:02d}Z", "agent": "codex", "type": "message",
              "status": payload["event_type"], "task_id": f"idle-draft-pr-{index}", "message": note,
              "payload": payload})
        for index, payload in enumerate(payloads, 1)
    ]


def _merge_rows(count: int) -> list[bytes]:
    return [
        _row({"ts_utc": f"{DAY}T01:00:{index:02d}Z", "agent": "codex", "type": "done",
              "status": "auto_merge_done", "task_id": f"earlier-merge-{index}", "payload": {}})
        for index in range(count)
    ]


def _row(event: dict) -> bytes:
    return (json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def _plan(events_path: Path) -> dict:
    return build_draft_pr_plan(
        events_path=events_path,
        changed_paths=["tools/idle_daily_summary.py"],
        diff_text="+ pass\n",
        utc_date=DAY,
        head="codex/idle-consensus-example-branch",
        repo="Ahkeratmehilaiset/waggledance-swarm",
    )


def _whole(tmp_path: Path, monkeypatch, data: bytes) -> dict:
    monkeypatch.delenv(PIN, raising=False)
    folder = tmp_path / "whole"
    folder.mkdir(parents=True)
    (folder / "events.jsonl").write_bytes(data)
    return _plan(folder / "events.jsonl")


def _split(tmp_path: Path, monkeypatch, prefix: bytes, tail: bytes) -> dict:
    # Same layout as setup_split in tests/tools/test_bridge_gate_history.py.
    folder = tmp_path / "split"
    (folder / "archive").mkdir(parents=True)
    digest = hashlib.sha256(prefix + tail).hexdigest()
    pin = f"wd-history-v1-{len(prefix)}-{len(prefix) + len(tail)}-{digest}"
    monkeypatch.setenv(PIN, pin)
    (folder / "events.generation.json").write_text(json.dumps({"generation": pin}), encoding="utf-8")
    (folder / "archive" / f"{digest}.jsonl").write_bytes(prefix)
    (folder / "events.jsonl").write_bytes(tail)
    return _plan(folder / "events.jsonl")


def _filler() -> bytes:
    return _row({"ts_utc": f"{DAY}T02:00:00Z", "agent": "codex", "type": "message", "status": "seen",
                 "task_id": "unrelated", "payload": {}})


def test_raw_line_separator_in_a_valid_row_does_not_change_the_plan(tmp_path, monkeypatch) -> None:
    plain = _whole(tmp_path / "a", monkeypatch, b"".join(_session_rows()))
    marked = _whole(tmp_path / "b", monkeypatch, b"".join(_session_rows("x" + LINE_SEPARATOR + "y")))
    assert plain["decision"] == "draft_pr_plan_ready"
    assert marked["decision"] == plain["decision"]
    assert "idle-soft-001" in marked["draft_pr"]["body"]


def test_session_sealed_before_the_split_is_still_seen(tmp_path, monkeypatch) -> None:
    prefix, tail = b"".join(_session_rows()), _filler()
    whole = _whole(tmp_path, monkeypatch, prefix + tail)
    split = _split(tmp_path, monkeypatch, prefix, tail)
    assert whole["decision"] == "draft_pr_plan_ready"
    assert split["decision"] == whole["decision"]
    assert "idle-soft-001" in split["draft_pr"]["body"]


def test_same_day_merges_sealed_before_the_split_still_count(tmp_path, monkeypatch) -> None:
    quota = int(load_charter(DEFAULT_CHARTER_PATH).daily_quota)
    prefix, tail = b"".join(_merge_rows(quota)), b"".join(_session_rows())
    whole = _whole(tmp_path, monkeypatch, prefix + tail)
    split = _split(tmp_path, monkeypatch, prefix, tail)
    assert whole["decision"] != "draft_pr_plan_ready"
    assert whole["would_create_pr"] is False
    assert split["decision"] == whole["decision"]
    assert split["would_create_pr"] is False


def test_separator_row_in_the_sealed_part_matches_the_whole_history(tmp_path, monkeypatch) -> None:
    prefix, tail = b"".join(_session_rows("x" + LINE_SEPARATOR + "y")), _filler()
    whole = _whole(tmp_path, monkeypatch, prefix + tail)
    split = _split(tmp_path, monkeypatch, prefix, tail)
    assert split["decision"] == whole["decision"] == "draft_pr_plan_ready"


def test_split_with_a_wrong_pin_is_refused_with_the_typed_error(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "split"
    folder.mkdir()
    data = b"".join(_session_rows())
    monkeypatch.setenv(PIN, f"wd-history-v1-0-{len(data)}-{'0' * 64}")
    (folder / "events.generation.json").write_text(
        json.dumps({"generation": f"wd-history-v1-0-{len(data)}-{'0' * 64}"}), encoding="utf-8")
    (folder / "events.jsonl").write_bytes(data)
    with pytest.raises(ConsensusToPrGateError) as excinfo:
        _plan(folder / "events.jsonl")
    assert excinfo.value.report["decision"] == "invalid_events"
    assert excinfo.value.report["exit_code"] == 2


@pytest.mark.parametrize("layout", ["sealed", "active", "whole"])
@pytest.mark.parametrize("marker", ["PRIVATE_MARKER", "_DO_NOT_LEAK"])
def test_idle_payload_marker_stops_at_gate(tmp_path, monkeypatch, layout, marker) -> None:
    rows = _session_rows()
    record = json.loads(rows[0])
    canary = "synthetic-private-note"
    record["payload"]["problem_statement"] += f" {marker} {canary}"
    rows[0] = _row(record)

    with pytest.raises(ConsensusToPrGateError) as excinfo:
        if layout == "whole":
            _whole(tmp_path, monkeypatch, b"".join(rows))
        elif layout == "active":
            _split(tmp_path, monkeypatch, _filler(), b"".join(rows))
        else:
            _split(tmp_path, monkeypatch, rows[0], b"".join(rows[1:]))
    report = excinfo.value.report
    assert report["decision"] == "privacy_marker_refused"
    assert report["exit_code"] == 2
    assert canary not in json.dumps(report)


def test_transcript_contains_only_idle_payloads_in_original_order(tmp_path, monkeypatch) -> None:
    rows = _session_rows(note="envelope-only")
    expected = [json.loads(row)["payload"] for row in rows]
    top_level = _row({**expected[0], "problem_statement": "top-level-only"})
    unrelated = _row({"payload": {"protocol_version": "other.v1", "note": "non-idle-only"}})
    prefix = top_level + rows[0]
    tail = unrelated + b"".join(rows[1:])
    for plan in (_whole(tmp_path, monkeypatch, prefix + tail), _split(tmp_path, monkeypatch, prefix, tail)):
        assert plan["decision"] == "draft_pr_plan_ready"
        body = plan["draft_pr"]["body"]
        transcript = body.split("## Transcript\n\n```json\n", 1)[1].split("\n```", 1)[0]
        assert json.loads(transcript) == expected
        for excluded in ("envelope-only", "top-level-only", "non-idle-only"):
            assert excluded not in body


def test_gate_and_body_share_a_snapshot(tmp_path, monkeypatch):
    from tools import idle_consensus_to_pr as gate

    monkeypatch.delenv(PIN, raising=False)
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"".join(_session_rows()))
    read = gate._history_text

    def change_after_read(*args, **kwargs):
        text = read(*args, **kwargs)
        path.write_bytes(_filler())
        return text

    monkeypatch.setattr(gate, "_history_text", change_after_read)
    assert "idle-soft-001" in _plan(path)["draft_pr"]["body"]
    assert _plan(path)["decision"] == "no_consensus"


@pytest.mark.parametrize("event_key", ["target_proposal_id", "consensus_proposal_id"])
def test_consumed_consensus_cannot_qualify_another_draft(tmp_path, monkeypatch, event_key):
    done = _row({"ts_utc": "2026-05-17T12:00:00Z", "type": "done",
                 "status": "idle_auto_merge_done", "payload": {event_key: "idle-soft-002"}})
    history = _split(tmp_path, monkeypatch, b"".join(_session_rows()) + done, _filler())
    assert history["would_create_pr"] is False
    assert history["operator_review_required"] is True


def test_new_proposal_cannot_borrow_earlier_convergence(tmp_path, monkeypatch):
    earlier = b"".join(_session_rows())
    first = _session_rows()[0].replace(b"idle-soft-", b"idle-new-")
    report = _split(tmp_path, monkeypatch, earlier, first)
    assert report["decision"] == "no_consensus"
    assert not report["would_create_pr"]


def test_draft_only_contains_latest_linked_instance(tmp_path, monkeypatch):
    old = _session_rows()
    latest = [row.replace(b"idle-soft-", b"idle-new-") for row in _session_rows()]
    report = _split(tmp_path, monkeypatch, old[0] + latest[0], b"".join(old[1:] + latest[1:]))
    assert report["would_create_pr"] is True
    assert report["gate_report"]["convergence"]["target_proposal_id"] == "idle-new-002"
    assert "idle-new-001" in report["draft_pr"]["body"]
    assert "idle-soft-" not in report["draft_pr"]["body"]


def test_ambiguous_proposal_identity_blocks_draft(tmp_path, monkeypatch):
    rows = _session_rows()
    assert not _split(tmp_path, monkeypatch, b"".join(rows), rows[0])["would_create_pr"]


@pytest.mark.parametrize("kind", ["soft", "hard"])
@pytest.mark.parametrize("receipt", ["draft", "merge_report", "merge_payload"])
def test_logged_completion_prevents_reuse(tmp_path, monkeypatch, kind, receipt):
    from types import SimpleNamespace
    from tools.idle_consensus_auto_merge import _auto_merged_fields

    monkeypatch.delenv(PIN, raising=False)
    fixture = FIXTURES / f"{kind}_convergence.json"
    rows = b"".join(_row({"type": "message", "payload": p})
                    for p in json.loads(fixture.read_text(encoding="utf-8"))["events"])
    path = tmp_path / "events.jsonl"
    path.write_bytes(rows)
    report = build_draft_pr_plan(
        events_path=path, changed_paths=["tools/idle_daily_summary.py"], diff_text="+ pass\n",
        utc_date=DAY, head="codex/idle-consensus-example-branch",
        repo="Ahkeratmehilaiset/waggledance-swarm", apply=True,
        runner=lambda command: SimpleNamespace(returncode=0, stdout="synthetic"),
    )
    assert report["decision"] == "draft_pr_created"
    if receipt != "draft":
        conv = report["gate_report"]["convergence"]
        target = conv.get("target_proposal_id") or "-".join(conv["finalist_proposal_ids"][:3])
        report = _auto_merged_fields(
            pr_number=123, title="example", consensus_proposal_id=target,
            merge_commit_sha="b" * 40, receipt_bundle_path="example", rate_gate={},
        )
        if receipt == "merge_payload":
            report = report["auto_merge_event_payload"]
    done = _row({"type": "done", "status": "recorded", "payload": report,
                 "ts_utc": "2026-05-17T01:00:00Z"})
    plan = _split(tmp_path, monkeypatch, rows, done)
    assert not plan["would_create_pr"]
    assert "idle proposal already used" in plan["gate_report"]["reasons"]
    other = b"".join(_session_rows()).replace(b"idle-soft-", b"idle-new-")
    assert _whole(tmp_path, monkeypatch, rows + done + other)["would_create_pr"]


@pytest.mark.parametrize("later", [False, True])
def test_unresolved_link_requires_review_even_before_another_session(tmp_path, monkeypatch, later):
    rows = _session_rows()
    rows[3] = rows[3].replace(b"idle-soft-002", b"idle-miss-002")
    tail = b"".join(_session_rows()).replace(b"idle-soft-", b"idle-new-") if later else _filler()
    plan = _split(tmp_path, monkeypatch, b"".join(rows), tail)
    assert not plan["would_create_pr"]
    assert "ambiguous idle proposal references" in plan["gate_report"]["reasons"]


@pytest.mark.parametrize("reverse", [False, True])
def test_report_and_payload_share_execution_quota_rules(tmp_path, monkeypatch, reverse):
    from tools.idle_consensus_auto_merge import _auto_merged_fields, _count_daily_auto_merges

    report = _auto_merged_fields(
        pr_number=123, title="example", consensus_proposal_id="earlier-merge",
        merge_commit_sha="b" * 40, receipt_bundle_path="example", rate_gate={},
    )
    pair = [report, report["auto_merge_event_payload"]]
    if reverse:
        pair.reverse()
    quota = int(load_charter(DEFAULT_CHARTER_PATH).daily_quota)
    before = b"".join(_merge_rows(quota - 2))
    first, second = [_row({"ts_utc": f"{DAY}T11:00:00Z", "type": "done",
                           "status": "recorded", "payload": p}) for p in pair]
    prefix = before + first
    tail = second + b"".join(_session_rows())
    expected = _count_daily_auto_merges([json.loads(r) for r in (prefix + tail).splitlines()], DAY)
    assert expected == quota - 1
    for result in (_whole(tmp_path, monkeypatch, prefix + tail), _split(tmp_path, monkeypatch, prefix, tail)):
        assert result["gate_report"]["rate_gate"]["quota_used"] == expected
        assert result["would_create_pr"]


@pytest.mark.parametrize("payload,status,expected", [
    ({"decision": "auto_merged"}, "recorded", 0),
    ({"auto_merged": "false"}, "recorded", 0),
    ({"auto_merged": 1}, "recorded", 0),
    ({"auto_merged": True}, "recorded", 2),
    ({"decision": "auto_merged"}, "legacy_auto_merge", 2),
    ({"decision": "draft_pr_created"}, "recorded", 0),
])
def test_quota_counts_only_execution_markers(payload, status, expected):
    from tools.idle_consensus_to_pr import _count_daily_auto_merges

    event = {"ts_utc": f"{DAY}T11:00:00Z", "type": "done", "status": status, "payload": payload}
    assert _count_daily_auto_merges([event, event], DAY) == expected


def test_malformed_flag_blocks_reuse_without_counting_a_merge(tmp_path, monkeypatch):
    done = _row({"ts_utc": f"{DAY}T11:00:00Z", "type": "done", "status": "recorded",
                 "payload": {"auto_merged": "true", "consensus_proposal_id": "idle-soft-002"}})
    result = _split(tmp_path, monkeypatch, b"".join(_session_rows()), done)
    assert not result["would_create_pr"]
    assert "idle proposal already used" in result["gate_report"]["reasons"]


@pytest.mark.parametrize("where", [
    "explained", "before", "after", "missing", "raw", "interleaved", "also_after", "partial", "writer",
])
def test_ambiguous_joined_receipt_still_blocks_reuse(tmp_path, monkeypatch, where):
    hard = json.loads((FIXTURES / "hard_convergence.json").read_text(encoding="utf-8"))["events"]
    old = [_row({"type": "message", "payload": p}) for p in hard]
    joined = b"idle-hard-010-idle-hard-009-idle-hard-008"
    new = [r.replace(b"idle-soft-002", joined) for r in _session_rows()]
    key = "target_proposal_id" if where == "raw" else "consensus_proposal_id"
    done = _row({"type": "done", "status": "recorded", "ts_utc": "2026-05-17T01:00:00Z",
                 "payload": {"auto_merged": True, key: joined.decode()}})
    if where == "writer":
        from tools.idle_consensus_auto_merge import _auto_merged_fields

        receipt = _auto_merged_fields(
            pr_number=123, title="example", consensus_proposal_id=joined.decode(),
            merge_commit_sha="b" * 40, receipt_bundle_path="example", rate_gate={},
        )["auto_merge_event_payload"]
        done = _row({"type": "done", "status": "recorded", "ts_utc": "2026-05-17T01:00:00Z",
                     "payload": receipt})
    prefix, tail = b"".join(old) + done, b"".join(new)
    if where == "before":
        prefix = done + b"".join(old)
    elif where == "after":
        prefix, tail = b"".join(old), tail + done
    elif where == "missing":
        prefix = done
    elif where == "interleaved":
        prefix, tail = b"".join(old) + new[0] + done, b"".join(new[1:])
    elif where == "also_after":
        tail += done
    elif where == "partial":
        prefix = b"".join(old[:-1]) + done + old[-1]
    for result in (_whole(tmp_path, monkeypatch, prefix + tail), _split(tmp_path, monkeypatch, prefix, tail)):
        assert not result["would_create_pr"]
        assert "idle proposal already used" in result["gate_report"]["reasons"]
