# SPDX-License-Identifier: BUSL-1.1
"""The public compact view refuses a tail that does not fit the byte cap."""
from __future__ import annotations

import json

import test_bridge_chain_source as m
from test_bridge_chain_views import PIN_VARIABLE, _bound_layout
# The launcher contract requires a Windows file ID even in a synthetic POSIX layout.
from test_bridge_chain_views import launcher_identity as launcher_identity
from tools import bridge_compact_view as view


def test_cli_one_shot_cap_refusal(tmp_path, monkeypatch, capsys):
    path, pin = _bound_layout(tmp_path, [m.SEG0], m.SEG1)
    monkeypatch.setenv(PIN_VARIABLE, pin)
    seen = []
    original = m.source.read_chain_window

    def counting(log, rows, cap, cursor=None):
        seen.append((rows, cap, cursor))
        return original(log, rows, cap, cursor)

    monkeypatch.setattr(m.source, "read_chain_window", counting)
    monkeypatch.setattr(m.bridge, "MAX_MAX_BYTES", 10)
    assert view.main(["--events", str(path), "--tail", "1"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    error = json.loads(output.err)
    assert error["ok"] is False
    assert error["error"] == "CompactViewError"
    assert error["reason"] == "chain_history_unavailable"
    assert "cursor" not in error
    assert seen == [(1, 10, None)]
