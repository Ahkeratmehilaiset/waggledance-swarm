# SPDX-License-Identifier: BUSL-1.1
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "bridge_segment_chain.py"

sys.path.insert(0, str(ROOT))

from tools import bridge_segment_chain as chain  # noqa: E402
from tools.bridge_segment_chain import SegmentChainError  # noqa: E402


def _rows(first: int, last: int) -> bytes:
    lines = []
    for number in range(first, last + 1):
        row = {"ts_utc": f"2026-01-01T00:00:{number:02d}Z", "seq": number, "pad": "x" * number}
        lines.append(json.dumps(row, separators=(",", ":")).encode("ascii") + b"\n")
    return b"".join(lines)


SEGMENTS = [_rows(1, 3), _rows(4, 5), _rows(6, 9)]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest(count: int = 3) -> dict:
    return chain.build_manifest(SEGMENTS[:count])


def _layout(tmp_path: Path, count: int, active: bytes) -> tuple[dict, Path, Path]:
    """Write ``count`` sealed segments and an active file. Return paths."""
    manifest = _manifest(count)
    archive = tmp_path / "archive"
    archive.mkdir()
    for data in SEGMENTS[:count]:
        (archive / (_sha(data) + ".jsonl")).write_bytes(data)
    active_path = tmp_path / "events.jsonl"
    active_path.write_bytes(active)
    return manifest, archive, active_path


# --- the chain rule, checked against an independent computation -------------


def test_chain_rule_matches_the_written_rule() -> None:
    digests = [_sha(data) for data in SEGMENTS]
    first = hashlib.sha256(b"wd-chain-v1\n" + digests[0].encode()).hexdigest()
    second = hashlib.sha256(first.encode() + b"\n" + digests[1].encode()).hexdigest()
    third = hashlib.sha256(second.encode() + b"\n" + digests[2].encode()).hexdigest()
    manifest = _manifest()
    assert [entry["chain"] for entry in manifest["entries"]] == [first, second, third]
    assert manifest["head"] == third
    assert chain.chain_digest(None, digests[0]) == first


def test_chain_rule_has_a_fixed_known_value() -> None:
    # Guards the rule itself: a change of domain text or separator shows here.
    assert chain.chain_digest(None, "0" * 64) == hashlib.sha256(
        b"wd-chain-v1\n" + b"0" * 64
    ).hexdigest()
    assert chain.chain_digest("0" * 64, "1" * 64) != chain.chain_digest("1" * 64, "0" * 64)


@pytest.mark.parametrize("bad", ["", "0" * 63, "0" * 65, "A" * 64, "g" * 64, None, 5])
def test_chain_digest_refuses_malformed_digests(bad: object) -> None:
    with pytest.raises(SegmentChainError):
        chain.chain_digest(None, bad)  # type: ignore[arg-type]
    if bad is not None:
        with pytest.raises(SegmentChainError):
            chain.chain_digest(bad, "0" * 64)  # type: ignore[arg-type]


def test_manifest_fields_describe_the_segments() -> None:
    manifest = _manifest()
    first = manifest["entries"][0]
    assert first["sha256"] == _sha(SEGMENTS[0])
    assert first["bytes"] == len(SEGMENTS[0])
    assert first["rows"] == 3
    assert first["first_ts_utc"] == "2026-01-01T00:00:01Z"
    assert first["last_ts_utc"] == "2026-01-01T00:00:03Z"
    assert manifest["total_rows"] == 9
    assert manifest["total_bytes"] == sum(len(data) for data in SEGMENTS)


def test_single_row_segment_is_described() -> None:
    entry = chain.describe_segment(_rows(7, 7))
    assert entry["rows"] == 1
    assert entry["first_ts_utc"] == entry["last_ts_utc"] == "2026-01-01T00:00:07Z"


