# SPDX-License-Identifier: BUSL-1.1
"""The direct Mind session refuses one compact tail that does not fit."""
from __future__ import annotations

import json
from pathlib import Path

from tools import bridge_compact_view
from tools import wd_bridge_mind_session as session
from test_wd_bridge_mind_direct_baseline import UUIDS, publication


def _refuse(monkeypatch):
    seen = []

    def fake(path, tail, after):
        seen.append((path.name, tail, after))
        raise bridge_compact_view.CompactViewError("chain_history_unavailable")

    monkeypatch.setattr(session.bridge_compact_view, "_read_view_rows", fake)
    return seen


def _assert_refused(capsys, seen):
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == {
        "error": "mind_session_read_refused",
        "authority": "none",
    }
    assert seen == [("events.jsonl", session._DIRECT_TAIL_ROWS, "")]
    assert session._DIRECT_TAIL_ROWS == 5000


def test_published_lane_cap_refusal_is_one_shot(publication, monkeypatch, capsys):
    args, _, _ = publication
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", "codex-lead-1")
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", UUIDS["codex-lead-1"])
    seen = _refuse(monkeypatch)
    assert session.main(args) == 2
    _assert_refused(capsys, seen)


def test_missing_latest_cap_refusal_is_one_shot(publication, monkeypatch, capsys):
    args, _, _ = publication
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", "codex-lead-1")
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", UUIDS["codex-lead-1"])
    Path(args[1]).unlink()
    seen = _refuse(monkeypatch)
    assert session.main(args) == 2
    _assert_refused(capsys, seen)
