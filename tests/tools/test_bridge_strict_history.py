# SPDX-License-Identifier: BUSL-1.1
"""The three strict verdict consumers must retain their own JSON contracts."""
import hashlib
import json

import pytest

from tools import build_promotion_snapshot as snapshot
from tools import check_promotion_eligible as promotion
from tools import idle_consensus_auto_merge as merge


PIN = "WD_BRIDGE_EXPECTED_HISTORY"
VETO = b'{"type":"decision","status":"changes_requested"}\r\n'
PASS = b'{"type":"decision","status":"rco_pass"}\n'
READERS = [
    (merge._read_bridge_events, merge.AutoMergeGateError),
    (promotion._read_events_fail_closed, promotion.PromotionEligibilityError),
    (snapshot._read_events_fail_closed, snapshot.PromotionSnapshotError),
]


def split(root, monkeypatch, prefix=VETO, tail=PASS):
    digest = hashlib.sha256(prefix + tail).hexdigest()
    pin = f"wd-history-v1-{len(prefix)}-{len(prefix + tail)}-{digest}"
    monkeypatch.setenv(PIN, pin)
    marker = root / "events.generation.json"
    marker.write_text(json.dumps({"generation": pin}), encoding="utf-8")
    (root / "archive").mkdir()
    archive = root / "archive" / f"{digest}.jsonl"
    archive.write_bytes(prefix)
    active = root / "events.jsonl"
    active.write_bytes(tail)
    return archive, active


@pytest.mark.parametrize("reader,error", READERS)
def test_preserve_order_and_post_seal_veto(tmp_path, monkeypatch, reader, error):
    _, active = split(tmp_path, monkeypatch)
    with active.open("ab") as stream:
        stream.write(VETO)
    assert reader(active) == [json.loads(row) for row in (VETO, PASS, VETO)]


@pytest.mark.parametrize("reader,error", READERS)
@pytest.mark.parametrize("fault", ["archive", "tail", "pin", "rewrite", "partial"])
def test_split_failures_keep_cli_error_type(tmp_path, monkeypatch, reader, error, fault):
    archive, active = split(tmp_path, monkeypatch)
    if fault == "archive":
        archive.unlink()
    elif fault == "tail":
        active.unlink()
    elif fault == "pin":
        monkeypatch.delenv(PIN)
    elif fault == "rewrite":
        active.write_bytes(PASS.replace(b"pass", b"fail"))
    else:
        active.write_bytes(PASS + b"{")
    with pytest.raises(error):
        reader(active)


@pytest.mark.parametrize("reader,error", READERS)
@pytest.mark.parametrize("bad", [
    b'{"k":true,"k":false}', b'{"k":NaN}', b'{"k":1e999}',
    b"null", b"[]", b'{"k":"\xff"}',
])
def test_archive_uses_original_strict_parser(tmp_path, monkeypatch, reader, error, bad):
    _, active = split(tmp_path, monkeypatch, prefix=bad + b"\n")
    with pytest.raises(error):
        reader(active)


@pytest.mark.parametrize("rotated", [False, True])
def test_preserve_bom_policy(tmp_path, monkeypatch, rotated):
    prefix = b"\xef\xbb\xbf" + VETO
    if rotated:
        _, active = split(tmp_path, monkeypatch, prefix=prefix)
    else:
        monkeypatch.delenv(PIN, raising=False)
        active = tmp_path / "events.jsonl"
        active.write_bytes(prefix + PASS)
    assert merge._read_bridge_events(active) == [json.loads(VETO), json.loads(PASS)]
    for reader, error in READERS[1:]:
        with pytest.raises(error):
            reader(active)


def test_missing_single_file_preserves_promotion_default(tmp_path, monkeypatch):
    monkeypatch.delenv(PIN, raising=False)
    assert promotion._read_events_fail_closed(tmp_path / "events.jsonl") == []


@pytest.mark.parametrize("reader,error", READERS)
def test_overflow_is_also_rejected_in_original_file(tmp_path, monkeypatch, reader, error):
    monkeypatch.delenv(PIN, raising=False)
    active = tmp_path / "events.jsonl"
    active.write_bytes(b'{"nested":[-1e999]}\n')
    with pytest.raises(error):
        reader(active)
    active.write_bytes(b'{"nested":[-1e30]}\n')
    assert reader(active) == [{"nested": [-1e30]}]