@pytest.mark.parametrize(
    "data",
    [b"", b'{"a":1}', b"not json\n", b"[1]\n", b'{"ts_utc":5}\n', b'{"a":1}\nbroken\n'],
)
def test_describe_segment_refuses_bad_bytes(data: bytes) -> None:
    with pytest.raises(SegmentChainError):
        chain.describe_segment(data)


def test_build_refuses_empty_and_repeated_segments() -> None:
    with pytest.raises(SegmentChainError):
        chain.build_manifest([])
    with pytest.raises(SegmentChainError):
        chain.build_manifest([SEGMENTS[0], SEGMENTS[1], SEGMENTS[0]])


# --- pin acceptance: the nine cases of the design note ----------------------


def _pin_cases() -> dict[str, tuple[str, list, bool]]:
    entries = _manifest()["entries"]
    changed = dict(entries[1], sha256="0" * 64)
    return {
        "same_chain": (entries[1]["chain"], entries[:2], True),
        "extended_after_launch": (entries[1]["chain"], entries, True),
        "pin_is_first_entry": (entries[0]["chain"], entries, True),
        "shortened_below_pin": (entries[2]["chain"], entries[:2], False),
        "entry_dropped": (entries[1]["chain"], [entries[0], entries[2]], False),
        "entries_reordered": (entries[1]["chain"], [entries[1], entries[0], entries[2]], False),
        "segment_digest_changed": (entries[1]["chain"], [entries[0], changed, entries[2]], False),
        "foreign_chain": (_sha(b"other"), entries, False),
        "empty_manifest": (entries[0]["chain"], [], False),
    }


@pytest.mark.parametrize("name", sorted(_pin_cases()))
def test_pin_acceptance_cases(name: str) -> None:
    pin, entries, expected = _pin_cases()[name]
    manifest = {
        "schema": chain.MANIFEST_SCHEMA,
        "entries": copy.deepcopy(entries),
        "head": entries[-1]["chain"] if entries else None,
        "total_bytes": sum(entry["bytes"] for entry in entries),
        "total_rows": sum(entry["rows"] for entry in entries),
    }
    if expected:
        index = chain.locate_pin(manifest, pin)
        assert manifest["entries"][index]["chain"] == pin
    else:
        with pytest.raises(SegmentChainError):
            chain.locate_pin(manifest, pin)


def test_pin_index_tells_what_was_sealed_after_launch() -> None:
    manifest = _manifest()
    assert chain.locate_pin(manifest, manifest["entries"][0]["chain"]) == 0
    assert chain.locate_pin(manifest, manifest["head"]) == 2


@pytest.mark.parametrize("pin", ["", "A" * 64, None, 7, "0" * 63])
def test_locate_pin_refuses_malformed_pins(pin: object) -> None:
    with pytest.raises(SegmentChainError):
        chain.locate_pin(_manifest(), pin)


def test_is_extension() -> None:
    assert chain.is_extension(_manifest(2), _manifest(3))
    assert chain.is_extension(_manifest(3), _manifest(3))
    assert not chain.is_extension(_manifest(3), _manifest(2))
    other = chain.build_manifest([SEGMENTS[1], SEGMENTS[0]])
    assert not chain.is_extension(_manifest(1), other)


# --- strict manifest parsing ------------------------------------------------


def test_dump_and_parse_round_trip() -> None:
    manifest = _manifest()
    raw = chain.dump_manifest(manifest)
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1
    assert chain.parse_manifest(raw) == manifest


