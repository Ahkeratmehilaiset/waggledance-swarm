"""Synthetic CLI tests of the opt-in local query entry of tools/wd_bridge_mind_session.py.

Every input is an invented file under tmp_path. Nothing here reads a live log,
a live policy, a live index or a real roster, and no process is started.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import wd_bridge_mind_session as session  # noqa: E402
from tools import wd_mind_filtered_direct as direct  # noqa: E402
from tools import wd_mind_fts_candidates as fts  # noqa: E402

_REF_TIME = "2026-12-30T12:10:00Z"
_LANE = "fable-5"
_WORKERS = ("gemini-build-1", "grok-build-1")
_CORE_BUILDERS = ("codex-lead-1", "codex-tools-1", "fable-5")
_UUIDS = {lane: "00000000-0000-4000-8000-%012x" % (index + 1)
          for index, lane in enumerate((*session.lane_reader.LANES, *_WORKERS))}
_UUID = _UUIDS[_LANE]
_FLAG = "--mind-local-fts-query"
_SECRET = "sk-live1234567890abcdef"
_Q_TASK = "syn-cli-quarantined-task"
_ALPHA = "jatkuvuustarkistin_alpha.py"


def _event(agent: str, message: str, *, ts_utc: str = "2026-12-30T12:00:00Z",
           to: str = "codex-tools-1", status: str = "info", task_id: str = "syn-cli-1") -> dict:
    return {"ts_utc": ts_utc, "agent": agent, "type": "message", "task_id": task_id,
            "status": status, "to": to, "role": "builder", "message": message, "payload": {}}


_EVENTS = (
    _event("codex-lead-1", "Lead wrote jatkuvuustarkistin_alpha.py for the wake path"),
    _event("fable-5", "Fable measured tarkistussummavirhe_beta in 420 ms"),
    _event("claude-rco-1", "rco author row canary_rco_author_gamma"),
    _event("codex-lead-1", "routed row canary_rco_route_delta", to="claude-rco-2"),
    _event("codex-tools-1", "secret row canary_secret_epsilon api_key=" + _SECRET),
    _event("grok-build-1", "removed row canary_policy_removed_zeta"),
    _event("gemini-build-1", "young row canary_too_young_eta", ts_utc="2026-12-30T12:09:30Z"),
    _event("codex-lead-1", "task row canary_quarantined_task_theta", task_id=_Q_TASK),
    _event("gemini-build-1", "ref row canary_quarantined_ref_iota"),
)
_REMOVED_INDEX = 5
_Q_TASK_INDEX = 7
_Q_REF_INDEX = 8
_EXCLUDED_TOKENS = ("canary_rco_author_gamma", "canary_rco_route_delta", "canary_secret_epsilon",
                    "canary_policy_removed_zeta", "canary_too_young_eta")


def _worker_doc(*, enabled: bool = True, capabilities: tuple[str, ...] = ("mind_read",),
                uuids: dict[str, str] = _UUIDS) -> bytes:
    return json.dumps({
        "schema": "wd.worker-lanes.v1", "enabled": enabled,
        "lanes": [{"agent": lane, "agent_uuid": uuids[lane], "role": "worker",
                   "capabilities": list(capabilities)} for lane in _WORKERS],
    }, separators=(",", ":")).encode("utf-8")


def _quarantine_doc(tasks: list, refs: list, **extra: object) -> bytes:
    document = {"schema": session._LOCAL_FTS_QUARANTINE_SCHEMA,
                "quarantined_task_ids": tasks, "quarantined_event_refs": refs}
    document.update(extra)
    return json.dumps(document, separators=(",", ":")).encode("utf-8")


class _Fixture:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.log = tmp_path / "synthetic-events.jsonl"
        offsets, chunks, position = [], [], 0
        for event in _EVENTS:
            raw = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            offsets.append(position)
            chunks.append(raw)
            position += len(raw)
        self.log.write_bytes(b"".join(chunks))
        self.offsets = offsets
        document = {
            "schema": direct.SCHEMA_CONTENT_POLICY_V3,
            "lanes": sorted(direct.BUILDER_SOURCE_ALLOWLIST),
            "types": sorted(direct.ALLOWED_EVENT_TYPES),
            "task_scope": direct.CONTENT_POLICY_V3_TASK_SCOPE,
            "removed_source_refs": [direct.canonical_event_sha256(_EVENTS[_REMOVED_INDEX])],
            "max_message_chars": direct.MAX_MESSAGE_CHARS,
            "max_chunk_chars": direct.CONTENT_POLICY_V3_MAX_CHUNK_CHARS,
        }
        self.policy_raw = json.dumps(document, separators=(",", ":")).encode("utf-8")
        self.policy_file = tmp_path / "content-policy-v3.json"
        self.policy_file.write_bytes(self.policy_raw)
        self.quarantine_tasks = [_Q_TASK]
        self.quarantine_refs = [direct.canonical_event_sha256(_EVENTS[_Q_REF_INDEX])]
        self.quarantine_raw = _quarantine_doc(self.quarantine_tasks, self.quarantine_refs)
        self.quarantine_file = tmp_path / "quarantine.json"
        self.quarantine_file.write_bytes(self.quarantine_raw)
        self.empty_quarantine_raw = _quarantine_doc([], [])
        self.empty_quarantine_file = tmp_path / "quarantine-explicit-empty.json"
        self.empty_quarantine_file.write_bytes(self.empty_quarantine_raw)
        self.policy = self.policy_with()
        self.quarantine_policy = self.policy_with(self.quarantine_tasks, self.quarantine_refs)
        fleet = {
            "lanes": [{"agent": lane, "agent_uuid": _UUIDS[lane]}
                      for lane in session.lane_reader.LANES if lane != "codex-tools-1"],
            "tools_supervisor": {"agent": "codex-tools-1", "agent_uuid": _UUIDS["codex-tools-1"]},
        }
        self.fleet_raw = json.dumps(fleet, separators=(",", ":")).encode("utf-8")
        self.fleet_file = tmp_path / "fleet.json"
        self.fleet_file.write_bytes(self.fleet_raw)
        self.worker_raw = _worker_doc()
        self.worker_file = tmp_path / "worker-lanes.json"
        self.worker_file.write_bytes(self.worker_raw)
        self.anchor = direct.compute_source_anchor(
            self.log, source_identity="syn-cli-id", generation="syn-cli-gen")
        self.index_dir = tmp_path / "index"
        self.index_dir.mkdir()

    def policy_with(self, tasks: list = (), refs: list = ()) -> direct.FilteredDirectPolicy:
        """The policy exactly as the entry builds it from the pinned files."""
        return direct.filtered_direct_policy_from_content_v3(
            self.policy_raw,
            reader_permissions=dict(direct.build_default_five_builder_policy().reader_permissions),
            quarantined_task_ids=list(tasks), quarantined_event_refs=list(refs))

    def other_file(self, name: str, raw: bytes) -> dict[str, str]:
        """Write another synthetic file and return its path and digest."""
        path = self.tmp_path / name
        path.write_bytes(raw)
        return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}

    def argv(self, query: str, *, mode: str = "direct", workers: bool = False,
             quarantine: bool = False, **overrides: str) -> list[str]:
        """Every call pins a quarantine file: the explicit empty one unless quarantine is True."""
        quarantine_file = self.quarantine_file if quarantine else self.empty_quarantine_file
        quarantine_raw = self.quarantine_raw if quarantine else self.empty_quarantine_raw
        values = {
            "--mode": mode,
            "--source": str(self.log),
            "--source-identity": self.anchor.source_identity,
            "--generation": self.anchor.generation,
            "--boundary-offset": str(self.anchor.boundary_offset),
            "--boundary-sha256": self.anchor.boundary_sha256,
            "--content-policy": str(self.policy_file),
            "--content-policy-sha256": hashlib.sha256(self.policy_raw).hexdigest(),
            "--fleet": str(self.fleet_file),
            "--fleet-sha256": hashlib.sha256(self.fleet_raw).hexdigest(),
            "--reader-scope": "builders_shared",
            "--reference-time-utc": _REF_TIME,
            "--query": query,
            "--quarantine": str(quarantine_file),
            "--quarantine-sha256": hashlib.sha256(quarantine_raw).hexdigest(),
        }
        if mode == "fts":
            values["--index-dir"] = str(self.index_dir)
        if workers:
            values["--worker-lanes"] = str(self.worker_file)
            values["--worker-lanes-sha256"] = hashlib.sha256(self.worker_raw).hexdigest()
        values.update(overrides)
        argv = [_FLAG]
        for key, value in values.items():
            argv += [key, value]
        return argv

    def fingerprints(self) -> dict[str, str]:
        files = [self.log, self.policy_file, self.fleet_file, self.worker_file, self.quarantine_file,
                 self.empty_quarantine_file,
                 *sorted(self.index_dir.iterdir())]
        return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}


@pytest.fixture()
def fx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Fixture:
    monkeypatch.setenv("WD_MIND_READ_ENABLED", "1")
    monkeypatch.setenv(session._LOCAL_FTS_ENABLE_ENV, "1")
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", _LANE)
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", _UUID)
    return _Fixture(tmp_path)


def _become(monkeypatch: pytest.MonkeyPatch, lane: str, uuid: str | None = None) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", lane)
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", _UUIDS[lane] if uuid is None else uuid)


def _run(capsys: pytest.CaptureFixture, argv: list[str]) -> tuple[int, str, str]:
    code = session.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _answer(capsys: pytest.CaptureFixture, argv: list[str]) -> dict:
    code, out, err = _run(capsys, argv)
    assert code == 0 and err == "", err
    shown = json.loads(out)
    assert set(shown) == set(session._LOCAL_FTS_RESULT_KEYS)
    assert shown["authority"] == "none" and shown["raw_fallback_used"] is False
    assert shown["rco_clearance_inferred"] is False and shown["rco_events_excluded_by_policy"] is True
    assert _SECRET not in out
    return shown


def _offsets(shown: dict) -> list[int]:
    return [hit["source_offset"] for hit in shown["results"]]


def _without(argv: list[str], *names: str) -> list[str]:
    """The argument list with the named options and their values taken out."""
    kept = [argv[0]]
    for key, value in zip(argv[1::2], argv[2::2]):
        if key not in names:
            kept += [key, value]
    assert len(kept) == len(argv) - 2 * len(names)
    return kept


def _refused(capsys: pytest.CaptureFixture, argv: list[str], reason: str | None = None) -> dict:
    code, out, err = _run(capsys, argv)
    assert code == 2 and out == ""
    shown = json.loads(err)
    assert shown["error"] == "mind_local_fts_refused" and shown["authority"] == "none"
    assert set(shown) <= {"error", "reason", "authority"}
    if reason is not None:
        assert shown.get("reason") == reason
    return shown


def test_direct_mode_returns_offsets_only_with_no_authority(fx: _Fixture, capsys) -> None:
    before = fx.fingerprints()
    code, out, err = _run(capsys, fx.argv(_ALPHA))
    assert code == 0 and err == ""
    shown = json.loads(out)
    assert set(shown) == set(session._LOCAL_FTS_RESULT_KEYS)
    assert shown["authority"] == "none" and shown["sender_authentication"] == "UNKNOWN"
    assert shown["raw_fallback_used"] is False and shown["rco_clearance_inferred"] is False
    assert shown["mode"] == "filtered_direct" and shown["status"] == "FOUND"
    assert shown["reader_lane"] == _LANE
    assert _offsets(shown) == [fx.offsets[0]]
    assert "jatkuvuustarkistin" not in out and "Lead wrote" not in out
    assert fx.fingerprints() == before


def test_fts_mode_reads_an_existing_index_and_agrees_with_direct(fx: _Fixture, capsys) -> None:
    built = fts.build_fresh_screened(
        fx.index_dir, source_path=fx.log, anchor=fx.anchor, policy=fx.policy,
        reference_time_utc=_REF_TIME)
    assert built.parent == fx.index_dir
    before = fx.fingerprints()
    for query in (_ALPHA, "tarkistussummavirhe_beta"):
        code_d, out_d, err_d = _run(capsys, fx.argv(query))
        code_f, out_f, err_f = _run(capsys, fx.argv(query, mode="fts"))
        assert (code_d, err_d, code_f, err_f) == (0, "", 0, "")
        shown_d, shown_f = json.loads(out_d), json.loads(out_f)
        assert shown_f["mode"] == "verified_candidates" and shown_f["status"] == "FOUND"
        assert _offsets(shown_f) == _offsets(shown_d)
        assert shown_f["policy_sha256"] == shown_d["policy_sha256"] == fx.policy.policy_sha256()
    assert fx.fingerprints() == before


def test_fts_mode_never_builds_and_never_falls_back_to_direct(fx: _Fixture, capsys) -> None:
    _refused(capsys, fx.argv(_ALPHA, mode="fts"))
    assert list(fx.index_dir.iterdir()) == []
    # The same question is answerable by the direct mode, so the refusal above is not a fallback.
    code, out, _ = _run(capsys, fx.argv(_ALPHA))
    assert code == 0 and json.loads(out)["status"] == "FOUND"


@pytest.mark.parametrize("mode", ["direct", "fts"])
def test_source_exclusion_deletion_age_and_secret_checks_are_kept(fx: _Fixture, capsys, mode: str) -> None:
    if mode == "fts":
        fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                                 policy=fx.policy, reference_time_utc=_REF_TIME)
    for token in _EXCLUDED_TOKENS:
        code, out, err = _run(capsys, fx.argv(token, mode=mode))
        assert code == 0 and err == "", token
        shown = json.loads(out)
        assert shown["status"] == "NOT_FOUND" and shown["results"] == [], token
        assert _SECRET not in out


def test_default_off_without_both_environment_switches(fx: _Fixture, capsys, monkeypatch) -> None:
    monkeypatch.delenv(session._LOCAL_FTS_ENABLE_ENV)
    _refused(capsys, fx.argv(_ALPHA), "local_fts_not_enabled")
    monkeypatch.setenv(session._LOCAL_FTS_ENABLE_ENV, "1")
    monkeypatch.setenv("WD_MIND_READ_ENABLED", "0")
    _refused(capsys, fx.argv(_ALPHA), "local_fts_not_enabled")


def test_session_identity_is_checked_against_the_pinned_roster(fx: _Fixture, capsys, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", "00000000-0000-4000-8000-000000000bad")
    _refused(capsys, fx.argv(_ALPHA), "session_identity_unmatched")
    monkeypatch.setenv("AGENT_BRIDGE_AGENT_UUID", _UUID)
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", "external-bot")
    _refused(capsys, fx.argv(_ALPHA), "session_identity_unmatched")
    monkeypatch.setenv("AGENT_BRIDGE_AGENT", _LANE)
    _refused(capsys, fx.argv(_ALPHA, **{"--fleet-sha256": "0" * 64}), "session_identity_unmatched")


def test_pins_anchor_scope_and_live_log_name_fail_closed(fx: _Fixture, capsys, tmp_path: Path) -> None:
    _refused(capsys, fx.argv(_ALPHA, **{"--content-policy-sha256": "0" * 64}), "content_policy_pin")
    _refused(capsys, fx.argv(_ALPHA, **{"--boundary-sha256": "0" * 64}))
    _refused(capsys, fx.argv(_ALPHA, **{"--boundary-offset": str(fx.anchor.boundary_offset - 1)}))
    _refused(capsys, fx.argv(_ALPHA, **{"--reader-scope": "everything"}), "reader_scope_invalid")
    _refused(capsys, fx.argv(_ALPHA, **{"--reference-time-utc": "yesterday"}), "reference_time_invalid")
    live = tmp_path / ".agent-bridge" / "shared"
    live.mkdir(parents=True)
    live_log = live / "events.jsonl"
    live_log.write_bytes(fx.log.read_bytes())
    _refused(capsys, fx.argv(_ALPHA, **{"--source": str(live_log)}), "live_log_forbidden")


def test_only_the_exact_canonical_argument_list_is_accepted(fx: _Fixture, capsys) -> None:
    good = fx.argv(_ALPHA)
    bad_lists = [
        good[1:] + [good[0]],                       # flag not first
        good + ["--query", "again"],                # duplicate option
        good + ["--unknown", "value"],              # unknown option
        good[:-2],                                  # required option missing
        good + ["--index-dir", str(fx.index_dir)],  # index directory given to direct mode
        [item.replace("--mode", "--mo") for item in good],
        good[:-1] + ["-leading-dash"],
        good + ["stray"],
        fx.argv(_ALPHA, **{"--mode": "raw"}),
        fx.argv(_ALPHA, **{"--boundary-offset": "-1"}),
        fx.argv(_ALPHA, **{"--boundary-offset": "1e3"}),
        fx.argv(_ALPHA, **{"--worker-lanes": str(fx.worker_file)}),          # half of a pair
        fx.argv(_ALPHA, **{"--worker-lanes-sha256": "0" * 64}),
        _without(good, "--quarantine"),                                     # half of the required pair
        _without(good, "--quarantine-sha256"),
        _without(good, "--quarantine", "--quarantine-sha256"),              # the pair left out
    ]
    for argv in bad_lists:
        _refused(capsys, argv, "local_fts_args")


def test_other_entries_and_the_default_path_are_not_taken_over(capsys, monkeypatch) -> None:
    monkeypatch.delenv(session._LOCAL_FTS_ENABLE_ENV, raising=False)
    code = session.main(["--alert-passive-display"])
    captured = capsys.readouterr()
    assert code == 2 and json.loads(captured.err)["error"] == "alert_display_refused"
    with pytest.raises(SystemExit):
        session.main([])  # the default parser still asks for its own required arguments
    capsys.readouterr()
    source = (ROOT / "tools" / "wd_bridge_mind_session.py").read_text(encoding="utf-8")
    assert source.count("_local_fts_cli_entry(") == 2  # one definition, one dispatch
    assert source.count("if _LOCAL_FTS_FLAG in argv:") == 1
    entry = source[source.index("def _local_fts_cli_entry("):source.index("def main(")]
    for forbidden in ("build_fresh_screened", "build_screened", "withdraw(", "purge(", "synthetic_only",
                      "subprocess", "events.jsonl", "datetime.now"):
        assert forbidden not in entry, forbidden


# --------------------------------------------------------------- five builders, worker pin


def test_all_five_builders_read_with_the_pinned_worker_lanes_file(fx: _Fixture, capsys, monkeypatch) -> None:
    before = fx.fingerprints()
    for lane in (*_CORE_BUILDERS, *_WORKERS):
        _become(monkeypatch, lane)
        shown = _answer(capsys, fx.argv(_ALPHA, workers=True))
        assert shown["reader_lane"] == lane and shown["status"] == "FOUND", lane
        assert _offsets(shown) == [fx.offsets[0]], lane
    # The three core builders do not need the worker file; the answer is the same without it.
    for lane in _CORE_BUILDERS:
        _become(monkeypatch, lane)
        shown = _answer(capsys, fx.argv(_ALPHA))
        assert shown["reader_lane"] == lane and _offsets(shown) == [fx.offsets[0]], lane
    assert fx.fingerprints() == before


def test_own_scope_of_a_worker_reader_returns_only_its_own_rows(fx: _Fixture, capsys, monkeypatch) -> None:
    _become(monkeypatch, "gemini-build-1")
    own = _answer(capsys, fx.argv("canary_quarantined_ref_iota", workers=True, **{"--reader-scope": "own"}))
    assert own["reader_scope"] == "own" and _offsets(own) == [fx.offsets[_Q_REF_INDEX]]
    other = _answer(capsys, fx.argv(_ALPHA, workers=True, **{"--reader-scope": "own"}))
    assert other["status"] != "FOUND" and other["results"] == []


@pytest.mark.parametrize("worker", _WORKERS)
def test_worker_readers_are_refused_without_a_valid_worker_pin(fx: _Fixture, capsys, monkeypatch,
                                                              worker: str) -> None:
    _become(monkeypatch, worker)
    unmatched = "session_identity_unmatched"
    _refused(capsys, fx.argv(_ALPHA), unmatched)  # no worker file: the roster is the core five only
    _refused(capsys, fx.argv(_ALPHA, workers=True, **{"--worker-lanes-sha256": "0" * 64}), unmatched)
    _refused(capsys, fx.argv(_ALPHA, workers=True, **{"--worker-lanes-sha256": "not-a-digest"}), unmatched)
    variants = {
        "disabled": _worker_doc(enabled=False),
        "no-mind-read": _worker_doc(capabilities=("other_capability",)),
        "one-lane": json.dumps({"schema": "wd.worker-lanes.v1", "enabled": True, "lanes": [
            {"agent": worker, "agent_uuid": _UUIDS[worker], "role": "worker",
             "capabilities": ["mind_read"]}]}).encode("utf-8"),
        "wrong-schema": _worker_doc().replace(b"wd.worker-lanes.v1", b"wd.worker-lanes.v0"),
        "shared-uuid": _worker_doc(uuids={**_UUIDS, "gemini-build-1": _UUIDS["fable-5"]}),
    }
    for name, raw in variants.items():
        other = fx.other_file("workers-%s.json" % name, raw)
        _refused(capsys, fx.argv(_ALPHA, **{"--worker-lanes": other["path"],
                                            "--worker-lanes-sha256": other["sha256"]}), unmatched)
    # A valid file, but the session presents another identity than the file pins for this lane.
    _become(monkeypatch, worker, "00000000-0000-4000-8000-000000000bad")
    _refused(capsys, fx.argv(_ALPHA, workers=True), unmatched)
    _become(monkeypatch, worker, _UUIDS["fable-5"])
    _refused(capsys, fx.argv(_ALPHA, workers=True), unmatched)


def test_a_bad_worker_pin_is_not_skipped_for_a_core_builder(fx: _Fixture, capsys) -> None:
    _refused(capsys, fx.argv(_ALPHA, workers=True, **{"--worker-lanes-sha256": "0" * 64}),
             "session_identity_unmatched")
    other = fx.other_file("workers-broken.json", b"{not json")
    _refused(capsys, fx.argv(_ALPHA, **{"--worker-lanes": other["path"],
                                        "--worker-lanes-sha256": other["sha256"]}),
             "session_identity_unmatched")


# --------------------------------------------------------------- pinned quarantine set


def test_pinned_quarantine_set_only_adds_exclusions_in_direct_mode(fx: _Fixture, capsys) -> None:
    before = fx.fingerprints()
    task_token, ref_token = "canary_quarantined_task_theta", "canary_quarantined_ref_iota"
    # The explicit empty file gives the policy that the v3 file alone defines.
    plain_task = _answer(capsys, fx.argv(task_token))
    plain_ref = _answer(capsys, fx.argv(ref_token))
    assert _offsets(plain_task) == [fx.offsets[_Q_TASK_INDEX]]
    assert _offsets(plain_ref) == [fx.offsets[_Q_REF_INDEX]]
    assert plain_task["policy_sha256"] == fx.policy.policy_sha256()
    # With the file both rows are gone, every earlier exclusion still holds, other rows stay.
    for token in (task_token, ref_token, *_EXCLUDED_TOKENS):
        shown = _answer(capsys, fx.argv(token, quarantine=True))
        assert shown["status"] == "NOT_FOUND" and shown["results"] == [], token
        assert shown["policy_sha256"] == fx.quarantine_policy.policy_sha256()
    kept = _answer(capsys, fx.argv(_ALPHA, quarantine=True))
    assert _offsets(kept) == [fx.offsets[0]]
    assert fx.quarantine_policy.policy_sha256() != fx.policy.policy_sha256()
    # Another file with the same two empty lists is the same policy.
    empty = fx.other_file("quarantine-empty.json", _quarantine_doc([], []))
    same = _answer(capsys, fx.argv(task_token, **{"--quarantine": empty["path"],
                                                  "--quarantine-sha256": empty["sha256"]}))
    assert same["policy_sha256"] == fx.policy.policy_sha256()
    assert _offsets(same) == [fx.offsets[_Q_TASK_INDEX]]
    assert fx.fingerprints() == before


def test_fts_index_and_quarantine_set_must_match_or_the_read_is_refused(fx: _Fixture, capsys,
                                                                        monkeypatch) -> None:
    fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                             policy=fx.quarantine_policy, reference_time_utc=_REF_TIME)
    before = fx.fingerprints()
    for lane in (*_CORE_BUILDERS, *_WORKERS):
        _become(monkeypatch, lane)
        found = _answer(capsys, fx.argv(_ALPHA, mode="fts", workers=True, quarantine=True))
        assert found["mode"] == "verified_candidates" and found["reader_lane"] == lane
        assert _offsets(found) == [fx.offsets[0]], lane
        direct_found = _answer(capsys, fx.argv(_ALPHA, workers=True, quarantine=True))
        assert _offsets(direct_found) == _offsets(found)
        assert found["policy_sha256"] == direct_found["policy_sha256"] == fx.quarantine_policy.policy_sha256()
    _become(monkeypatch, _LANE)
    for token in ("canary_quarantined_task_theta", "canary_quarantined_ref_iota"):
        shown = _answer(capsys, fx.argv(token, mode="fts", quarantine=True))
        assert shown["status"] == "NOT_FOUND" and shown["results"] == [], token
    # The same index with the explicit empty set is another policy: refused, and no direct fallback.
    _refused(capsys, fx.argv(_ALPHA, mode="fts"), "index_not_ready_rebuild_required")
    other = fx.other_file("quarantine-other.json", _quarantine_doc([_Q_TASK], []))
    _refused(capsys, fx.argv(_ALPHA, mode="fts", **{"--quarantine": other["path"],
                                                   "--quarantine-sha256": other["sha256"]}),
             "index_not_ready_rebuild_required")
    assert fx.fingerprints() == before


@pytest.mark.parametrize("mode", ["direct", "fts"])
def test_leaving_out_the_quarantine_pin_refuses_in_both_modes(fx: _Fixture, capsys, mode: str) -> None:
    if mode == "fts":
        # An index that matches the explicit empty set exists, so the refusals below are not its absence.
        fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                                 policy=fx.policy, reference_time_utc=_REF_TIME)
    before = fx.fingerprints()
    good = fx.argv(_ALPHA, mode=mode)
    assert _offsets(_answer(capsys, good)) == [fx.offsets[0]]
    for names in (("--quarantine", "--quarantine-sha256"), ("--quarantine",), ("--quarantine-sha256",)):
        _refused(capsys, _without(good, *names), "local_fts_args")
    with_workers = fx.argv(_ALPHA, mode=mode, workers=True)
    _refused(capsys, _without(with_workers, "--quarantine", "--quarantine-sha256"), "local_fts_args")
    # An empty value is no pin either.
    _refused(capsys, fx.argv(_ALPHA, mode=mode, **{"--quarantine": ""}), "local_fts_args")
    _refused(capsys, fx.argv(_ALPHA, mode=mode, **{"--quarantine-sha256": ""}), "local_fts_args")
    assert fx.fingerprints() == before


def test_quarantine_file_fails_closed(fx: _Fixture, capsys) -> None:
    _refused(capsys, fx.argv(_ALPHA, quarantine=True, **{"--quarantine-sha256": "0" * 64}), "quarantine_pin")
    _refused(capsys, fx.argv(_ALPHA, quarantine=True, **{"--quarantine-sha256": "not-a-digest"}),
             "quarantine_pin")
    _refused(capsys, fx.argv(_ALPHA, quarantine=True,
                             **{"--quarantine": str(fx.tmp_path / "absent.json")}), "quarantine_pin")
    good_ref = fx.quarantine_refs[0]
    invalid = {
        "not-json": b"{not json",
        "not-object": b"[]",
        "wrong-schema": _quarantine_doc([_Q_TASK], []).replace(b"quarantine.v1", b"quarantine.v0"),
        "extra-key": _quarantine_doc([_Q_TASK], [], approved_tasks=[]),
        "missing-key": json.dumps({"schema": session._LOCAL_FTS_QUARANTINE_SCHEMA,
                                   "quarantined_task_ids": [_Q_TASK]}).encode("utf-8"),
        "tasks-not-list": _quarantine_doc(_Q_TASK, []),
        "task-not-text": _quarantine_doc([7], []),
        "ref-not-text": _quarantine_doc([], [None]),
        "duplicate-key": (b'{"schema":"' + session._LOCAL_FTS_QUARANTINE_SCHEMA.encode("ascii")
                          + b'","quarantined_task_ids":[],"quarantined_task_ids":[],'
                          + b'"quarantined_event_refs":[]}'),
        "byte-order-mark": b"\xef\xbb\xbf" + _quarantine_doc([_Q_TASK], []),
    }
    for name, raw in invalid.items():
        other = fx.other_file("quarantine-%s.json" % name, raw)
        shown = _refused(capsys, fx.argv(_ALPHA, **{"--quarantine": other["path"],
                                                    "--quarantine-sha256": other["sha256"]}),
                         "quarantine_invalid")
        assert shown["reason"] == "quarantine_invalid", name
    # Well-formed file, content the module itself refuses: its own code is shown, nothing is answered.
    by_module = {
        "duplicate-task": (_quarantine_doc([_Q_TASK, _Q_TASK], []), "policy_quarantined_tasks_duplicate"),
        "duplicate-ref": (_quarantine_doc([], [good_ref, good_ref]), "policy_quarantined_refs_duplicate"),
        "ref-not-a-digest": (_quarantine_doc([], ["abc"]), "policy_digest_ref_invalid"),
        "empty-task-id": (_quarantine_doc([""], []), "policy_string_set_invalid"),
    }
    for name, (raw, reason) in by_module.items():
        other = fx.other_file("quarantine-%s.json" % name, raw)
        _refused(capsys, fx.argv(_ALPHA, **{"--quarantine": other["path"],
                                            "--quarantine-sha256": other["sha256"]}), reason)
