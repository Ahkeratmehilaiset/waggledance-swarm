# SPDX-License-Identifier: BUSL-1.1
"""Both RCO gates must see the same pre-cut bytes and subsequent decisions."""
import hashlib
import json

import pytest

from tools import check_bridge_changes_requested as veto
from tools import check_rco_pass_present as approval
from tools import check_promotion_eligible as promotion
from tools import idle_consensus_auto_merge as auto_merge

PIN = "WD_BRIDGE_EXPECTED_HISTORY"
HEAD = "a" * 40
AUTHOR = "codex-lead-1"
TASK = "test/gate-history"
SIBLINGS = [promotion._read_events_fail_closed, auto_merge._read_bridge_events]
SEPARATORS = ["\u2028", "\u0085", "\u2029"]


def row(status):
    return json.dumps({
        "ts_utc": "2026-01-01T00:00:00Z",
        "agent": "claude-rco-1",
        "agent_uuid": "2b2f6ff9-06c2-4ec8-b526-f10071ce7103",
        "task_id": TASK,
        "type": "decision",
        "status": status,
        "payload": {"exact_head": HEAD},
    }).encode() + b"\r\n"


def setup_split(path, monkeypatch, prefix, tail):
    digest = hashlib.sha256(prefix + tail).hexdigest()
    pin = f"wd-history-v1-{len(prefix)}-{len(prefix)+len(tail)}-{digest}"
    monkeypatch.setenv(PIN, pin)
    marker = path / "events.generation.json"
    marker.write_text(json.dumps({"generation": pin}), encoding="utf-8")
    (path / "archive").mkdir()
    part = path / "archive" / f"{digest}.jsonl"
    part.write_bytes(prefix)
    active = path / "events.jsonl"
    active.write_bytes(tail)
    return part, active, marker


@pytest.mark.parametrize("reader", [veto._read_events, approval._read_events])
def test_unrotated_history_unchanged(tmp_path, monkeypatch, reader):
    monkeypatch.delenv(PIN, raising=False)
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"\xef\xbb\xbfnull\n{}")
    assert reader(path) == [{}]
    (tmp_path / "events.generation.json").write_bytes(b'{"generation":"old-v2"}')
    assert reader(path) == [{}]


@pytest.mark.parametrize("first,second", [
    ("changes_requested", "seen"),
    ("changes_requested", "changes_requested_resolved"),
    ("rco_pass", "changes_requested"),
    ("rco_pass", "seen"),
])
def test_split_verdict_matches_unsplit(tmp_path, monkeypatch, first, second):
    monkeypatch.delenv(PIN, raising=False)
    whole = tmp_path / "whole.jsonl"
    prefix, tail = row(first), row(second)
    whole.write_bytes(prefix + tail)
    expected = veto._read_events(whole)
    _, active, _ = setup_split(tmp_path, monkeypatch, prefix, tail)
    for reader in (veto._read_events, approval._read_events):
        events = reader(active)
        assert events == expected
        assert veto.check_bridge_clear_to_merge(
            events=events, task_id=TASK, merging_agent=AUTHOR,
        )["clear_to_merge"] == veto.check_bridge_clear_to_merge(
            events=expected, task_id=TASK, merging_agent=AUTHOR,
        )["clear_to_merge"]
        assert approval.check_rco_pass_present(
            events=events, task_id=TASK, author_agent=AUTHOR, head=HEAD,
        ) == approval.check_rco_pass_present(
            events=expected, task_id=TASK, author_agent=AUTHOR, head=HEAD,
        )
    active.write_bytes(tail + row("changes_requested"))
    assert not veto.check_bridge_clear_to_merge(
        events=veto._read_events(active), task_id=TASK, merging_agent=AUTHOR,
    )["clear_to_merge"]