def _mutations() -> dict[str, bytes]:
    good = _manifest()
    raw = chain.dump_manifest(good)

    def edited(change) -> bytes:
        manifest = copy.deepcopy(good)
        change(manifest)
        text = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        return text.encode("utf-8") + b"\n"

    def set_entry(key: str, value: object):
        return lambda manifest: manifest["entries"][1].__setitem__(key, value)

    return {
        "empty": b"",
        "not_json": b"{\n",
        "list_at_top": b"[]\n",
        "oversized": b" " * (chain.MAX_MANIFEST_BYTES + 1),
        "no_final_newline": raw[:-1],
        "extra_newline": raw + b"\n",
        "pretty_printed": json.dumps(good, sort_keys=True, indent=1).encode() + b"\n",
        "keys_unsorted": json.dumps(good, separators=(",", ":")).encode() + b"\n",
        "repeated_field": raw.replace(b'"head":', b'"head":null,"head":', 1),
        "non_ascii": raw.replace(b"wd.bridge", "wd.brïdge".encode("utf-8"), 1),
        "nan_total": raw.replace(b'"total_rows":9', b'"total_rows":NaN', 1),
        "unknown_schema": edited(lambda m: m.__setitem__("schema", "wd.other.v1")),
        "extra_top_field": edited(lambda m: m.__setitem__("note", "x")),
        "missing_top_field": edited(lambda m: m.pop("total_rows")),
        "no_entries": edited(lambda m: m.__setitem__("entries", [])),
        "entry_extra_field": edited(set_entry("note", "x")),
        "entry_missing_field": edited(lambda m: m["entries"][1].pop("rows")),
        "upper_case_digest": edited(set_entry("sha256", good["entries"][1]["sha256"].upper())),
        "changed_digest": edited(set_entry("sha256", "0" * 64)),
        "changed_chain": edited(set_entry("chain", "0" * 64)),
        "bytes_is_true": edited(set_entry("bytes", True)),
        "bytes_is_zero": edited(set_entry("bytes", 0)),
        "bytes_is_text": edited(set_entry("bytes", "40")),
        "bytes_is_float": edited(set_entry("bytes", 40.0)),
        "rows_negative": edited(set_entry("rows", -1)),
        "rows_above_bytes": edited(set_entry("rows", 10**9)),
        "bytes_above_bound": edited(set_entry("bytes", chain.MAX_SEGMENT_BYTES + 1)),
        "time_is_number": edited(set_entry("first_ts_utc", 5)),
        "time_too_long": edited(set_entry("first_ts_utc", "2" * (chain.MAX_TIME_CHARS + 1))),
        "head_wrong": edited(lambda m: m.__setitem__("head", "0" * 64)),
        "head_is_older_entry": edited(lambda m: m.__setitem__("head", m["entries"][0]["chain"])),
        "total_bytes_wrong": edited(lambda m: m.__setitem__("total_bytes", 1)),
        "total_rows_float": edited(lambda m: m.__setitem__("total_rows", 9.0)),
        "total_rows_true": edited(lambda m: m.__setitem__("total_rows", True)),
        "entries_swapped": edited(lambda m: m["entries"].reverse()),
        "entry_repeated": edited(lambda m: m["entries"].append(m["entries"][0])),
        "entry_is_list": edited(lambda m: m["entries"].__setitem__(1, [])),
    }


@pytest.mark.parametrize("name", sorted(_mutations()))
def test_parse_refuses_every_mutation(name: str) -> None:
    with pytest.raises(SegmentChainError):
        chain.parse_manifest(_mutations()[name])


def test_mutations_differ_from_the_good_manifest() -> None:
    # A mutation that left the bytes unchanged would pass for the wrong reason.
    raw = chain.dump_manifest(_manifest())
    for name, mutated in _mutations().items():
        assert mutated != raw, name


def test_time_may_be_absent() -> None:
    manifest = chain.build_manifest([b'{"a":1}\n'])
    assert manifest["entries"][0]["first_ts_utc"] is None
    assert chain.parse_manifest(chain.dump_manifest(manifest)) == manifest


# --- reading a sealed segment -----------------------------------------------


def test_read_verified_segment_returns_the_verified_bytes(tmp_path: Path) -> None:
    manifest, archive, _ = _layout(tmp_path, 2, b"")
    entry = manifest["entries"][1]
    data = chain.read_verified_segment(entry, archive / (entry["sha256"] + ".jsonl"))
    assert data == SEGMENTS[1]
    assert _sha(data) == entry["sha256"]


