# SPDX-License-Identifier: BUSL-1.1
"""Synthetic verification tests for tools/bridge_chain_source.py."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools import bridge_chain_source as source  # noqa: E402
from tools import bridge_segment_chain as chain  # noqa: E402
from tools import wd_mind_absent_generation_prefix_readonly as prefix  # noqa: E402
from tools import wd_mind_content_query_readonly as reader  # noqa: E402
from tools.bridge_chain_source import ChainSourceError  # noqa: E402
from waggledance.core import bridge_log_reader as bridge  # noqa: E402


def _event_row(seq: int, *, ts_utc: str | None = None, task_id: str = "task-1") -> bytes:
    stamp = ts_utc if ts_utc is not None else f"2026-12-20T12:00:{seq:02d}Z"
    doc = {
        "ts_utc": stamp,
        "agent": "codex-lead-1",
        "type": "message",
        "task_id": task_id,
        "status": "open",
        "message": f"event-{seq}-" + ("x" * (seq % 11)),
        "seq": seq,
    }
    return json.dumps(doc, separators=(",", ":")).encode("utf-8") + b"\n"


def _rows(first: int, last: int) -> bytes:
    return b"".join(_event_row(i) for i in range(first, last + 1))


SEG0 = _rows(1, 3)
SEG1 = _rows(4, 6)
SEG2 = _rows(7, 9)
ACTIVE_TAIL = _rows(10, 12)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_id(path: Path) -> str:
    with bridge._open_log(path) as stream:
        return bridge._file_identity(stream)


def _write_rolling_layout(
    root: Path,
    segments: list[bytes],
    active_bytes: bytes,
) -> tuple[Path, dict, str, str]:
    """Create shared/{archive, events.chain.json, events.jsonl} and return metadata."""
    shared = root / "shared"
    archive = shared / "archive"
    archive.mkdir(parents=True)
    manifest = chain.build_manifest(segments)
    manifest_raw = chain.dump_manifest(manifest)
    (shared / "events.chain.json").write_bytes(manifest_raw)
    for seg in segments:
        (archive / f"{_sha(seg)}.jsonl").write_bytes(seg)
    active_path = shared / "events.jsonl"
    active_path.write_bytes(active_bytes)
    return active_path, manifest, _sha(manifest_raw), _file_id(active_path)


def _write_legacy_migration_layout(
    root: Path,
    prefix_seg: bytes,
    retained_suffix: bytes,
    post_cut_append: bytes = b"",
) -> tuple[Path, dict, str, str, str, str]:
    """Create Section-7 length-one migration layout from single cut wd-history-v1-<cut>-<size>-<D>."""
    shared = root / "shared"
    archive = shared / "archive"
    archive.mkdir(parents=True)

    cut = len(prefix_seg)
    size = cut + len(retained_suffix)
    whole_cut_digest = _sha(prefix_seg + retained_suffix)
    seg_digest = _sha(prefix_seg)
    assert seg_digest != whole_cut_digest

    legacy_token = f"wd-history-v1-{cut}-{size}-{whole_cut_digest}"
    (shared / "events.generation.json").write_bytes(
        json.dumps({"generation": legacy_token}, separators=(",", ":")).encode("utf-8")
    )
    (archive / f"{whole_cut_digest}.jsonl").write_bytes(prefix_seg)
    (archive / f"{seg_digest}.jsonl").write_bytes(prefix_seg)

    manifest = chain.build_manifest([prefix_seg])
    manifest_raw = chain.dump_manifest(manifest)
    (shared / "events.chain.json").write_bytes(manifest_raw)

    active_path = shared / "events.jsonl"
    active_path.write_bytes(retained_suffix + post_cut_append)
    return (
        active_path,
        manifest,
        _sha(manifest_raw),
        _file_id(active_path),
        legacy_token,
        whole_cut_digest,
    )


# --- 1. Legacy length-one migration (retained prefix + append + refusals) ----


@pytest.mark.parametrize("append", [b"", _rows(7, 8)])
def test_legacy_length_one_migration_verifies_retained_prefix_and_append(
    tmp_path: Path, append: bytes
) -> None:
    active_path, manifest, manifest_sha, active_id, legacy_token, _ = (
        _write_legacy_migration_layout(tmp_path, SEG0, SEG1, post_cut_append=append)
    )
    expected_bytes = SEG0 + SEG1 + append
    info = source.check_chain_source(
        active_path,
        pinned_chain_digest=manifest["head"],
        expected_active_file_identity=active_id,
        expected_manifest_sha256=manifest_sha,
        legacy_generation_token=legacy_token,
    )
    assert info["pin_index"] == 0
    assert info["sealed_bytes"] == len(SEG0)

    snap = source.scan_chain_source(
        active_path,
        pinned_chain_digest=manifest["head"],
        expected_active_file_identity=active_id,
        expected_manifest_sha256=manifest_sha,
        legacy_generation_token=legacy_token,
    )
    assert snap.to_bytes() == expected_bytes
    assert snap.prefix_sha256 == _sha(expected_bytes)
    assert snap.end_offset == len(expected_bytes)
    assert snap.legacy_generation_token == legacy_token
    assert b"".join(snap.iter_raw_lines()) == expected_bytes

    # Historical cursor before the original cut end still verifies the full cut D.
    first_row_end = SEG0.index(b"\n") + 1
    sub = source.scan_chain_source(
        active_path,
        pinned_chain_digest=manifest["head"],
        expected_active_file_identity=active_id,
        expected_manifest_sha256=manifest_sha,
        legacy_generation_token=legacy_token,
        end_offset=first_row_end,
        expected_prefix_sha256=_sha(SEG0[:first_row_end]),
    )
    assert sub.to_bytes() == SEG0[:first_row_end]


@pytest.mark.parametrize(
    "case",
    [
        "generation_present_without_legacy_token",
        "generation_missing_with_legacy_token",
        "generation_token_mismatch",
        "multiple_segments_during_legacy_migration",
        "legacy_cut_length_mismatch",
        "legacy_archive_copy_missing",
        "legacy_archive_copy_corrupted",
        "extra_unlisted_segment_in_legacy_archive",
        "retained_prefix_truncated",
        "retained_prefix_tampered",
        "post_cut_append_incomplete_row",
    ],
)
def test_legacy_migration_refuses_every_ambiguous_or_corrupted_state(
    tmp_path: Path, case: str
) -> None:
    active_path, manifest, manifest_sha, active_id, legacy_token, whole_cut_digest = (
        _write_legacy_migration_layout(
            tmp_path, SEG0, SEG1, post_cut_append=_rows(7, 7)
        )
    )
    shared = active_path.parent
    archive = shared / "archive"
    passed_legacy: str | None = legacy_token
    passed_manifest_sha: str | None = manifest_sha
    pinned = manifest["head"]

    if case == "generation_present_without_legacy_token":
        passed_legacy = None
    elif case == "generation_missing_with_legacy_token":
        (shared / "events.generation.json").unlink()
    elif case == "generation_token_mismatch":
        other = f"wd-history-v1-{len(SEG0)}-{len(SEG0) + len(SEG1)}-{'0' * 64}"
        (shared / "events.generation.json").write_bytes(
            json.dumps({"generation": other}).encode("utf-8")
        )
    elif case == "multiple_segments_during_legacy_migration":
        m2 = chain.build_manifest([SEG0, SEG2])
        raw2 = chain.dump_manifest(m2)
        (shared / "events.chain.json").write_bytes(raw2)
        (archive / f"{_sha(SEG2)}.jsonl").write_bytes(SEG2)
        passed_manifest_sha = _sha(raw2)
        pinned = m2["head"]
    elif case == "legacy_cut_length_mismatch":
        bad_tok = f"wd-history-v1-{len(SEG0) - 1}-{len(SEG0) + len(SEG1)}-{whole_cut_digest}"
        (shared / "events.generation.json").write_bytes(
            json.dumps({"generation": bad_tok}).encode("utf-8")
        )
        passed_legacy = bad_tok
    elif case == "legacy_archive_copy_missing":
        (archive / f"{whole_cut_digest}.jsonl").unlink()
    elif case == "legacy_archive_copy_corrupted":
        leg_file = archive / f"{whole_cut_digest}.jsonl"
        mutated = bytearray(leg_file.read_bytes())
        mutated[5] ^= 0x01
        leg_file.write_bytes(bytes(mutated))
    elif case == "extra_unlisted_segment_in_legacy_archive":
        (archive / f"{_sha(SEG2)}.jsonl").write_bytes(SEG2)
    elif case == "retained_prefix_truncated":
        active_path.write_bytes(SEG1[:-2])
        active_id = _file_id(active_path)
    elif case == "retained_prefix_tampered":
        bad_ret = bytearray(SEG1)
        bad_ret[4] ^= 0x01
        active_path.write_bytes(bytes(bad_ret) + _rows(7, 7))
        active_id = _file_id(active_path)
    elif case == "post_cut_append_incomplete_row":
        active_path.write_bytes(SEG1 + b'{"incomplete":1')
        active_id = _file_id(active_path)

    with pytest.raises(ChainSourceError):
        source.scan_chain_source(
            active_path,
            pinned_chain_digest=pinned,
            expected_active_file_identity=active_id,
            expected_manifest_sha256=passed_manifest_sha,
            legacy_generation_token=passed_legacy,
        )


# --- 2. Multi-segment full scans, out-of-order replay, decoy index -----------


def test_multi_segment_full_scan_accepts_extended_pin_and_empty_or_nonempty_active(
    tmp_path: Path,
) -> None:
    active_path, manifest, manifest_sha, active_id = _write_rolling_layout(
        tmp_path, [SEG0, SEG1, SEG2], ACTIVE_TAIL
    )
    all_bytes = SEG0 + SEG1 + SEG2 + ACTIVE_TAIL
    # Pin taken at launch on entry 0 accepts a manifest extended through entry 2.
    snap = source.scan_chain_source(
        active_path,
        pinned_chain_digest=manifest["entries"][0]["chain"],
        expected_active_file_identity=active_id,
        expected_manifest_sha256=manifest_sha,
    )
    assert snap.pin_index == 0
    assert snap.head_chain_digest == manifest["head"]
    assert snap.sealed_bytes == len(SEG0) + len(SEG1) + len(SEG2)
    assert snap.active_bytes_length == len(ACTIVE_TAIL)
    assert snap.to_bytes() == all_bytes
    assert snap.prefix_sha256 == _sha(all_bytes)
    assert len(list(snap.iter_raw_lines())) == 12

    # Clean post-rotation state with 0-byte active events.jsonl is also valid.
    empty_root = tmp_path / "post_rotation"
    act_empty, m_empty, m_empty_sha, act_empty_id = _write_rolling_layout(
        empty_root, [SEG0, SEG1], b""
    )
    snap_empty = source.scan_chain_source(
        act_empty,
        pinned_chain_digest=m_empty["head"],
        expected_active_file_identity=act_empty_id,
        expected_manifest_sha256=m_empty_sha,
    )
    assert snap_empty.to_bytes() == SEG0 + SEG1
    assert snap_empty.active_bytes == b""


def test_out_of_time_order_replayed_veto_and_decoy_index_never_hide_rows(
    tmp_path: Path,
) -> None:
    """Restore-BridgeSpool replays old timestamps at the tail; V1 ignores decoy indexes."""
    seg_a = _event_row(1, ts_utc="2026-12-20T10:00:00Z", task_id="pr-99")
    seg_b = _event_row(2, ts_utc="2026-12-20T11:00:00Z", task_id="other")
    # Replayed veto has a 2025 timestamp older than every row in seg_a, sealed in seg_c!
    replayed_veto = _event_row(
        3, ts_utc="2025-01-01T00:00:01Z", task_id="pr-99"
    )
    active = _event_row(4, ts_utc="2026-12-20T12:00:00Z", task_id="other")
    active_path, manifest, manifest_sha, active_id = _write_rolling_layout(
        tmp_path, [seg_a, seg_b, replayed_veto], active
    )
    # Place a decoy index beside seg_c that omits pr-99 and contains poison bytes.
    archive = active_path.parent / "archive"
    seg_c_sha = manifest["entries"][2]["sha256"]
    (archive / f"{seg_c_sha}.index.json").write_bytes(b'{"tasks":["other"]}\n')
    (archive / f"{seg_c_sha}.idx").write_bytes(b"corrupt-untrusted-index")

    snap = source.scan_chain_source(
        active_path,
        pinned_chain_digest=manifest["entries"][0]["chain"],
        expected_active_file_identity=active_id,
        expected_manifest_sha256=manifest_sha,
    )
    parsed_rows = [json.loads(line.decode("utf-8")) for line in snap.iter_raw_lines()]
    pr99_seqs = [row["seq"] for row in parsed_rows if row["task_id"] == "pr-99"]
    assert pr99_seqs == [1, 3]

    # An actual index key added inside events.chain.json must be refused.
    tampered = json.loads((active_path.parent / "events.chain.json").read_text("ascii"))
    tampered["entries"][2]["index_sha256"] = "0" * 64
    bad_raw = (
        json.dumps(tampered, sort_keys=True, separators=(",", ":")).encode("ascii")
        + b"\n"
    )
    (active_path.parent / "events.chain.json").write_bytes(bad_raw)
    with pytest.raises(ChainSourceError):
        source.scan_chain_source(
            active_path,
            pinned_chain_digest=manifest["entries"][0]["chain"],
            expected_active_file_identity=active_id,
            expected_manifest_sha256=_sha(bad_raw),
        )


# --- 3. Gaps, seal intent, crash states, swaps, hardlinks, junctions ---------


@pytest.mark.parametrize(
    "fault",
    [
        "missing_oldest_segment",
        "missing_middle_segment",
        "missing_newest_segment",
        "missing_archive_dir",
        "missing_manifest",
        "missing_active",
        "wrong_manifest_sha256",
        "foreign_chain_pin",
        "shortened_below_pin",
        "seal_intent_file",
        "seal_intent_empty",
        "seal_intent_directory",
        "unfinished_part_file",
        "unlisted_segment_copy_of_active",
        "unlisted_foreign_digest_segment",
        "step4_unreset_active_duplicates_newest_segment",
        "swapped_active_file_identity",
        "swapped_two_segments",
        "equal_length_segment_byte_flip",
        "incomplete_active_trailing_row",
        "wrong_active_filename",
    ],
)
def test_refuses_every_gap_seal_intent_crash_or_swap_state(
    tmp_path: Path, fault: str
) -> None:
    active_path, manifest, manifest_sha, active_id = _write_rolling_layout(
        tmp_path, [SEG0, SEG1, SEG2], ACTIVE_TAIL
    )
    shared = active_path.parent
    archive = shared / "archive"
    pinned = manifest["entries"][1]["chain"]
    expected_m_sha: str | None = manifest_sha

    if fault == "missing_oldest_segment":
        (archive / f"{_sha(SEG0)}.jsonl").unlink()
    elif fault == "missing_middle_segment":
        (archive / f"{_sha(SEG1)}.jsonl").unlink()
    elif fault == "missing_newest_segment":
        (archive / f"{_sha(SEG2)}.jsonl").unlink()
    elif fault == "missing_archive_dir":
        for item in archive.iterdir():
            item.unlink()
        archive.rmdir()
    elif fault == "missing_manifest":
        (shared / "events.chain.json").unlink()
    elif fault == "missing_active":
        active_path.unlink()
    elif fault == "wrong_manifest_sha256":
        expected_m_sha = "f" * 64
    elif fault == "foreign_chain_pin":
        pinned = "a" * 64
    elif fault == "shortened_below_pin":
        pinned = manifest["entries"][2]["chain"]
        short_m = chain.build_manifest([SEG0, SEG1])
        short_raw = chain.dump_manifest(short_m)
        (shared / "events.chain.json").write_bytes(short_raw)
        (archive / f"{_sha(SEG2)}.jsonl").unlink()
        expected_m_sha = _sha(short_raw)
    elif fault == "seal_intent_file":
        (shared / "events.seal-intent.json").write_bytes(b'{"head":"x"}\n')
    elif fault == "seal_intent_empty":
        (shared / "events.seal-intent.json").write_bytes(b"")
    elif fault == "seal_intent_directory":
        (shared / "events.seal-intent.json").mkdir()
    elif fault == "unfinished_part_file":
        (archive / f"{_sha(ACTIVE_TAIL)}.jsonl.part").write_bytes(ACTIVE_TAIL[:10])
    elif fault == "unlisted_segment_copy_of_active":
        (archive / f"{_sha(ACTIVE_TAIL)}.jsonl").write_bytes(ACTIVE_TAIL)
    elif fault == "unlisted_foreign_digest_segment":
        extra = _rows(90, 91)
        (archive / f"{_sha(extra)}.jsonl").write_bytes(extra)
    elif fault == "step4_unreset_active_duplicates_newest_segment":
        # Seal intent removed by hand, active file still starts with SEG2!
        active_path.write_bytes(SEG2 + ACTIVE_TAIL)
        active_id = _file_id(active_path)
    elif fault == "swapped_active_file_identity":
        replacement = shared / "events.jsonl.new"
        replacement.write_bytes(ACTIVE_TAIL)
        os.replace(replacement, active_path)
        assert _file_id(active_path) != active_id
    elif fault == "swapped_two_segments":
        p0 = archive / f"{_sha(SEG0)}.jsonl"
        p1 = archive / f"{_sha(SEG1)}.jsonl"
        b0, b1 = p0.read_bytes(), p1.read_bytes()
        p0.write_bytes(b1)
        p1.write_bytes(b0)
    elif fault == "equal_length_segment_byte_flip":
        p1 = archive / f"{_sha(SEG1)}.jsonl"
        mut = bytearray(p1.read_bytes())
        mut[3] ^= 0x01
        p1.write_bytes(bytes(mut))
    elif fault == "incomplete_active_trailing_row":
        active_path.write_bytes(ACTIVE_TAIL + b'{"partial":true')
        active_id = _file_id(active_path)
    elif fault == "wrong_active_filename":
        other_name = shared / "other.jsonl"
        other_name.write_bytes(ACTIVE_TAIL)
        active_path = other_name

    with pytest.raises(ChainSourceError):
        source.scan_chain_source(
            active_path,
            pinned_chain_digest=pinned,
            expected_active_file_identity=active_id,
            expected_manifest_sha256=expected_m_sha,
        )


@pytest.mark.parametrize("target_kind", ["segment", "manifest", "active"])
def test_refuses_hard_linked_files(tmp_path: Path, target_kind: str) -> None:
    active_path, manifest, manifest_sha, active_id = _write_rolling_layout(
        tmp_path, [SEG0, SEG1], ACTIVE_TAIL
    )
    shared = active_path.parent
    target = {
        "segment": shared / "archive" / f"{_sha(SEG0)}.jsonl",
        "manifest": shared / "events.chain.json",
        "active": active_path,
    }[target_kind]
    try:
        os.link(target, tmp_path / "hardlink.copy")
    except OSError:
        pytest.skip("hard links unavailable on this filesystem")
    with pytest.raises(ChainSourceError):
        source.check_chain_source(
            active_path,
            pinned_chain_digest=manifest["head"],
            expected_active_file_identity=active_id,
            expected_manifest_sha256=manifest_sha,
        )
    with pytest.raises(ChainSourceError):
        source.scan_chain_source(
            active_path,
            pinned_chain_digest=manifest["head"],
            expected_active_file_identity=active_id,
            expected_manifest_sha256=manifest_sha,
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS junction test")
def test_refuses_ntfs_junction_on_archive_directory(tmp_path: Path) -> None:
    active_path, manifest, manifest_sha, active_id = _write_rolling_layout(
        tmp_path, [SEG0], ACTIVE_TAIL
    )
    shared = active_path.parent
    real_archive = tmp_path / "real_archive"
    (shared / "archive").rename(real_archive)
    junction = shared / "archive"
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(real_archive)],
        capture_output=True,
        text=True,
    )
    if made.returncode != 0:
        pytest.skip("mklink /J unavailable")
    try:
        with pytest.raises(ChainSourceError):
            source.scan_chain_source(
                active_path,
                pinned_chain_digest=manifest["head"],
                expected_active_file_identity=active_id,
                expected_manifest_sha256=manifest_sha,
            )
    finally:
        junction.rmdir()


# --- 4. Mind cursor path, streaming reads, budget parity, drift & rotation ---


class _CountingSource(io.BytesIO):
    transferred = 0

    def read(self, size=-1):
        data = super().read(size)
        self.transferred += len(data)
        return data

    def readline(self, size=-1):
        data = super().readline(size)
        self.transferred += len(data)
        return data


def test_short_lines_charge_each_source_byte_once():
    rows = b"{}\n" * 2000
    raw = _CountingSource(rows)
    budget = prefix._SourceReadBudget(len(rows))
    view = source.ChainByteStream((raw,), (len(rows),), len(rows), budget)
    for i in range(2000):
        view.seek(3 * i)
        assert view.readline() == b"{}\n"
    assert raw.transferred == len(rows)
    assert budget._remaining == 0
    view.seek(0)
    with pytest.raises(ChainSourceError, match="budget"):
        view.readline(1)


def test_mixed_reads_charge_prefetch_and_never_serve_after_random_seek():
    first, last = _CountingSource(b"a\nbcd\n"), _CountingSource(b"xy\nmore\n")
    budget = prefix._SourceReadBudget(9)
    view = source.ChainByteStream((first, last), (6, 8), 9, budget)
    assert view.readline() == b"a\n"
    assert budget._remaining == 9 - first.transferred
    assert view.readline(1) == b"b"
    assert view.read(5) == b"cd\nxy"
    assert view.readline() == b"\n"
    assert view.readline() == b""
    assert first.transferred + last.transferred == 9

    view = source.ChainByteStream((first, last), (6, 8), 9, None)
    assert view.readline() == b"a\n"
    view.seek(6)
    assert view.readline() == b"xy\n"
    view.seek(2)
    assert view.readline() == b"bcd\n"


@pytest.mark.parametrize("method", ["read", "readline"])
def test_partial_io_does_not_refund_received_bytes(method):
    raw = _CountingSource(b"ab")
    budget = prefix._SourceReadBudget(4)
    view = source.ChainByteStream((raw,), (4,), 4, budget)
    with pytest.raises(ChainSourceError, match="short"):
        getattr(view, method)()
    assert view.tell() == 0
    assert budget._remaining == 4 - raw.transferred


def test_mind_cursor_stream_integrates_with_reader_and_exact_2x_budget(
    tmp_path: Path,
) -> None:
    active_path, manifest, manifest_sha, active_id = _write_rolling_layout(
        tmp_path, [SEG0, SEG1, SEG2], ACTIVE_TAIL
    )
    snap = source.scan_chain_source(
        active_path,
        pinned_chain_digest=manifest["entries"][0]["chain"],
        expected_active_file_identity=active_id,
        expected_manifest_sha256=manifest_sha,
    )
    cursor = snap.bridge_cursor
    assert bridge._validate_cursor(cursor) is None
    assert len(cursor.generation or "") <= 128
    assert reader._is_history(cursor) is True

    # Appending new events beyond cursor.offset on the same active file is allowed!
    with active_path.open("ab") as writer:
        writer.write(_rows(13, 15))

    # Exact 2 * extent budget when opening and closing without inner reads
    # (matches tools/wd_mind_startup_content.py:119).
    tight_ok = prefix._SourceReadBudget(2 * cursor.offset)
    with source.open_chain_source(
        active_path,
        end_cursor=cursor,
        expected_prefix_sha256=snap.prefix_sha256,
        expected_manifest_sha256=manifest_sha,
        source_budget=tight_ok,
    ):
        pass

    tight_short = prefix._SourceReadBudget(2 * cursor.offset - 1)
    with pytest.raises(ChainSourceError, match="budget"):
        with source.open_chain_source(
            active_path,
            end_cursor=cursor,
            expected_prefix_sha256=snap.prefix_sha256,
            expected_manifest_sha256=manifest_sha,
            source_budget=tight_short,
        ):
            pass

    # Exercise small cross-boundary reads (1x), readline (1x), and absent._scan (1x),
    # plus the 2 verification passes (before and after yield) = 5 * cursor.offset exact bytes!
    scan_budget = prefix._SourceReadBudget(5 * cursor.offset)
    with source.open_chain_source(
        active_path,
        end_cursor=cursor,
        expected_prefix_sha256=snap.prefix_sha256,
        expected_manifest_sha256=manifest_sha,
        source_budget=scan_budget,
    ) as stream:
        # 7-byte prime steps force reads across every segment boundary.
        pieced = bytearray()
        while True:
            part = stream.read(7)
            if not part:
                break
            pieced.extend(part)
        assert bytes(pieced) == snap.to_bytes()
        assert stream.tell() == cursor.offset

        stream.seek(0)
        lines = []
        while True:
            line = stream.readline()
            if not line:
                break
            lines.append(line)
        assert len(lines) == 12
        assert b"".join(lines) == snap.to_bytes()

        digest, scanned_rows = prefix._scan(stream, cursor.offset, None)
        assert digest == snap.prefix_sha256
        assert len(scanned_rows) == 12


@pytest.mark.parametrize(
    "drift",
    [
        "mutate_active_prefix_in_place",
        "truncate_active_file",
        "replace_active_file",
        "seal_intent_appears_mid_read",
        "touch_manifest_mid_read",
    ],
)
def test_open_chain_source_refuses_mid_read_drift_on_context_exit(
    tmp_path: Path, drift: str
) -> None:
    active_path, manifest, manifest_sha, active_id = _write_rolling_layout(
        tmp_path, [SEG0, SEG1], ACTIVE_TAIL
    )
    snap = source.scan_chain_source(
        active_path,
        pinned_chain_digest=manifest["head"],
        expected_active_file_identity=active_id,
        expected_manifest_sha256=manifest_sha,
    )
    shared = active_path.parent

    with pytest.raises(ChainSourceError):
        with source.open_chain_source(
            active_path,
            end_cursor=snap.bridge_cursor,
            expected_prefix_sha256=snap.prefix_sha256,
            expected_manifest_sha256=manifest_sha,
        ) as stream:
            assert stream.read(16) == SEG0[:16]
            if drift == "mutate_active_prefix_in_place":
                with active_path.open("r+b") as handle:
                    handle.seek(2)
                    b0 = handle.read(1)
                    handle.seek(2)
                    handle.write(bytes([b0[0] ^ 0x01]))
            elif drift == "truncate_active_file":
                with active_path.open("r+b") as handle:
                    handle.truncate(len(ACTIVE_TAIL) - 5)
            elif drift == "replace_active_file":
                # On Windows, MoveFileExW(MOVEFILE_REPLACE_EXISTING) fails with WinError 5
                # over an open FILE_SHARE_DELETE handle, whereas renaming the open file
                # aside first and moving the replacement into place succeeds and exercises
                # our reopened file_identity fence!
                repl = shared / "events.jsonl.swap"
                repl.write_bytes(ACTIVE_TAIL)
                os.rename(active_path, shared / "events.jsonl.retired")
                os.rename(repl, active_path)
            elif drift == "seal_intent_appears_mid_read":
                (shared / "events.seal-intent.json").write_bytes(b"{}\n")
            elif drift == "touch_manifest_mid_read":
                m_path = shared / "events.chain.json"
                st = m_path.stat()
                os.utime(m_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


def test_mind_cursor_post_launch_rotation_survival_and_chain_cursor_resolution(
    tmp_path: Path,
) -> None:
    """A frozen Mind prefix cursor survives rotation only when allow_rotation_extension=True."""
    active_path, m_before, _, id_before = _write_rolling_layout(
        tmp_path, [SEG0], SEG1
    )
    snap_before = source.scan_chain_source(
        active_path,
        pinned_chain_digest=m_before["head"],
        expected_active_file_identity=id_before,
    )
    # Bind a cursor partway into active SEG1 (after row 4) and another inside sealed SEG0.
    row4_end = len(SEG0) + SEG1.index(b"\n") + 1
    frozen_bytes = (SEG0 + SEG1)[:row4_end]
    frozen_sha = _sha(frozen_bytes)
    frozen_cursor = bridge.BridgeCursor(
        offset=row4_end,
        file_identity=id_before,
        generation=snap_before.bridge_cursor.generation,
    )
    sealed_rel = source.resolve_chain_cursor(m_before, id_before, len(SEG0))
    active_rel = source.resolve_chain_cursor(m_before, id_before, row4_end)
    assert sealed_rel.segment_chain == m_before["entries"][0]["chain"]
    assert active_rel.segment_chain is None

    # Simulate writer completing a clean rotation: SEG1 is sealed, new events.jsonl has SEG2.
    shared = active_path.parent
    archive = shared / "archive"
    (archive / f"{_sha(SEG1)}.jsonl").write_bytes(SEG1)
    m_after = chain.build_manifest([SEG0, SEG1])
    (shared / "events.chain.json").write_bytes(chain.dump_manifest(m_after))
    next_active = shared / "events.jsonl.next"
    next_active.write_bytes(SEG2)
    os.replace(next_active, active_path)
    id_after = _file_id(active_path)
    assert id_after != id_before

    # Segment-relative cursor in SEG0 stays valid forever; active-relative cursor refuses.
    assert (
        source.chain_cursor_to_global_offset(
            m_after, sealed_rel, current_active_file_identity=id_after
        )
        == len(SEG0)
    )
    with pytest.raises(ChainSourceError):
        source.chain_cursor_to_global_offset(
            m_after, active_rel, current_active_file_identity=id_after
        )

    # Strict default (allow_rotation_extension=False) refuses the rotated active file.
    with pytest.raises(ChainSourceError):
        with source.open_chain_source(
            active_path,
            end_cursor=frozen_cursor,
            expected_prefix_sha256=frozen_sha,
        ):
            pass

    # Opt-in allow_rotation_extension=True verifies the extended chain and yields exact frozen bytes!
    with source.open_chain_source(
        active_path,
        end_cursor=frozen_cursor,
        expected_prefix_sha256=frozen_sha,
        allow_rotation_extension=True,
    ) as stream:
        assert stream.read() == frozen_bytes


def test_multi_megabyte_chunks_long_lines_and_mid_row_cursor_refusals(
    tmp_path: Path,
) -> None:
    """Exercise >1 MiB multi-chunk segments/active reads, >4 KiB readline, and non-LF end_offset refusals."""
    # Build >1.2 MiB rows including a 10 KiB message to span multiple 4 KiB readline steps
    # and multiple 1 MiB (_READ_CHUNK) verification chunks.
    big_row = (
        json.dumps(
            {
                "ts_utc": "2026-12-20T12:30:00Z",
                "agent": "codex-lead-1",
                "type": "message",
                "task_id": "big-chunk",
                "payload_pad": "Z" * 10_000,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    large_seg0 = big_row * 130  # ~1.31 MiB (> 1 MiB _READ_CHUNK)
    large_active = big_row * 125  # ~1.26 MiB (> 1 MiB _READ_CHUNK)
    active_path, manifest, manifest_sha, active_id = _write_rolling_layout(
        tmp_path, [large_seg0], large_active
    )

    total_len = len(large_seg0) + len(large_active)
    budget_ok = prefix._SourceReadBudget(3 * total_len)
    snap = source.scan_chain_source(
        active_path,
        pinned_chain_digest=manifest["head"],
        expected_active_file_identity=active_id,
        expected_manifest_sha256=manifest_sha,
        source_budget=budget_ok,
    )
    assert snap.end_offset == total_len
    assert snap.prefix_sha256 == _sha(large_seg0 + large_active)

    with source.open_chain_source(
        active_path,
        end_cursor=snap.bridge_cursor,
        expected_prefix_sha256=snap.prefix_sha256,
        expected_manifest_sha256=manifest_sha,
    ) as stream:
        first_line = stream.readline()
        assert first_line == big_row
        # Limited readline(100) stops at 100 bytes without losing position.
        partial = stream.readline(100)
        assert partial == big_row[:100]
        rest = stream.readline()
        assert partial + rest == big_row

    # Non-LF end_offset inside sealed segment AND inside active file must both refuse.
    mid_sealed = len(big_row) - 3
    mid_active = len(large_seg0) + len(big_row) - 3
    for bad_end in (mid_sealed, mid_active):
        with pytest.raises(ChainSourceError, match="LF"):
            source.check_chain_source(
                active_path,
                pinned_chain_digest=manifest["head"],
                expected_active_file_identity=active_id,
                expected_manifest_sha256=manifest_sha,
                end_offset=bad_end,
            )
        with pytest.raises(ChainSourceError, match="LF"):
            source.scan_chain_source(
                active_path,
                pinned_chain_digest=manifest["head"],
                expected_active_file_identity=active_id,
                expected_manifest_sha256=manifest_sha,
                end_offset=bad_end,
            )

    # Uppercase unlisted <HEX64>.JSONL in archive must also be refused on case-insensitive FS.
    extra_upper = (_sha(_rows(80, 81)).upper()) + ".JSONL"
    (active_path.parent / "archive" / extra_upper).write_bytes(_rows(80, 81))
    with pytest.raises(ChainSourceError):
        source.check_chain_source(
            active_path,
            pinned_chain_digest=manifest["head"],
            expected_active_file_identity=active_id,
            expected_manifest_sha256=manifest_sha,
        )