@pytest.mark.parametrize("damage", [
    "no_pin", "no_marker", "mismatch", "missing", "overlap", "gap", "rewrite",
    "partial", "wrong_boundary", "empty_tail", "malformed_marker",
])
def test_incomplete_history_is_not_a_verdict(tmp_path, monkeypatch, damage):
    prefix, tail = row("changes_requested"), row("rco_pass")
    if damage == "wrong_boundary":
        prefix, tail = prefix[:-2], prefix[-2:] + tail
    part, active, marker = setup_split(tmp_path, monkeypatch, prefix, tail)
    if damage == "no_pin":
        monkeypatch.delenv(PIN)
    elif damage == "no_marker":
        marker.unlink()
    elif damage == "mismatch":
        monkeypatch.setenv(PIN, "wrong")
    elif damage == "missing":
        part.unlink()
    elif damage == "overlap":
        active.write_bytes(prefix + tail)
    elif damage == "gap":
        active.write_bytes(tail[1:] + b" ")
    elif damage == "rewrite":
        part.write_bytes(prefix.replace(b"requested", b"withdrawn"))
    elif damage == "partial":
        active.write_bytes(tail + b"{}")
    elif damage == "empty_tail":
        active.write_bytes(b"")
    elif damage == "malformed_marker":
        marker.write_bytes(b"{")
    for reader in (veto._read_events, approval._read_events):
        with pytest.raises(ValueError):
            reader(active)


def test_approval_then_new_veto(tmp_path, monkeypatch):
    _, active, _ = setup_split(tmp_path, monkeypatch, row("rco_pass"), b"null\n")

    def verdict():
        return approval.check_rco_pass_present(
            events=approval._read_events(active), task_id=TASK, author_agent=AUTHOR, head=HEAD,
        )

    assert verdict()["ok"] is True
    with active.open("ab") as stream:
        stream.write(row("changes_requested"))
    assert verdict()["decision"] == "vetoed_after_pass"


@pytest.mark.parametrize("linked", ["archive", "tail", "marker"])
def test_split_refuses_shared_leaf(tmp_path, monkeypatch, linked):
    part, active, marker = setup_split(tmp_path, monkeypatch, row("rco_pass"), b"{}\n")
    (tmp_path / "alias").hardlink_to({"archive": part, "tail": active, "marker": marker}[linked])
    with pytest.raises(ValueError):
        veto._read_events(active)


def test_refuse_generation_transition(tmp_path, monkeypatch):
    _, active, marker = setup_split(tmp_path, monkeypatch, row("rco_pass"), b"{}\n")
    read_part = veto._history_part

    def change_generation(path, *args):
        data = read_part(path, *args)
        if path == active:
            marker.unlink()
        return data

    monkeypatch.setattr(veto, "_history_part", change_generation)
    with pytest.raises(ValueError, match="generation changed"):
        veto._read_events(active)


def test_reserved_marker_without_pin_blocks(tmp_path, monkeypatch):
    monkeypatch.delenv(PIN, raising=False)
    active = tmp_path / "events.jsonl"
    active.write_bytes(b"{}\n")
    (tmp_path / "events.generation.json").write_bytes(b'{"generation":"wd-history-v2-unknown"}')
    with pytest.raises(ValueError):
        veto._read_events(active)


def test_active_growth_after_snapshot_is_visible_next_read(tmp_path, monkeypatch):
    _, active, _ = setup_split(tmp_path, monkeypatch, row("rco_pass"), b"null\n")
    original = veto.os.fdopen

    def append_during_read(descriptor, *args, **kwargs):
        stream = original(descriptor, *args, **kwargs)
        if veto.os.path.samestat(veto.os.fstat(descriptor), active.stat()):
            read = stream.read

            def with_append(*args, **kwargs):
                stream.read = read
                with active.open("ab") as writer:
                    writer.write(row("changes_requested"))
                return read(*args, **kwargs)

            stream.read = with_append
        return stream

    with monkeypatch.context() as m:
        m.setattr(veto.os, "fdopen", append_during_read)
        events = veto._read_events(active)
    assert [event["status"] for event in events] == ["rco_pass"]
    assert [event["status"] for event in veto._read_events(active)] == [
        "rco_pass", "changes_requested",
    ]