def test_read_refuses_changed_bytes_of_equal_length(tmp_path: Path) -> None:
    manifest, archive, _ = _layout(tmp_path, 1, b"")
    entry = manifest["entries"][0]
    path = archive / (entry["sha256"] + ".jsonl")
    path.write_bytes(SEGMENTS[0].replace(b"x", b"y", 1))
    with pytest.raises(SegmentChainError, match="digest"):
        chain.read_verified_segment(entry, path)


def test_read_refuses_wrong_length_name_and_rows(tmp_path: Path) -> None:
    manifest, archive, _ = _layout(tmp_path, 2, b"")
    entry = manifest["entries"][0]
    path = archive / (entry["sha256"] + ".jsonl")
    with pytest.raises(SegmentChainError, match="name"):
        chain.read_verified_segment(manifest["entries"][1], path)
    with pytest.raises(SegmentChainError, match="rows"):
        chain.read_verified_segment(dict(entry, rows=entry["rows"] + 1), path)
    path.write_bytes(SEGMENTS[0] + b"\n")
    with pytest.raises(SegmentChainError, match="length"):
        chain.read_verified_segment(entry, path)
    with pytest.raises(SegmentChainError):
        chain.read_verified_segment(dict(entry, note="x"), path)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        chain.read_verified_segment(entry, path)


def test_read_refuses_a_second_hard_link(tmp_path: Path) -> None:
    manifest, archive, _ = _layout(tmp_path, 1, b"")
    entry = manifest["entries"][0]
    path = archive / (entry["sha256"] + ".jsonl")
    try:
        os.link(path, tmp_path / "second-name")
    except OSError:
        pytest.skip("hard links are not available here")
    with pytest.raises(SegmentChainError, match="plain"):
        chain.read_verified_segment(entry, path)


def test_read_refuses_a_folder_in_place_of_a_segment(tmp_path: Path) -> None:
    manifest = _manifest(1)
    entry = manifest["entries"][0]
    folder = tmp_path / (entry["sha256"] + ".jsonl")
    folder.mkdir()
    with pytest.raises(SegmentChainError, match="plain"):
        chain.read_verified_segment(entry, folder)


# --- what an interrupted sealing leaves behind ------------------------------


def test_consistent_state(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 2, SEGMENTS[2])
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_CONSISTENT
    assert state.reasons == () and state.removable == () and state.active_reset_bytes == 0
    assert state.listed == tuple(sorted(_sha(data) for data in SEGMENTS[:2]))


def test_consistent_with_empty_active_file(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 2, b"")
    assert chain.classify_archive(manifest, archive, active).status == chain.STATUS_CONSISTENT


def test_no_manifest_and_no_archive_is_consistent(tmp_path: Path) -> None:
    active = tmp_path / "events.jsonl"
    active.write_bytes(SEGMENTS[0])
    state = chain.classify_archive(None, tmp_path / "archive", active)
    assert state.status == chain.STATUS_CONSISTENT


def test_foreign_names_are_reported_and_do_not_change_the_status(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 1, SEGMENTS[1])
    (archive / "events-before-20260712.jsonl").write_bytes(b"old\n")
    (archive / "notes").mkdir()
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_CONSISTENT
    assert state.foreign == ("events-before-20260712.jsonl", "notes")


def test_stopped_after_copy_before_manifest(tmp_path: Path) -> None:
    # Step 1 done: the copy exists under its digest name, the manifest is old.
    manifest, archive, active = _layout(tmp_path, 1, SEGMENTS[1] + SEGMENTS[2])
    name = _sha(SEGMENTS[1]) + ".jsonl"
    (archive / name).write_bytes(SEGMENTS[1])
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_RECOVERABLE
    assert state.removable == (name,)
    assert state.active_reset_bytes == 0


