"""Synthetic tests of the opt-in offline builder entry tools/wd_mind_fts_build_offline.py.

Every input is an invented file under tmp_path, taken from the fixture of the
local query entry tests, so the builder and the reader are checked on the same
pinned files. Nothing here reads a live log, policy, index or roster, and no
process is started.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import wd_bridge_mind_session as session  # noqa: E402
from tools import wd_mind_fts_build_offline as builder  # noqa: E402
from tools import wd_mind_fts_candidates as fts  # noqa: E402

_BASE_PATH = Path(__file__).with_name("test_wd_mind_session_local_fts.py")
_spec = importlib.util.spec_from_file_location("wd_local_fts_fixture_for_builder", _BASE_PATH)
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)

# Options of a read that the builder does not take.
_READ_ONLY_OPTIONS = ("--mode", "--fleet", "--fleet-sha256", "--reader-scope", "--query",
                      "--worker-lanes", "--worker-lanes-sha256")
_PACKAGE_LIST = ROOT / "ops" / "windows" / "reboot" / "bridge-code-files.json"


@pytest.fixture()
def fx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WD_MIND_READ_ENABLED", "1")
    monkeypatch.setenv(session._LOCAL_FTS_ENABLE_ENV, "1")
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", base._LANE)
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", base._UUID)
    monkeypatch.setenv(builder.ENABLE_ENV, "1")
    return base._Fixture(tmp_path)


def _build_argv(fx, **pins) -> list[str]:
    """The builder's argument list for the same pinned files as a read with these pins."""
    overrides = {key: value for key, value in pins.items() if key.startswith("--")}
    flags = {key: value for key, value in pins.items() if not key.startswith("--")}
    read = fx.argv(base._ALPHA, mode="fts", **flags, **overrides)
    argv = [builder.FLAG]
    for key, value in zip(read[1::2], read[2::2]):
        if key not in _READ_ONLY_OPTIONS:
            argv += [key, value]
    return argv


def _run_build(capsys, argv: list[str]) -> tuple[int, str, str]:
    code = builder.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _built(capsys, argv: list[str]) -> dict:
    code, out, err = _run_build(capsys, argv)
    assert code == 0 and err == "", err
    shown = json.loads(out)
    assert set(shown) == {"schema", "authority", "status", "synthetic_only", "index_name",
                          "policy_sha256", "cleanup"}
    assert shown["schema"] == builder.SCHEMA and shown["authority"] == "none"
    assert shown["status"] == "BUILT" and shown["synthetic_only"] is True and shown["cleanup"] == "none"
    return shown


def _build_refused(capsys, argv: list[str], reason: str | None = None) -> dict:
    code, out, err = _run_build(capsys, argv)
    assert code == 2 and out == ""
    shown = json.loads(err)
    assert shown["error"] == "mind_offline_fts_build_refused" and shown["authority"] == "none"
    assert set(shown) <= {"error", "reason", "authority"}
    if reason is not None:
        assert shown.get("reason") == reason
    return shown


def _index_files(fx) -> dict[str, str]:
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(fx.index_dir.iterdir())}


def test_build_then_the_query_entry_reads_exactly_that_index(fx, capsys) -> None:
    # Before the build the read is refused: the query entry never builds.
    base._refused(capsys, fx.argv(base._ALPHA, mode="fts"))
    assert _index_files(fx) == {}
    code, out, err = _run_build(capsys, _build_argv(fx))
    assert code == 0 and err == "", err
    shown = json.loads(out)
    expected = fts.fresh_screened_index_path(
        fx.index_dir, anchor=fx.anchor, policy=fx.policy, reference_time_utc=base._REF_TIME)
    assert shown["index_name"] == expected.name and expected.is_file()
    assert shown["policy_sha256"] == fx.policy.policy_sha256()
    assert list(_index_files(fx)) == [expected.name]
    # One line, no row text, no query text, no path and no identifier.
    assert out.count("\n") == 1
    for leak in ("jatkuvuustarkistin", "Lead wrote", base._SECRET, base._ID_TERM, str(fx.tmp_path),
                 fx.log.name, str(fx.index_dir)):
        assert leak not in out
    before = _index_files(fx)
    for query in (base._ALPHA, "tarkistussummavirhe_beta"):
        direct_answer = base._answer(capsys, fx.argv(query))
        fts_answer = base._answer(capsys, fx.argv(query, mode="fts"))
        assert fts_answer["mode"] == "verified_candidates" and fts_answer["status"] == "FOUND"
        assert base._offsets(fts_answer) == base._offsets(direct_answer)
        assert fts_answer["policy_sha256"] == shown["policy_sha256"]
    assert _index_files(fx) == before


