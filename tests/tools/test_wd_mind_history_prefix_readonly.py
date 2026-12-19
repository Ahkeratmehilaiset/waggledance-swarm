"""Synthetic files only. Nothing here opens the configured Bridge."""
from dataclasses import replace
import hashlib
import json

import pytest

from tools import wd_mind_absent_generation_prefix_readonly as prefix
from tools.wd_mind_history_prefix_readonly import open_history
from waggledance.core import bridge_log_reader as bridge

FIRST = b'{"task_id":"one","message":"\xc3\xa4"}\r\n'
SECOND = b'{"task_id":"two"}\n'
THIRD = b'{"task_id":"three"}\n'
WHOLE = FIRST + SECOND + THIRD


def sha(data):
    return hashlib.sha256(data).hexdigest()


def split(root, cut=len(FIRST), size=len(FIRST + SECOND), data=WHOLE):
    digest = sha(data[:size])
    token = f"wd-history-v1-{cut}-{size}-{digest}"
    archive = root / "archive" / f"{digest}.jsonl"
    archive.parent.mkdir()
    archive.write_bytes(data[:cut])
    active = root / "events.jsonl"
    active.write_bytes(data[cut:] + b'{"uncommitted":')
    marker = root / "events.generation.json"
    marker.write_text(json.dumps({"generation": token}), encoding="utf-8")
    with bridge._open_log(active) as stream:
        cursor = bridge.BridgeCursor(len(data), bridge._file_identity(stream), token)
    return (active, marker, cursor, sha(data)), archive


def test_scan_and_selected_reads_share_global_offsets(tmp_path, monkeypatch):
    args, _ = split(tmp_path)
    monkeypatch.setattr(prefix, "CHUNK_BYTES", 7)
    with open_history(*args) as stream:
        assert stream.tell() == 0
        assert stream.read(len(WHOLE) + 99) == WHOLE
        assert stream.read(1) == b""
        assert stream.tell() == len(WHOLE)
        digest, events = prefix._scan(stream, len(WHOLE), None)
        assert digest == sha(WHOLE)
        assert [x["task_id"] for x in events.values()] == ["one", "two", "three"]
        assert stream.seek(len(FIRST) - 1) == len(FIRST) - 1
        assert stream.read(3) == b'\n{"'
        stream.seek(0)
        assert stream.readline(4096) == FIRST
        assert stream.readline(4096) == SECOND
        assert stream.readline(4096) == THIRD
        assert stream.readline(4096) == b""
        for bad in (True, -1, len(WHOLE) + 1):
            with pytest.raises(ValueError):
                stream.seek(bad)
        with args[0].open("ab") as active:
            active.write(b'true}\n')
        assert stream.read(1) == b""


def test_exact_budget_charged_for_both_checks_and_both_parts(tmp_path):
    args, _ = split(tmp_path)
    n = 2 * len(WHOLE) + 2
    for limit in (n - 1, n):
        def read():
            with open_history(*args, source_budget=prefix._SourceReadBudget(limit)) as stream:
                stream.seek(len(FIRST) - 1)
                assert stream.read(2) == b"\n{"
        if limit < n:
            with pytest.raises(ValueError, match="source_budget"):
                read()
        else:
            read()


@pytest.mark.parametrize("cut,size,data", [
    (len(FIRST) - 1, len(FIRST + SECOND), WHOLE),
    (len(FIRST), len(FIRST) + 1, WHOLE),
    (len(FIRST), len(FIRST), WHOLE),
    (len(FIRST), len(FIRST + SECOND), WHOLE[:-1]),
])
def test_reject_partial_rows_even_with_matching_hash(tmp_path, cut, size, data):
    args, _ = split(tmp_path, cut, size, data)
    with pytest.raises(ValueError):
        with open_history(*args):
            pytest.fail("partial boundary accepted")


@pytest.mark.parametrize("fault", ["marker", "cursor", "generation", "source", "archive",
                                   "retained", "extended", "short", "wrong_hash", "oversize"])
def test_reject_bad_inputs_before_read(tmp_path, fault):
    (source, marker, cursor, digest), archive = split(tmp_path)
    if fault == "marker":
        marker.write_bytes(b"{}")
    elif fault == "cursor":
        cursor = replace(cursor, file_identity="other")
    elif fault == "generation":
        cursor = replace(cursor, generation=None)
    elif fault == "source":
        source = source.with_name("other.jsonl")
    elif fault == "archive":
        archive.write_bytes(b"X" + FIRST[1:])
    elif fault == "retained":
        source.write_bytes(b"X" + SECOND[1:] + THIRD)
        digest = sha(FIRST + source.read_bytes())
    elif fault == "extended":
        source.write_bytes(SECOND + b"X" + THIRD[1:])
    elif fault == "short":
        source.write_bytes(SECOND)
    elif fault == "wrong_hash":
        digest = "0" * 64
    elif fault == "oversize":
        archive.write_bytes(FIRST + SECOND)
    with pytest.raises(ValueError):
        with open_history(source, marker, cursor, digest):
            pytest.fail("bad binding accepted")


@pytest.mark.parametrize("fault", ["replace", "archive", "marker", "same_size"])
def test_change_before_exit_refuses_result(tmp_path, fault):
    args, archive = split(tmp_path)
    source, marker = args[:2]
    with pytest.raises(ValueError):
        with open_history(*args) as stream:
            assert stream.read(3) == FIRST[:3]
            if fault == "same_size":
                source.write_bytes(source.read_bytes().replace(b"three", b"OTHER"))
            elif fault == "marker":
                marker.write_bytes(b'{"generation":"changed"}')
            else:
                leaf = archive if fault == "archive" else source
                saved = leaf.rename(tmp_path / "saved")
                leaf.write_bytes(saved.read_bytes())


def test_scanner_keeps_existing_bom_refusal(tmp_path):
    bom = b"\xef\xbb\xbf"
    args, _ = split(tmp_path, len(bom + FIRST), len(bom + FIRST + SECOND), bom + WHOLE)
    with open_history(*args) as stream:
        assert stream.read(len(bom)) == bom
        with pytest.raises(ValueError, match="log_bom"):
            prefix._scan(stream, len(bom + WHOLE), None)


@pytest.mark.parametrize("end", [len(FIRST), len(FIRST + SECOND)])
def test_prior_boundary_checks_entire_seal_without_exposing_later_rows(tmp_path, end):
    original = FIRST + SECOND + THIRD
    args, _ = split(tmp_path, cut=len(FIRST + SECOND), size=len(original))
    active, marker, cursor, _ = args
    binding = active, marker, replace(cursor, offset=end), sha(original[:end])
    with open_history(*binding) as stream:
        assert stream.read(len(original)) == original[:end]
        assert stream.read(1) == b""
    active.write_bytes(THIRD.replace(b"three", b"OTHER"))
    with pytest.raises(ValueError, match="history_original"):
        with open_history(*binding):
            pytest.fail("unverified retained data")