def test_stopped_during_copy(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 1, SEGMENTS[1])
    name = _sha(SEGMENTS[1]) + ".jsonl.part"
    (archive / name).write_bytes(SEGMENTS[1][:11])
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_RECOVERABLE
    assert state.removable == (name,)


def test_empty_part_file_is_removable(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 1, SEGMENTS[1])
    name = "0" * 64 + ".jsonl.part"
    (archive / name).write_bytes(b"")
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_RECOVERABLE and state.removable == (name,)


def test_stopped_after_manifest_before_active_reset(tmp_path: Path) -> None:
    # Steps 1 and 2 done: the newest listed segment is still in the active file,
    # so segment plus active file would give those rows twice.
    manifest, archive, active = _layout(tmp_path, 2, SEGMENTS[1] + SEGMENTS[2])
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_RECOVERABLE
    assert state.active_reset_bytes == len(SEGMENTS[1])
    assert state.removable == ()


def test_older_segment_at_start_of_active_is_not_called_a_reset(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 2, SEGMENTS[0] + SEGMENTS[2])
    state = chain.classify_archive(manifest, archive, active)
    assert state.active_reset_bytes == 0
    assert state.status == chain.STATUS_CONSISTENT


@pytest.mark.parametrize(
    "case",
    [
        "unlisted_not_from_active",
        "unlisted_name_differs_from_bytes",
        "unlisted_longer_than_active",
        "part_not_from_active",
        "listed_missing",
        "listed_wrong_length",
        "listed_wrong_digest",
        "listed_is_a_folder",
        "unlisted_is_a_folder",
        "active_missing_with_unlisted",
    ],
)
def test_refused_states(tmp_path: Path, case: str) -> None:
    manifest, archive, active = _layout(tmp_path, 2, SEGMENTS[2])
    listed = archive / (_sha(SEGMENTS[1]) + ".jsonl")
    stray = _rows(20, 22)
    if case == "unlisted_not_from_active":
        (archive / (_sha(stray) + ".jsonl")).write_bytes(stray)
    elif case == "unlisted_name_differs_from_bytes":
        # A true copy of the start of the active file under another digest name.
        (archive / ("0" * 64 + ".jsonl")).write_bytes(SEGMENTS[2])
    elif case == "unlisted_longer_than_active":
        longer = SEGMENTS[2] + stray
        (archive / (_sha(longer) + ".jsonl")).write_bytes(longer)
    elif case == "part_not_from_active":
        (archive / (_sha(stray) + ".jsonl.part")).write_bytes(stray)
    elif case == "listed_missing":
        listed.unlink()
    elif case == "listed_wrong_length":
        listed.write_bytes(SEGMENTS[1] + b"\n")
    elif case == "listed_wrong_digest":
        listed.write_bytes(SEGMENTS[1].replace(b"x", b"y", 1))
    elif case == "listed_is_a_folder":
        listed.unlink()
        listed.mkdir()
    elif case == "unlisted_is_a_folder":
        (archive / ("0" * 64 + ".jsonl")).mkdir()
    elif case == "active_missing_with_unlisted":
        (archive / (_sha(SEGMENTS[2]) + ".jsonl")).write_bytes(SEGMENTS[2])
        active.unlink()
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_REFUSE, state
    assert state.removable == ()
    assert state.reasons


def test_refusal_outranks_a_removable_file(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 1, SEGMENTS[1] + SEGMENTS[2])
    good = _sha(SEGMENTS[1]) + ".jsonl"
    (archive / good).write_bytes(SEGMENTS[1])
    stray = _rows(20, 22)
    (archive / (_sha(stray) + ".jsonl")).write_bytes(stray)
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_REFUSE
    assert state.removable == (good,)