@pytest.mark.parametrize("pins", [
    {},
    {"quarantine": True},
    {"identifier_terms": True},
    {"blocked_markers": True},
    {"quarantine": True, "identifier_terms": True, "blocked_markers": True},
])
def test_the_builder_policy_is_the_query_entry_policy_for_every_pin_set(fx, capsys, pins) -> None:
    shown = _built(capsys, _build_argv(fx, **pins))
    # The direct mode needs no index, so its digest is the query entry's own.
    direct_answer = base._answer(capsys, fx.argv(base._ALPHA, **pins))
    assert shown["policy_sha256"] == direct_answer["policy_sha256"]
    fts_answer = base._answer(capsys, fx.argv(base._ALPHA, mode="fts", **pins))
    assert fts_answer["policy_sha256"] == shown["policy_sha256"]
    assert base._offsets(fts_answer) == base._offsets(direct_answer)


def test_an_index_built_for_other_pins_is_not_read(fx, capsys) -> None:
    _built(capsys, _build_argv(fx, quarantine=True))
    # Same source and time, other exclusion set: the read asks for another digest.
    base._refused(capsys, fx.argv(base._ALPHA, mode="fts"))
    assert len(_index_files(fx)) == 1


def test_default_off_and_the_query_switches_do_not_enable_it(fx, capsys, monkeypatch) -> None:
    monkeypatch.delenv(builder.ENABLE_ENV)
    _build_refused(capsys, _build_argv(fx), "offline_build_not_enabled")
    for value in ("0", "true", "yes", " 1"):
        monkeypatch.setenv(builder.ENABLE_ENV, value)
        _build_refused(capsys, _build_argv(fx), "offline_build_not_enabled")
    assert _index_files(fx) == {}
    # Its own switch is enough: the two switches of a read are not needed.
    monkeypatch.setenv(builder.ENABLE_ENV, "1")
    monkeypatch.delenv("WD_MIND_READ_ENABLED")
    monkeypatch.delenv(session._LOCAL_FTS_ENABLE_ENV)
    _built(capsys, _build_argv(fx))


def test_a_second_build_never_replaces_and_nothing_is_cleaned_up(fx, capsys) -> None:
    _built(capsys, _build_argv(fx))
    before = _index_files(fx)
    _build_refused(capsys, _build_argv(fx), "index_rebuild")
    assert _index_files(fx) == before
    # Another pin set adds a second file and leaves the first in place.
    _built(capsys, _build_argv(fx, quarantine=True))
    after = _index_files(fx)
    assert len(after) == 2 and all(after[name] == digest for name, digest in before.items())


def test_only_the_exact_argument_list_is_accepted(fx, capsys) -> None:
    good = _build_argv(fx)
    assert set(good[1::2]) == set(builder.REQUIRED)
    _build_refused(capsys, good[1:], "offline_build_args")
    _build_refused(capsys, [session._LOCAL_FTS_FLAG, *good[1:]], "offline_build_args")
    _build_refused(capsys, base._without(good, "--index-dir"), "offline_build_args")
    _build_refused(capsys, base._without(good, "--approval-reference-sha256"), "offline_build_args")
    for option, value in (("--query", base._ALPHA), ("--mode", "fts"), ("--reader-scope", "own"),
                          ("--fleet", str(fx.fleet_file)), ("--min-eligible-age-seconds", "60")):
        _build_refused(capsys, [*good, option, value], "offline_build_args")
    _build_refused(capsys, [*good, "--index-dir", str(fx.index_dir)], "offline_build_args")
    _build_refused(capsys, [*good, "--source"], "offline_build_args")
    bad_offset = _build_argv(fx, **{"--boundary-offset": "-1"})
    _build_refused(capsys, bad_offset, "offline_build_args")
    assert _index_files(fx) == {}