def test_partial_after_new_veto_refuses_verdict(tmp_path, monkeypatch):
    _, active, _ = setup_split(tmp_path, monkeypatch, row("rco_pass"), b"null\n")
    with active.open("ab") as writer:
        writer.write(row("changes_requested") + b'{"status":')
    with pytest.raises(ValueError, match="incomplete"):
        veto._read_events(active)


def test_wrong_marker_blocks_both_clis(tmp_path, monkeypatch, capsys):
    shared = tmp_path / "shared"
    shared.mkdir()
    _, active, marker = setup_split(shared, monkeypatch, row("rco_pass"), b"null\n")
    marker.write_bytes(b'{"generation":"old-v2"}')
    monkeypatch.setattr(veto, "check_accepted_queue_complete", lambda **kw: {
        "ok": True, "complete": True,
    })
    for gate, options in [
        (veto, ["--from-agent", AUTHOR, "--bridge-root", str(tmp_path)]),
        (approval, ["--head", HEAD, "--author-agent", AUTHOR, "--events", str(active)]),
    ]:
        assert gate.main(["--task-id", TASK, "--json", *options]) == 2
        result = json.loads(capsys.readouterr().out)
        assert result["ok"] is False
        assert result["decision"] == "invalid_events_file"


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("name", ["events.chain.json", "events.seal-intent.json"])
@pytest.mark.parametrize("late", [False, True])
def test_unbound_chain_artifact(tmp_path, monkeypatch, split, name, late):
    monkeypatch.delenv(PIN, raising=False)
    if split:
        _, active, _ = setup_split(tmp_path, monkeypatch, row("seen"), row("rco_pass"))
    else:
        active = tmp_path / "events.jsonl"
        active.write_bytes(row("rco_pass"))
    assert approval._read_events(active)[-1]["status"] == "rco_pass"
    artifact = tmp_path / name
    if late:
        original = veto._generation
        reads = 0

        def during_read(marker):
            nonlocal reads
            result = original(marker)
            reads += 1
            if reads == 2:
                artifact.write_bytes(b"{}")
            return result

        monkeypatch.setattr(veto, "_generation", during_read)
    else:
        artifact.write_bytes(b"{}")
    with pytest.raises(ValueError, match="unbound bridge chain"):
        veto._read_events(active)
    with pytest.raises(ValueError, match="unbound bridge chain"):
        approval._read_events(active)


def _sibling_history(tmp_path, monkeypatch, split, first, tail):
    monkeypatch.delenv(PIN, raising=False)
    if split:
        return setup_split(tmp_path, monkeypatch, first, tail)[1]
    path = tmp_path / "events.jsonl"
    path.write_bytes(first + tail)
    return path


@pytest.mark.parametrize("reader", SIBLINGS)
@pytest.mark.parametrize("separator", SEPARATORS)
@pytest.mark.parametrize("split", [False, True])
def test_sibling_reader_keeps_raw_separator_in_message(
        tmp_path, monkeypatch, reader, separator, split):
    """A raw separator inside a valid message is text, not a row boundary."""
    event = json.loads(row("changes_requested"))
    event["message"] = f"before{separator}after"
    first = json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\r\n"
    assert separator.encode("utf-8") in first
    tail = row("seen")
    path = _sibling_history(tmp_path, monkeypatch, split, first, tail)
    assert reader(path) == [event, json.loads(tail)]


@pytest.mark.parametrize("reader", SIBLINGS)
@pytest.mark.parametrize("separator", SEPARATORS)
@pytest.mark.parametrize("split", [False, True])
def test_sibling_reader_keeps_escaped_separator(
        tmp_path, monkeypatch, reader, separator, split):
    event = json.loads(row("changes_requested"))
    event["message"] = f"before{separator}after"
    first = json.dumps(event).encode("ascii") + b"\r\n"
    tail = row("seen")
    path = _sibling_history(tmp_path, monkeypatch, split, first, tail)
    assert reader(path) == [event, json.loads(tail)]