def test_digest_named_file_without_a_manifest_is_refused_unless_explained(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    active = tmp_path / "events.jsonl"
    active.write_bytes(SEGMENTS[0] + SEGMENTS[1])
    stray = _rows(20, 22)
    (archive / (_sha(stray) + ".jsonl")).write_bytes(stray)
    assert chain.classify_archive(None, archive, active).status == chain.STATUS_REFUSE
    (archive / (_sha(stray) + ".jsonl")).unlink()
    (archive / (_sha(SEGMENTS[0]) + ".jsonl")).write_bytes(SEGMENTS[0])
    assert chain.classify_archive(None, archive, active).status == chain.STATUS_RECOVERABLE


def test_archive_that_is_a_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "archive").write_bytes(b"x")
    active = tmp_path / "events.jsonl"
    active.write_bytes(b"")
    with pytest.raises(SegmentChainError, match="folder"):
        chain.classify_archive(None, tmp_path / "archive", active)


def test_classify_changes_nothing_on_disk(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 1, SEGMENTS[1] + SEGMENTS[2])
    (archive / (_sha(SEGMENTS[1]) + ".jsonl")).write_bytes(SEGMENTS[1])
    (archive / ("0" * 64 + ".jsonl.part")).write_bytes(b"")

    def snapshot() -> dict[str, tuple[int, int, str]]:
        result = {}
        for path in sorted(tmp_path.rglob("*")):
            if path.is_file():
                info = path.stat()
                result[str(path.relative_to(tmp_path))] = (
                    info.st_size,
                    info.st_mtime_ns,
                    _sha(path.read_bytes()),
                )
        return result

    before = snapshot()
    chain.classify_archive(manifest, archive, active)
    assert snapshot() == before


# --- command line -----------------------------------------------------------


def _run(*args: object) -> tuple[int, dict]:
    done = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return done.returncode, json.loads(done.stdout)


def test_command_line_accepts_a_consistent_layout(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 2, SEGMENTS[2])
    path = tmp_path / "events.chain.json"
    path.write_bytes(chain.dump_manifest(manifest))
    code, result = _run(
        "--manifest", path, "--archive", archive, "--active", active,
        "--pin", manifest["entries"][0]["chain"],
    )
    assert code == 0
    assert result == {
        "ok": True,
        "head": manifest["head"],
        "segments": 2,
        "pin_index": 0,
        "archive_status": "consistent",
        "reasons": [],
    }


def test_command_line_refuses_bad_pin_and_bad_layout(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 2, SEGMENTS[2])
    path = tmp_path / "events.chain.json"
    path.write_bytes(chain.dump_manifest(manifest))
    code, result = _run("--manifest", path, "--pin", "0" * 64)
    assert code == 1 and result["ok"] is False and "pinned chain" in result["error"]
    (archive / (_sha(SEGMENTS[1]) + ".jsonl")).unlink()
    code, result = _run("--manifest", path, "--archive", archive, "--active", active)
    assert code == 1 and result["archive_status"] == "refuse"
    code, result = _run("--manifest", tmp_path / "absent.json")
    assert code == 1 and result == {"ok": False, "error": "FileNotFoundError"}
    path.write_bytes(chain.dump_manifest(manifest)[:-1])
    code, result = _run("--manifest", path)
    assert code == 1 and "canonical" in result["error"]


def test_read_refuses_a_change_seen_between_check_and_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, archive, _ = _layout(tmp_path, 1, b"")
    entry = manifest["entries"][0]
    path = archive / (entry["sha256"] + ".jsonl")
    real = os.fstat

    class Later:
        def __init__(self, info: os.stat_result) -> None:
            self.st_size = info.st_size
            self.st_mtime_ns = info.st_mtime_ns + 1

    monkeypatch.setattr(chain.os, "fstat", lambda handle: Later(real(handle)))
    with pytest.raises(SegmentChainError, match="changed during read"):
        chain.read_verified_segment(entry, path)


# --- the active file itself (review of pull request 2323) -------------------