def test_pins_approval_anchor_and_live_log_name_fail_closed(fx, capsys, tmp_path: Path) -> None:
    _build_refused(capsys, _build_argv(fx, **{"--content-policy-sha256": "0" * 64}), "content_policy_pin")
    _build_refused(capsys, _build_argv(fx, **{"--quarantine-sha256": "0" * 64}), "quarantine_pin")
    _build_refused(capsys, _build_argv(fx, **{"--blocked-markers-sha256": "0" * 64}), "blocked_markers_pin")
    _build_refused(capsys, _build_argv(fx, **{"--identifier-terms-sha256": "0" * 64}), "identifier_terms_pin")
    # The file's own pin is right, the approval reference is not the one in the bundle.
    _build_refused(capsys, _build_argv(fx, **{"--approval-reference-sha256": "c" * 64}),
                   "identifier_policy_unapproved")
    _build_refused(capsys, _build_argv(fx, **{"--boundary-sha256": "0" * 64}))
    _build_refused(capsys, _build_argv(fx, **{"--reference-time-utc": "yesterday"}))
    live = tmp_path / ".agent-bridge" / "shared"
    live.mkdir(parents=True)
    live_log = live / "events.jsonl"
    live_log.write_bytes(fx.log.read_bytes())
    _build_refused(capsys, _build_argv(fx, **{"--source": str(live_log)}), "live_log_forbidden")
    _build_refused(capsys, _build_argv(fx, **{"--index-dir": str(tmp_path / "absent-index-dir")}))
    assert _index_files(fx) == {}


def test_static_the_builder_is_outside_the_package_and_off_the_read_and_launch_paths() -> None:
    definition = json.loads(_PACKAGE_LIST.read_text(encoding="utf-8"))
    relative = "tools/wd_mind_fts_build_offline.py"
    assert relative not in definition["python_files"]
    assert "tools.wd_mind_fts_build_offline" not in definition["import_smoke"]["package_modules"]
    assert relative not in set(definition["python_entrypoints"].values())
    name = "wd_mind_fts_build_offline"
    for packaged in definition["python_files"]:
        assert name not in (ROOT / packaged).read_text(encoding="utf-8", errors="replace"), packaged
    reboot = ROOT / "ops" / "windows" / "reboot"
    for script in sorted(reboot.glob("*.ps1")):
        text = script.read_text(encoding="utf-8", errors="replace")
        assert name not in text and builder.ENABLE_ENV not in text and builder.FLAG not in text, script.name
    source = (ROOT / relative).read_text(encoding="utf-8")
    for forbidden in ("subprocess", "os.system", "unlink", "rmtree", "purge(", "withdraw(",
                      "retire_owned", "time.time", "datetime"):
        assert forbidden not in source, forbidden
    assert source.count("build_fresh_screened(") == 1


def test_policy_construction_is_one_shared_function() -> None:
    """Builder and query entry call the same function; neither keeps a copy of its steps."""
    tool_text = Path(builder.__file__).read_text(encoding="utf-8")
    session_text = Path(session.__file__).read_text(encoding="utf-8")
    assert tool_text.count("session._local_fts_policy_from_pins(direct, args)") == 1
    for own_step in ("_selected_pin_read", "create_operator_pinned_policy_anchor",
                     "filtered_direct_policy_from_content_v3", "_LOCAL_FTS_RUNTIME_SEALED_MARKERS"):
        assert own_step not in tool_text, own_step
        assert own_step in session_text, own_step
    assert session_text.count("def _local_fts_policy_from_pins(direct, args):") == 1
    assert session_text.count("policy = _local_fts_policy_from_pins(direct, args)") == 1
    assert session_text.count("direct.filtered_direct_policy_from_content_v3(") == 1
    assert callable(session._local_fts_policy_from_pins)