@pytest.mark.parametrize("reader", SIBLINGS)
@pytest.mark.parametrize("separator", SEPARATORS)
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("second", ["object", "broken", "blank"])
def test_sibling_reader_refuses_separator_between_values(
        tmp_path, monkeypatch, reader, separator, split, second):
    """Outside a string the separator is not JSON whitespace: no row survives."""
    veto_row = row("changes_requested").rstrip(b"\r\n")
    rest = {"object": row("seen").rstrip(b"\r\n"), "broken": b"{not-json", "blank": b""}[second]
    first = veto_row + separator.encode("utf-8") + rest + b"\r\n"
    path = _sibling_history(tmp_path, monkeypatch, split, first, row("seen"))
    with pytest.raises(ValueError):
        reader(path)


@pytest.mark.parametrize("reader", SIBLINGS)
@pytest.mark.parametrize("split", [False, True])
def test_sibling_reader_keeps_bare_cr_pair(tmp_path, monkeypatch, reader, split):
    """The historical bare CR pair stays two events in these readers too."""
    one, two = row("changes_requested").rstrip(b"\r\n"), row("seen").rstrip(b"\r\n")
    tail = row("rco_pass")
    path = _sibling_history(tmp_path, monkeypatch, split, one + b"\r" + two + b"\r\n", tail)
    assert reader(path) == [json.loads(one), json.loads(two), json.loads(tail)]

@pytest.mark.parametrize("line_breaks", ["\r\r\n", "\r\r", "\r\n\r\n", "\n\r\n"])
def test_idle_waiver_keeps_physical_line_numbers(tmp_path, monkeypatch, line_breaks):
    from tools import idle_check

    path = tmp_path / "synthetic"
    text = '{"ts_utc":"2026-01-01T00:00:00Z"}' + line_breaks + "{bad\n"
    monkeypatch.setattr(idle_check, "_history_text", lambda *args, **kwargs: text)
    digest = idle_check._line_sha256("{bad")
    for number, expected in ((2, 1), (3, 0)):
        rows, invalid = idle_check._read_events(path, waived_line_sha256={number: digest})
        assert invalid == expected
        assert [row["_line_no"] for row in rows] == [1]


@pytest.mark.parametrize("at,head,current,allowed", [
    ("2026-01-01T00:00:00.7604023Z", HEAD, HEAD, False),
    ("2026-01-01T00:00:02.7604023Z", "b" * 40, HEAD, False),
    ("2026-01-01T00:00:02.7604023Z", HEAD, HEAD, True),
    ("2026-01-01T00:00:02.7604023Z", "b" * 40, "b" * 40, True),
])
def test_split_prose_veto_survives_delayed_or_unrelated_pass(tmp_path, monkeypatch, at, head, current, allowed):
    block = dict(json.loads(row("changes_requested")), payload={}, message=f"veto at {HEAD}",
                 ts_utc="2026-01-01T00:00:01.7604023Z")
    positive = dict(json.loads(row("rco_pass")), payload={"exact_head": head}, ts_utc=at)
    _, active, _ = setup_split(tmp_path, monkeypatch, json.dumps(block).encode() + b"\n",
                                json.dumps(positive).encode() + b"\n")
    for reader in (veto._read_events, approval._read_events):
        events = reader(active)
        assert events == [block, positive]
        assert veto.check_bridge_clear_to_merge(
            events=events, task_id=TASK, merging_agent=AUTHOR, head=current,
        )["clear_to_merge"] is allowed
        assert approval.check_rco_pass_present(
            events=events, task_id=TASK, author_agent=AUTHOR, head=current,
        )["ok"] is allowed