def test_missing_active_file_is_refused_when_a_manifest_exists(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 2, SEGMENTS[2])
    active.unlink()
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_REFUSE
    assert "active file is absent or not a plain file" in state.reasons
    assert state.active_reset_bytes == 0 and state.removable == ()


def test_missing_active_file_is_refused_even_without_an_archive_folder(tmp_path: Path) -> None:
    state = chain.classify_archive(_manifest(1), tmp_path / "archive", tmp_path / "events.jsonl")
    assert state.status == chain.STATUS_REFUSE
    assert "active file is absent or not a plain file" in state.reasons


def test_active_that_is_a_folder_is_refused(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 1, b"")
    active.unlink()
    active.mkdir()
    assert chain.classify_archive(manifest, archive, active).status == chain.STATUS_REFUSE
    assert chain.classify_archive(None, tmp_path / "none", active).status == chain.STATUS_REFUSE


def test_missing_active_without_manifest(tmp_path: Path) -> None:
    active = tmp_path / "events.jsonl"
    archive = tmp_path / "archive"
    # Nothing written yet: no manifest, no archive, no active file.
    assert chain.classify_archive(None, archive, active).status == chain.STATUS_CONSISTENT
    archive.mkdir()
    (archive / "events-before-20260712.jsonl").write_bytes(b"old\n")
    assert chain.classify_archive(None, archive, active).status == chain.STATUS_CONSISTENT
    # Any segment or part file without an active file is refused.
    (archive / ("0" * 64 + ".jsonl.part")).write_bytes(b"")
    state = chain.classify_archive(None, archive, active)
    assert state.status == chain.STATUS_REFUSE and state.removable == ()


def test_empty_and_interrupted_cases_are_kept(tmp_path: Path) -> None:
    manifest, archive, active = _layout(tmp_path, 1, b"")
    assert chain.classify_archive(manifest, archive, active).status == chain.STATUS_CONSISTENT
    active.write_bytes(SEGMENTS[0] + SEGMENTS[1])
    state = chain.classify_archive(manifest, archive, active)
    assert state.status == chain.STATUS_RECOVERABLE
    assert state.active_reset_bytes == len(SEGMENTS[0])
    assert active.read_bytes()[state.active_reset_bytes:] == SEGMENTS[1]


# --- one size bound for writing and reading (review of pull request 2323) ---


def _largest_valid_manifest() -> dict:
    """MAX_ENTRIES entries, every field at its widest, with true chain links."""
    stamp = "9" * chain.MAX_TIME_CHARS
    entries, previous = [], None
    for number in range(chain.MAX_ENTRIES):
        digest = hashlib.sha256(str(number).encode()).hexdigest()
        previous = chain.chain_digest(previous, digest)
        entries.append({"sha256": digest, "bytes": chain.MAX_SEGMENT_BYTES,
                        "rows": chain.MAX_SEGMENT_BYTES, "first_ts_utc": stamp,
                        "last_ts_utc": stamp, "chain": previous})
    return {"schema": chain.MANIFEST_SCHEMA, "entries": entries, "head": previous,
            "total_bytes": chain.MAX_ENTRIES * chain.MAX_SEGMENT_BYTES,
            "total_rows": chain.MAX_ENTRIES * chain.MAX_SEGMENT_BYTES}


def test_oversized_manifest_is_refused_on_write() -> None:
    # Valid in every field, yet wider than the bound: it must not be written.
    manifest = _largest_valid_manifest()
    assert chain.validate_manifest(manifest) is manifest
    with pytest.raises(SegmentChainError, match="bound"):
        chain.dump_manifest(manifest)


def test_reported_case_is_refused_when_built() -> None:
    # 4096 one-row segments with microsecond offset times: 1,114,277 bytes.
    segments = [
        json.dumps({"ts_utc": "2026-12-20T00:00:00.123456+00:00", "n": number}).encode() + b"\n"
        for number in range(chain.MAX_ENTRIES)
    ]
    with pytest.raises(SegmentChainError, match="bound"):
        chain.build_manifest(segments)
    # The same segments under the bound are built, written and read back.
    manifest = chain.build_manifest(segments[:3000])
    raw = chain.dump_manifest(manifest)
    assert len(raw) <= chain.MAX_MANIFEST_BYTES
    assert chain.parse_manifest(raw) == manifest


def _canonical(manifest: dict) -> bytes:
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"


def _manifest_of(entries: list) -> dict:
    return {"schema": chain.MANIFEST_SCHEMA, "entries": entries, "head": entries[-1]["chain"],
            "total_bytes": len(entries), "total_rows": len(entries)}


_BASE_TIME = "9" * 40


def _manifest_exactly_at_the_bound() -> dict:
    """As many 40-character-time entries as fit, then times grown to land on it."""
    def entries_of(count: int) -> list[dict]:
        items, previous = [], None
        for number in range(count):
            digest = hashlib.sha256(str(number).encode()).hexdigest()
            previous = chain.chain_digest(previous, digest)
            items.append({"sha256": digest, "bytes": 1, "rows": 1, "first_ts_utc": _BASE_TIME,
                          "last_ts_utc": _BASE_TIME, "chain": previous})
        return items

    def size_of(items: list) -> int:
        return len(_canonical(_manifest_of(items)))

    count = chain.MAX_MANIFEST_BYTES // (size_of(entries_of(2)) - size_of(entries_of(1)))
    while size_of(entries_of(count)) > chain.MAX_MANIFEST_BYTES:
        count -= 1
    entries = entries_of(count)
    assert count < chain.MAX_ENTRIES
    slack = chain.MAX_MANIFEST_BYTES - size_of(entries)
    index = 0
    while slack:
        gain = min(slack, chain.MAX_TIME_CHARS - len(_BASE_TIME))
        entries[index]["first_ts_utc"] = _BASE_TIME + "9" * gain
        slack -= gain
        index += 1
    return _manifest_of(entries)


def test_real_bound_exact_and_one_above() -> None:
    exact = _manifest_exactly_at_the_bound()
    raw = chain.dump_manifest(exact)
    assert len(raw) == chain.MAX_MANIFEST_BYTES
    assert chain.parse_manifest(raw) == exact
    # One byte more: one time grown by one character.
    above = copy.deepcopy(exact)
    assert above["entries"][-1]["last_ts_utc"] == _BASE_TIME
    above["entries"][-1]["last_ts_utc"] = _BASE_TIME + "9"
    assert chain.validate_manifest(above) is above
    assert len(_canonical(above)) == chain.MAX_MANIFEST_BYTES + 1
    with pytest.raises(SegmentChainError, match="bound"):
        chain.dump_manifest(above)
    with pytest.raises(SegmentChainError, match="bound"):
        chain.parse_manifest(_canonical(above))


def test_dump_and_build_refuse_what_parse_would_refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    size = len(chain.dump_manifest(manifest))
    monkeypatch.setattr(chain, "MAX_MANIFEST_BYTES", size)
    assert chain.parse_manifest(chain.dump_manifest(manifest)) == manifest
    monkeypatch.setattr(chain, "MAX_MANIFEST_BYTES", size - 1)
    with pytest.raises(SegmentChainError, match="bound"):
        chain.dump_manifest(manifest)
    with pytest.raises(SegmentChainError, match="bound"):
        chain.build_manifest(SEGMENTS)


@pytest.mark.parametrize("stamp", ["2" * 65, "2026-12-20T00:00:00\u00e4"])
def test_segment_time_must_be_short_ascii(stamp: str) -> None:
    row = json.dumps({"ts_utc": stamp}).encode("ascii") + b"\n"
    with pytest.raises(SegmentChainError, match="time"):
        chain.describe_segment(row)
