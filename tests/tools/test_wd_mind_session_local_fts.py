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
_ID_TERM = "NordicCanaryPerson99"
_ID_TOKEN = "canary_private_id_kappa"
_BM_TERM = "amber_rubric_marker_99"
# One row per runtime sealed marker. Each row carries the marker only inside a
# longer or differently cased word, which the runtime's substring check drops.
_FLOOR_TOKENS = (("sealed", "canary_floor_nu"), ("gold", "canary_floor_xi"),
                 ("heldout", "canary_floor_omicron"), ("judge", "canary_floor_pi"))
_BM_TOKEN = "canary_blocked_marker_lambda"
_ALPHA = "jatkuvuustarkistin_alpha.py"
_APPROVAL_REF = "b" * 64
_APPROVAL_DESCRIPTOR = "wd-mind-identifier-policy-approval.json"
_DEPLOYED_POLICY = "wd-mind-message-policy.json"
_FIXTURE_POLICY = object()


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
    _event("codex-lead-1", f"private id row {_ID_TOKEN} mentioning {_ID_TERM}"),
    _event("fable-5", f"marker row {_BM_TOKEN} carrying {_BM_TERM}"),
    _event("codex-lead-1", "floor row canary_floor_nu kept in a Sealed envelope"),
    _event("fable-5", "floor row canary_floor_xi about the GOLDEN sample"),
    _event("codex-lead-1", "floor row canary_floor_omicron in the heldoutset folder"),
    _event("fable-5", "floor row canary_floor_pi was prejudged early"),
)
_REMOVED_INDEX = 5
_Q_TASK_INDEX = 7
_Q_REF_INDEX = 8
_ID_ROW_INDEX = 9
_BM_ROW_INDEX = 10
_FLOOR_ROW_INDEX = 11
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


def _identifier_doc(terms: list, *, schema: str | None = None, **extra: object) -> bytes:
    chosen = schema if schema is not None else (
        session._LOCAL_FTS_IDENTIFIER_SCHEMA_V1 if terms else session._LOCAL_FTS_IDENTIFIER_SCHEMA_V2
    )
    document = {"schema": chosen, "identifiers": terms}
    document.update(extra)
    return json.dumps(document, separators=(",", ":")).encode("utf-8")


def _blocked_markers_doc(markers: list, **extra: object) -> bytes:
    document = {"schema": session._LOCAL_FTS_BLOCKED_MARKERS_SCHEMA,
                "extra_blocked_markers": markers}
    document.update(extra)
    return json.dumps(document, separators=(",", ":")).encode("utf-8")


def _approval_bundle(root: Path, policy_sha256: str, reference: str,
                     message_policy: bytes | None = None) -> dict[str, str]:
    """A synthetic bundle: the approval descriptor, the deployed message policy and a manifest that pins both.

    ``message_policy=None`` builds a bundle that deploys no message policy.
    The manifest records that digest in uppercase, as the installer does.
    """
    root.mkdir()
    descriptor = json.dumps({"approval_reference_sha256": reference,
                             "identifier_policy_sha256": policy_sha256,
                             "schema": "wd.mind-identifier-policy-approval.v1"},
                            separators=(",", ":")).encode("utf-8")
    (root / _APPROVAL_DESCRIPTOR).write_bytes(descriptor)
    files = {_APPROVAL_DESCRIPTOR: hashlib.sha256(descriptor).hexdigest()}
    if message_policy is not None:
        (root / _DEPLOYED_POLICY).write_bytes(message_policy)
        files[_DEPLOYED_POLICY] = hashlib.sha256(message_policy).hexdigest().upper()
    manifest = json.dumps({"schema_version": 1, "files": files},
                          separators=(",", ":")).encode("utf-8")
    (root / "deployment-manifest.json").write_bytes(manifest)
    return {"--bundle-root": str(root),
            "--bundle-manifest-sha256": hashlib.sha256(manifest).hexdigest(),
            "--approval-reference-sha256": reference}


class _Fixture:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self._approvals: dict[str, dict[str, str]] = {}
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
        self.identifier_terms = [_ID_TERM]
        self.identifier_raw = _identifier_doc(self.identifier_terms)
        self.identifier_file = tmp_path / "identifier-terms.json"
        self.identifier_file.write_bytes(self.identifier_raw)
        self.empty_identifier_raw = _identifier_doc([])
        self.empty_identifier_file = tmp_path / "identifier-terms-explicit-empty.json"
        self.empty_identifier_file.write_bytes(self.empty_identifier_raw)
        self.blocked_markers = [_BM_TERM]
        self.blocked_markers_raw = _blocked_markers_doc(self.blocked_markers)
        self.blocked_markers_file = tmp_path / "blocked-markers.json"
        self.blocked_markers_file.write_bytes(self.blocked_markers_raw)
        self.empty_blocked_markers_raw = _blocked_markers_doc([])
        self.empty_blocked_markers_file = tmp_path / "blocked-markers-explicit-empty.json"
        self.empty_blocked_markers_file.write_bytes(self.empty_blocked_markers_raw)
        self.policy = self.policy_with()
        self.quarantine_policy = self.policy_with(self.quarantine_tasks, self.quarantine_refs)
        self.identifier_policy = self.policy_with(identifier_terms=[_ID_TERM.casefold()])
        self.blocked_markers_policy = self.policy_with(extra_blocked_markers=self.blocked_markers)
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

    def policy_with(self, tasks: list = (), refs: list = (),
                    identifier_terms: list = (),
                    extra_blocked_markers: list = (), floor: bool = True) -> direct.FilteredDirectPolicy:
        """The policy exactly as the entry builds it from the pinned files.

        The entry always adds the four runtime sealed markers; ``floor=False``
        builds the policy without them, which only the comparison tests use.
        """
        markers = list(extra_blocked_markers)
        if floor:
            markers += [marker for marker in session._LOCAL_FTS_RUNTIME_SEALED_MARKERS
                        if marker not in markers]
        return direct.filtered_direct_policy_from_content_v3(
            self.policy_raw,
            reader_permissions=dict(direct.build_default_five_builder_policy().reader_permissions),
            quarantined_task_ids=list(tasks), quarantined_event_refs=list(refs),
            identifier_terms=list(identifier_terms),
            extra_blocked_markers=markers)

    def approval(self, policy_sha256: str, reference: str = _APPROVAL_REF,
                 message_policy: object = _FIXTURE_POLICY) -> dict[str, str]:
        """The three approval pins of a synthetic bundle whose descriptor names this digest.

        The bundle deploys this fixture's content policy unless ``message_policy``
        gives other bytes, or ``None`` for a bundle that deploys none.
        """
        deployed = self.policy_raw if message_policy is _FIXTURE_POLICY else message_policy
        key = policy_sha256 + ":" + reference + ":" + (
            "none" if deployed is None else hashlib.sha256(deployed).hexdigest())
        if key not in self._approvals:
            self._approvals[key] = _approval_bundle(
                self.tmp_path / ("approval-bundle-%d" % len(self._approvals)), policy_sha256, reference,
                deployed)
        return dict(self._approvals[key])

    def other_file(self, name: str, raw: bytes) -> dict[str, str]:
        """Write another synthetic file and return its path and digest."""
        path = self.tmp_path / name
        path.write_bytes(raw)
        return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}

    def argv(self, query: str, *, mode: str = "direct", workers: bool = False,
             quarantine: bool = False, identifier_terms: bool = False,
             blocked_markers: bool = False,
             **overrides: str) -> list[str]:
        """Every call pins quarantine, identifier-terms, and blocked-markers files."""
        quarantine_file = self.quarantine_file if quarantine else self.empty_quarantine_file
        quarantine_raw = self.quarantine_raw if quarantine else self.empty_quarantine_raw
        id_file = self.identifier_file if identifier_terms else self.empty_identifier_file
        id_raw = self.identifier_raw if identifier_terms else self.empty_identifier_raw
        bm_file = self.blocked_markers_file if blocked_markers else self.empty_blocked_markers_file
        bm_raw = self.blocked_markers_raw if blocked_markers else self.empty_blocked_markers_raw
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
            "--identifier-terms": str(id_file),
            "--identifier-terms-sha256": hashlib.sha256(id_raw).hexdigest(),
            "--blocked-markers": str(bm_file),
            "--blocked-markers-sha256": hashlib.sha256(bm_raw).hexdigest(),
        }
        if mode == "fts":
            values["--index-dir"] = str(self.index_dir)
        if workers:
            values["--worker-lanes"] = str(self.worker_file)
            values["--worker-lanes-sha256"] = hashlib.sha256(self.worker_raw).hexdigest()
        values.update(overrides)
        # Unless a test pins them itself, the approval pins come from a synthetic
        # bundle whose descriptor names exactly the identifier digest of this call.
        stated = values.get("--identifier-terms-sha256", "").lower()
        approved = stated if len(stated) == 64 and all(ch in "0123456789abcdef" for ch in stated) else "a" * 64
        for key, value in self.approval(approved).items():
            values.setdefault(key, value)
        argv = [_FLAG]
        for key, value in values.items():
            argv += [key, value]
        return argv

    def fingerprints(self) -> dict[str, str]:
        files = [self.log, self.policy_file, self.fleet_file, self.worker_file, self.quarantine_file,
                 self.empty_quarantine_file, self.identifier_file, self.empty_identifier_file,
                 self.blocked_markers_file, self.empty_blocked_markers_file,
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
        _without(good, "--identifier-terms"),                               # half of required id-terms pair
        _without(good, "--identifier-terms-sha256"),
        _without(good, "--identifier-terms", "--identifier-terms-sha256"),  # id-terms pair left out
        _without(good, "--blocked-markers"),                                # half of required blocked-markers pair
        _without(good, "--blocked-markers-sha256"),
        _without(good, "--blocked-markers", "--blocked-markers-sha256"),    # blocked-markers pair left out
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


# --------------------------------------------------------------- pinned private identifier terms


def test_pinned_identifier_terms_screen_private_rows_in_direct_mode(fx: _Fixture, capsys) -> None:
    before = fx.fingerprints()
    # With explicit empty identifier terms, the private-identifier row is not caught by other filters.
    plain = _answer(capsys, fx.argv(_ID_TOKEN))
    assert _offsets(plain) == [fx.offsets[_ID_ROW_INDEX]]
    assert plain["policy_sha256"] == fx.policy.policy_sha256()
    # With the pinned identifier-terms file, the private row is screened out while clean rows remain.
    for token in (_ID_TOKEN, *_EXCLUDED_TOKENS):
        code, out, err = _run(capsys, fx.argv(token, identifier_terms=True))
        assert code == 0 and err == "", token
        shown = json.loads(out)
        assert shown["status"] == "NOT_FOUND" and shown["results"] == [], token
        assert shown["policy_sha256"] == fx.identifier_policy.policy_sha256()
        assert _ID_TERM not in out and _ID_TERM.lower() not in out.lower()
    # Case-insensitive matching: lowercase term still screens mixed-case identifier in the row.
    lower = fx.other_file("id-lower.json", _identifier_doc([_ID_TERM.lower()]))
    shown_lower = _answer(capsys, fx.argv(_ID_TOKEN, **{"--identifier-terms": lower["path"],
                                                        "--identifier-terms-sha256": lower["sha256"]}))
    assert shown_lower["status"] == "NOT_FOUND" and shown_lower["results"] == []
    assert shown_lower["policy_sha256"] == fx.identifier_policy.policy_sha256()
    kept = _answer(capsys, fx.argv(_ALPHA, identifier_terms=True))
    assert _offsets(kept) == [fx.offsets[0]]
    assert fx.identifier_policy.policy_sha256() != fx.policy.policy_sha256()
    assert fx.fingerprints() == before


def test_fts_index_and_identifier_terms_must_match_or_refuse(fx: _Fixture, capsys, monkeypatch) -> None:
    fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                             policy=fx.identifier_policy, reference_time_utc=_REF_TIME)
    before = fx.fingerprints()
    for lane in (*_CORE_BUILDERS, *_WORKERS):
        _become(monkeypatch, lane)
        found = _answer(capsys, fx.argv(_ALPHA, mode="fts", workers=True, identifier_terms=True))
        assert found["mode"] == "verified_candidates" and found["reader_lane"] == lane
        assert _offsets(found) == [fx.offsets[0]], lane
        assert found["policy_sha256"] == fx.identifier_policy.policy_sha256()
    _become(monkeypatch, _LANE)
    hidden = _answer(capsys, fx.argv(_ID_TOKEN, mode="fts", identifier_terms=True))
    assert hidden["status"] == "NOT_FOUND" and hidden["results"] == []
    # Querying the identifier-protected index with explicit empty or a different term list refuses (no fallback).
    _refused(capsys, fx.argv(_ALPHA, mode="fts"), "index_not_ready_rebuild_required")
    other = fx.other_file("id-other.json", _identifier_doc(["DifferentCanaryPerson42"]))
    _refused(capsys, fx.argv(_ALPHA, mode="fts", **{"--identifier-terms": other["path"],
                                                    "--identifier-terms-sha256": other["sha256"]}),
             "index_not_ready_rebuild_required")
    assert fx.fingerprints() == before


@pytest.mark.parametrize("mode", ["direct", "fts"])
def test_leaving_out_identifier_terms_pin_refuses_in_both_modes(fx: _Fixture, capsys, mode: str) -> None:
    if mode == "fts":
        fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                                 policy=fx.policy, reference_time_utc=_REF_TIME)
    before = fx.fingerprints()
    good = fx.argv(_ALPHA, mode=mode)
    assert _offsets(_answer(capsys, good)) == [fx.offsets[0]]
    for names in (("--identifier-terms", "--identifier-terms-sha256"),
                  ("--identifier-terms",), ("--identifier-terms-sha256",)):
        _refused(capsys, _without(good, *names), "local_fts_args")
    _refused(capsys, fx.argv(_ALPHA, mode=mode, **{"--identifier-terms": ""}), "local_fts_args")
    _refused(capsys, fx.argv(_ALPHA, mode=mode, **{"--identifier-terms-sha256": ""}), "local_fts_args")
    assert fx.fingerprints() == before


def test_identifier_terms_file_fails_closed_without_leaking_terms(fx: _Fixture, capsys) -> None:
    _refused(capsys, fx.argv(_ALPHA, identifier_terms=True, **{"--identifier-terms-sha256": "0" * 64}),
             "identifier_terms_pin")
    _refused(capsys, fx.argv(_ALPHA, identifier_terms=True, **{"--identifier-terms-sha256": "not-a-digest"}),
             "identifier_terms_pin")
    _refused(capsys, fx.argv(_ALPHA, identifier_terms=True,
                             **{"--identifier-terms": str(fx.tmp_path / "absent-id.json")}),
             "identifier_terms_pin")
    oversized_raw = _identifier_doc([f"id_term_{i:05d}" for i in range(6000)])
    assert len(oversized_raw) > session._LOCAL_FTS_IDENTIFIER_LIMIT
    oversized = fx.other_file("id-oversized.json", oversized_raw)
    _refused(capsys, fx.argv(_ALPHA, **{"--identifier-terms": oversized["path"],
                                        "--identifier-terms-sha256": oversized["sha256"]}),
             "identifier_terms_pin")
    # Cf format characters in policy terms are stripped to match runtime normalization.
    cf_term = fx.other_file("id-cf.json", _identifier_doc(["Nordic\u200bCanaryPerson99"]))
    shown_cf = _answer(capsys, fx.argv(_ID_TOKEN, **{"--identifier-terms": cf_term["path"],
                                                     "--identifier-terms-sha256": cf_term["sha256"]}))
    assert shown_cf["status"] == "NOT_FOUND" and shown_cf["results"] == []
    assert shown_cf["policy_sha256"] == fx.identifier_policy.policy_sha256()
    invalid = {
        "not-json": b"{not json",
        "not-object": b"[]",
        "wrong-schema": _identifier_doc([_ID_TERM], schema="wd.mind-identifier-policy.v0"),
        "v1-empty": _identifier_doc([], schema=session._LOCAL_FTS_IDENTIFIER_SCHEMA_V1),
        "v2-non-empty": _identifier_doc([_ID_TERM], schema=session._LOCAL_FTS_IDENTIFIER_SCHEMA_V2),
        "extra-key": _identifier_doc([_ID_TERM], approved=[]),
        "missing-key": json.dumps({"schema": session._LOCAL_FTS_IDENTIFIER_SCHEMA_V1}).encode("utf-8"),
        "terms-not-list": _identifier_doc(_ID_TERM, schema=session._LOCAL_FTS_IDENTIFIER_SCHEMA_V1),
        "term-not-text": _identifier_doc([7], schema=session._LOCAL_FTS_IDENTIFIER_SCHEMA_V1),
        "duplicate-key": (b'{"schema":"' + session._LOCAL_FTS_IDENTIFIER_SCHEMA_V2.encode("ascii")
                          + b'","identifiers":[],"identifiers":[]}'),
        "byte-order-mark": b"\xef\xbb\xbf" + _identifier_doc([_ID_TERM]),
        "too-short-term": _identifier_doc(["ab"]),
        "empty-term": _identifier_doc([""]),
        "spaces-term": _identifier_doc(["   "]),
        "too-long-term": _identifier_doc(["x" * 129]),
        "too-many-terms": _identifier_doc([f"term_{i:03d}" for i in range(257)]),
        "control-char": _identifier_doc([f"{_ID_TERM}\x07"]),
        "exact-duplicate": _identifier_doc([_ID_TERM, _ID_TERM]),
        "case-duplicate": _identifier_doc([_ID_TERM, _ID_TERM.lower()]),
        "cf-duplicate": _identifier_doc([_ID_TERM, "Nordic\u200bCanaryPerson99"]),
        "whitespace-duplicate": _identifier_doc(["Nordic Canary", "Nordic   Canary"]),
    }
    for name, raw in invalid.items():
        other = fx.other_file("id-%s.json" % name, raw)
        code, out, err = _run(capsys, fx.argv(_ALPHA, **{"--identifier-terms": other["path"],
                                                         "--identifier-terms-sha256": other["sha256"]}))
        assert code == 2 and out == "" and _ID_TERM not in err, name
        assert json.loads(err).get("reason") == "identifier_terms_invalid", name


# --------------------------------------------------------------- pinned extra blocked markers


def test_pinned_blocked_markers_screen_rows_and_support_runtime_sealed_parity(fx: _Fixture, capsys) -> None:
    before = fx.fingerprints()
    # With explicit empty blocked markers, the custom marker row is not screened out.
    plain = _answer(capsys, fx.argv(_BM_TOKEN))
    assert _offsets(plain) == [fx.offsets[_BM_ROW_INDEX]]
    assert plain["policy_sha256"] == fx.policy.policy_sha256()
    # With custom blocked marker pinned, the row is screened out while clean rows remain.
    shown = _answer(capsys, fx.argv(_BM_TOKEN, blocked_markers=True))
    assert shown["status"] == "NOT_FOUND" and shown["results"] == []
    assert shown["policy_sha256"] == fx.blocked_markers_policy.policy_sha256()
    assert fx.blocked_markers_policy.policy_sha256() != fx.policy.policy_sha256()
    assert _offsets(_answer(capsys, fx.argv(_ALPHA, blocked_markers=True))) == [fx.offsets[0]]
    # A file that lists the four runtime markers itself adds nothing: the same policy as the empty file.
    sealed = fx.other_file("bm-runtime-sealed.json",
                           _blocked_markers_doc(list(session._LOCAL_FTS_RUNTIME_SEALED_MARKERS)))
    sealed_res = _answer(capsys, fx.argv(_BM_TOKEN, **{"--blocked-markers": sealed["path"],
                                                       "--blocked-markers-sha256": sealed["sha256"]}))
    assert _offsets(sealed_res) == [fx.offsets[_BM_ROW_INDEX]]
    assert sealed_res["policy_sha256"] == fx.policy.policy_sha256()
    assert fx.fingerprints() == before


def test_fts_index_and_blocked_markers_must_match_or_refuse(fx: _Fixture, capsys, monkeypatch) -> None:
    fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                             policy=fx.blocked_markers_policy, reference_time_utc=_REF_TIME)
    before = fx.fingerprints()
    for lane in (*_CORE_BUILDERS, *_WORKERS):
        _become(monkeypatch, lane)
        found = _answer(capsys, fx.argv(_ALPHA, mode="fts", workers=True, blocked_markers=True))
        assert found["mode"] == "verified_candidates" and found["reader_lane"] == lane
        assert _offsets(found) == [fx.offsets[0]], lane
        assert found["policy_sha256"] == fx.blocked_markers_policy.policy_sha256()
    _become(monkeypatch, _LANE)
    hidden = _answer(capsys, fx.argv(_BM_TOKEN, mode="fts", blocked_markers=True))
    assert hidden["status"] == "NOT_FOUND" and hidden["results"] == []
    # Querying the blocked-marker index with explicit empty or different markers refuses (no fallback).
    _refused(capsys, fx.argv(_ALPHA, mode="fts"), "index_not_ready_rebuild_required")
    other = fx.other_file("bm-other.json", _blocked_markers_doc(["other_study_marker"]))
    _refused(capsys, fx.argv(_ALPHA, mode="fts", **{"--blocked-markers": other["path"],
                                                    "--blocked-markers-sha256": other["sha256"]}),
             "index_not_ready_rebuild_required")
    assert fx.fingerprints() == before


@pytest.mark.parametrize("mode", ["direct", "fts"])
def test_leaving_out_blocked_markers_pin_refuses_in_both_modes(fx: _Fixture, capsys, mode: str) -> None:
    if mode == "fts":
        fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                                 policy=fx.policy, reference_time_utc=_REF_TIME)
    before = fx.fingerprints()
    good = fx.argv(_ALPHA, mode=mode)
    assert _offsets(_answer(capsys, good)) == [fx.offsets[0]]
    for names in (("--blocked-markers", "--blocked-markers-sha256"),
                  ("--blocked-markers",), ("--blocked-markers-sha256",)):
        _refused(capsys, _without(good, *names), "local_fts_args")
    _refused(capsys, fx.argv(_ALPHA, mode=mode, **{"--blocked-markers": ""}), "local_fts_args")
    _refused(capsys, fx.argv(_ALPHA, mode=mode, **{"--blocked-markers-sha256": ""}), "local_fts_args")
    assert fx.fingerprints() == before


def test_blocked_markers_file_fails_closed(fx: _Fixture, capsys) -> None:
    _refused(capsys, fx.argv(_ALPHA, blocked_markers=True, **{"--blocked-markers-sha256": "0" * 64}),
             "blocked_markers_pin")
    _refused(capsys, fx.argv(_ALPHA, blocked_markers=True, **{"--blocked-markers-sha256": "not-a-digest"}),
             "blocked_markers_pin")
    _refused(capsys, fx.argv(_ALPHA, blocked_markers=True,
                             **{"--blocked-markers": str(fx.tmp_path / "absent-bm.json")}),
             "blocked_markers_pin")
    oversized_raw = _blocked_markers_doc([f"bm_term_{i:05d}" for i in range(6000)])
    assert len(oversized_raw) > session._LOCAL_FTS_BLOCKED_MARKERS_LIMIT
    oversized = fx.other_file("bm-oversized.json", oversized_raw)
    _refused(capsys, fx.argv(_ALPHA, **{"--blocked-markers": oversized["path"],
                                        "--blocked-markers-sha256": oversized["sha256"]}),
             "blocked_markers_pin")
    invalid = {
        "not-json": b"{not json",
        "not-object": b"[]",
        "wrong-schema": _blocked_markers_doc([_BM_TERM]).replace(b"blocked-markers.v1", b"blocked-markers.v0"),
        "extra-key": _blocked_markers_doc([_BM_TERM], approved=[]),
        "missing-key": json.dumps({"schema": session._LOCAL_FTS_BLOCKED_MARKERS_SCHEMA}).encode("utf-8"),
        "markers-not-list": _blocked_markers_doc(_BM_TERM),
        "marker-not-text": _blocked_markers_doc([7]),
        "duplicate-key": (b'{"schema":"' + session._LOCAL_FTS_BLOCKED_MARKERS_SCHEMA.encode("ascii")
                          + b'","extra_blocked_markers":[],"extra_blocked_markers":[]}'),
        "byte-order-mark": b"\xef\xbb\xbf" + _blocked_markers_doc([_BM_TERM]),
        "control-char": _blocked_markers_doc([f"{_BM_TERM}\x07"]),
        "case-duplicate": _blocked_markers_doc([_BM_TERM, _BM_TERM.upper()]),
    }
    for name, raw in invalid.items():
        other = fx.other_file("bm-%s.json" % name, raw)
        _refused(capsys, fx.argv(_ALPHA, **{"--blocked-markers": other["path"],
                                            "--blocked-markers-sha256": other["sha256"]}),
                 "blocked_markers_invalid")
    by_module = {
        "empty-marker": (_blocked_markers_doc([""]), "policy_string_set_invalid"),
        "spaces-marker": (_blocked_markers_doc(["   "]), "policy_string_set_invalid"),
        "too-long-marker": (_blocked_markers_doc(["x" * 257]), "policy_string_set_invalid"),
    }
    for name, (raw, reason) in by_module.items():
        other = fx.other_file("bm-%s.json" % name, raw)
        _refused(capsys, fx.argv(_ALPHA, **{"--blocked-markers": other["path"],
                                            "--blocked-markers-sha256": other["sha256"]}), reason)


# --------------------------------------------------------------------------- approval anchor


def test_identifier_file_counts_only_when_the_approval_anchor_accepts_its_digest(fx: _Fixture, capsys) -> None:
    """The mismatch this guards: a self-consistent caller file that is not the approved policy.

    The approved synthetic policy lists the private term. A caller that pins an
    explicit empty list with its own digest is consistent with itself; before
    this check nothing compared that file with the approved one.
    """
    before = fx.fingerprints()
    approved = fx.approval(hashlib.sha256(fx.identifier_raw).hexdigest())
    weaker = {"--identifier-terms": str(fx.empty_identifier_file),
              "--identifier-terms-sha256": hashlib.sha256(fx.empty_identifier_raw).hexdigest()}
    _refused(capsys, fx.argv(_ID_TOKEN, **weaker, **approved), "identifier_policy_unapproved")
    # The approved file under the same bundle keeps the private row out.
    kept_out = _answer(capsys, fx.argv(_ID_TOKEN, identifier_terms=True, **approved))
    assert kept_out["status"] == "NOT_FOUND" and kept_out["results"] == []
    assert kept_out["policy_sha256"] == fx.identifier_policy.policy_sha256()
    # The empty list is accepted only under a bundle whose descriptor names the empty list.
    stated_empty = _answer(capsys, fx.argv(_ID_TOKEN, **weaker))
    assert _offsets(stated_empty) == [fx.offsets[_ID_ROW_INDEX]]
    assert fx.fingerprints() == before


@pytest.mark.parametrize("mode", ["direct", "fts"])
def test_approval_pins_fail_closed_in_both_modes(fx: _Fixture, capsys, tmp_path: Path, mode: str) -> None:
    if mode == "fts":
        fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                                 policy=fx.policy, reference_time_utc=_REF_TIME)
    before = fx.fingerprints()
    good = fx.argv(_ALPHA, mode=mode)
    assert _offsets(_answer(capsys, good)) == [fx.offsets[0]]
    digest = hashlib.sha256(fx.empty_identifier_raw).hexdigest()
    pins = fx.approval(digest)
    other_reference = fx.approval(digest, "c" * 64)
    other_policy = fx.approval("d" * 64)
    bad = [
        {"--approval-reference-sha256": "c" * 64},                                    # not the descriptor's reference
        {"--bundle-manifest-sha256": "c" * 64},                                       # not the manifest's digest
        {"--bundle-manifest-sha256": other_reference["--bundle-manifest-sha256"]},    # pin of another bundle
        {"--bundle-root": other_reference["--bundle-root"]},                          # bundle of another reference
        {"--bundle-root": other_policy["--bundle-root"],
         "--bundle-manifest-sha256": other_policy["--bundle-manifest-sha256"]},       # descriptor names another policy
        {"--bundle-root": str(tmp_path / "no-such-bundle")},
        {"--bundle-root": "relative-bundle"},
        {"--approval-reference-sha256": "not-a-digest"},
        {"--bundle-manifest-sha256": pins["--bundle-manifest-sha256"][:-1]},
    ]
    for change in bad:
        _refused(capsys, fx.argv(_ALPHA, mode=mode, **change), "identifier_policy_unapproved")
    for names in (("--bundle-root",), ("--bundle-manifest-sha256",), ("--approval-reference-sha256",),
                  ("--bundle-root", "--bundle-manifest-sha256", "--approval-reference-sha256")):
        _refused(capsys, _without(good, *names), "local_fts_args")
    # Digest case is folded like every other pin of this entry.
    upper = fx.argv(_ALPHA, mode=mode, **{"--approval-reference-sha256": _APPROVAL_REF.upper()})
    assert _offsets(_answer(capsys, upper)) == [fx.offsets[0]]
    assert fx.fingerprints() == before


def test_approval_is_checked_after_the_file_pin_and_before_the_file_is_parsed(fx: _Fixture, capsys) -> None:
    junk = fx.other_file("id-unapproved-junk.json", b"{not json")
    stated = {"--identifier-terms": junk["path"], "--identifier-terms-sha256": junk["sha256"]}
    _refused(capsys, fx.argv(_ALPHA, **stated, **fx.approval("e" * 64)), "identifier_policy_unapproved")
    # Under a bundle that names its digest, the same file reaches the parser and is refused there.
    _refused(capsys, fx.argv(_ALPHA, **stated), "identifier_terms_invalid")
    # A file that differs from its own stated digest is refused at its pin.
    _refused(capsys, fx.argv(_ALPHA, **{"--identifier-terms-sha256": "0" * 64}), "identifier_terms_pin")


def test_a_descriptor_changed_after_the_manifest_pin_is_refused(fx: _Fixture, capsys) -> None:
    pins = fx.approval(hashlib.sha256(fx.empty_identifier_raw).hexdigest())
    assert _offsets(_answer(capsys, fx.argv(_ALPHA))) == [fx.offsets[0]]
    descriptor = Path(pins["--bundle-root"]) / _APPROVAL_DESCRIPTOR
    descriptor.write_bytes(descriptor.read_bytes() + b" ")
    _refused(capsys, fx.argv(_ALPHA), "identifier_policy_unapproved")


def test_the_entry_uses_the_existing_anchor_with_the_stated_pins(fx: _Fixture, capsys, monkeypatch) -> None:
    from tools import wd_mind_full_runtime as runtime

    seen: list[dict] = []
    real = runtime.create_operator_pinned_policy_anchor

    def recording(**kwargs):
        seen.append(dict(kwargs))
        return real(**kwargs)

    monkeypatch.setattr(runtime, "create_operator_pinned_policy_anchor", recording)
    digest = hashlib.sha256(fx.empty_identifier_raw).hexdigest()
    pins = fx.approval(digest)
    code, out, err = _run(capsys, fx.argv(_ALPHA))
    assert code == 0 and err == ""
    assert seen == [{"enabled": True, "bundle_root": pins["--bundle-root"],
                     "expected_manifest_sha256": pins["--bundle-manifest-sha256"],
                     "operator_policy_sha256": digest,
                     "operator_approval_reference_sha256": pins["--approval-reference-sha256"]}]
    assert pins["--bundle-manifest-sha256"] not in out and pins["--approval-reference-sha256"] not in out


# --------------------------------------------------------------------------- mandatory sealed floor


def test_the_floor_is_exactly_the_runtime_sealed_marker_list() -> None:
    from tools import wd_mind_content_query_readonly as reader

    assert session._LOCAL_FTS_RUNTIME_SEALED_MARKERS == reader.SEALED_MARKERS
    assert [marker for marker, _ in _FLOOR_TOKENS] == list(reader.SEALED_MARKERS)
    assert len(set(reader.SEALED_MARKERS)) == 4


@pytest.mark.parametrize("mode", ["direct", "fts"])
def test_no_blocked_markers_file_can_leave_out_a_runtime_sealed_marker(fx: _Fixture, capsys, mode: str) -> None:
    """A policy that lists none of the four markers still drops each of the four rows.

    The text screen applies the four runtime sealed markers as a shared minimum,
    so the library answers as the entry does. Before that minimum this policy
    returned the four rows; the entry never did.
    """
    no_floor = fx.policy_with(floor=False)
    assert no_floor.policy_sha256() != fx.policy.policy_sha256()
    assert no_floor.extra_blocked_markers == frozenset()
    assert direct.RUNTIME_SEALED_MARKERS == session._LOCAL_FTS_RUNTIME_SEALED_MARKERS
    for marker, token in _FLOOR_TOKENS:
        library = direct.search_filtered_direct(
            source_path=fx.log, anchor=fx.anchor, policy=no_floor, reader_lane=_LANE,
            reader_scope="builders_shared", query=token, reference_time_utc=_REF_TIME)
        assert library["status"] == "NOT_FOUND" and library["results"] == [], marker
    if mode == "fts":
        fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                                 policy=fx.policy, reference_time_utc=_REF_TIME)
    subset = fx.other_file("bm-floor-subset.json", _blocked_markers_doc(["gold", "judge"]))
    before = fx.fingerprints()
    for overrides in ({}, {"--blocked-markers": subset["path"], "--blocked-markers-sha256": subset["sha256"]}):
        for marker, token in _FLOOR_TOKENS:
            shown = _answer(capsys, fx.argv(token, mode=mode, **overrides))
            assert shown["status"] == "NOT_FOUND" and shown["results"] == [], (marker, sorted(overrides))
            assert shown["policy_sha256"] == fx.policy.policy_sha256()
        assert _offsets(_answer(capsys, fx.argv(_ALPHA, mode=mode, **overrides))) == [fx.offsets[0]]
    assert fx.fingerprints() == before


def test_extra_markers_add_to_the_floor_and_the_floor_cannot_be_switched_off(fx: _Fixture, capsys) -> None:
    for token in (_BM_TOKEN, *(token for _, token in _FLOOR_TOKENS)):
        shown = _answer(capsys, fx.argv(token, blocked_markers=True))
        assert shown["status"] == "NOT_FOUND" and shown["results"] == [], token
        assert shown["policy_sha256"] == fx.blocked_markers_policy.policy_sha256()
    assert _offsets(_answer(capsys, fx.argv(_ALPHA, blocked_markers=True))) == [fx.offsets[0]]
    assert set(session._LOCAL_FTS_RUNTIME_SEALED_MARKERS) < set(fx.blocked_markers_policy.extra_blocked_markers)
    # The file has closed keys: nothing in it can switch the floor off or name a marker to remove.
    null_list = json.dumps({"schema": session._LOCAL_FTS_BLOCKED_MARKERS_SCHEMA,
                            "extra_blocked_markers": None}, separators=(",", ":")).encode("utf-8")
    for name, raw in (("bm-floor-off.json", _blocked_markers_doc([], block_sealed_markers=False)),
                      ("bm-floor-remove.json", _blocked_markers_doc([], removed_markers=["gold"])),
                      ("bm-floor-null.json", null_list)):
        bad = fx.other_file(name, raw)
        _refused(capsys, fx.argv(_ALPHA, **{"--blocked-markers": bad["path"],
                                            "--blocked-markers-sha256": bad["sha256"]}),
                 "blocked_markers_invalid")
    # An index built from a policy without the floor is another policy: refused, no direct fallback.
    fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                             policy=fx.policy_with(floor=False), reference_time_utc=_REF_TIME)
    _refused(capsys, fx.argv(_ALPHA, mode="fts"), "index_not_ready_rebuild_required")


# --------------------------------------------------------------------------- content policy bound to the bundle


def _other_content_policy(fx: _Fixture, **changes) -> bytes:
    document = json.loads(fx.policy_raw.decode("utf-8"))
    document.update(changes)
    raw = json.dumps(document, separators=(",", ":")).encode("utf-8")
    assert raw != fx.policy_raw
    return raw


@pytest.mark.parametrize("mode", ["direct", "fts"])
def test_a_content_policy_with_other_removals_than_the_deployed_one_is_refused(fx: _Fixture, capsys, mode: str) -> None:
    """The caller states a correct digest for its own file; that is not the deployed policy."""
    removed_token = "canary_policy_removed_zeta"
    assert removed_token in _EVENTS[_REMOVED_INDEX]["message"]
    removed_ref = direct.canonical_event_sha256(_EVENTS[_REMOVED_INDEX])
    assert json.loads(fx.policy_raw.decode("utf-8"))["removed_source_refs"] == [removed_ref]
    if mode == "fts":
        fts.build_fresh_screened(fx.index_dir, source_path=fx.log, anchor=fx.anchor,
                                 policy=fx.policy, reference_time_utc=_REF_TIME)
    # Bound: the deployed policy removes the row, and a plain row is found.
    query = removed_token
    assert _offsets(_answer(capsys, fx.argv(_ALPHA, mode=mode))) == [fx.offsets[0]]
    kept_out = _answer(capsys, fx.argv(query, mode=mode))
    assert kept_out["status"] == "NOT_FOUND" and kept_out["results"] == []
    # The same document without the removal, and one that removes another row instead.
    for name, removals in (("no-removals", []), ("other-removal", ["f" * 64])):
        other = fx.other_file("content-policy-%s.json" % name,
                              _other_content_policy(fx, removed_source_refs=removals))
        before = fx.fingerprints()
        code, out, err = _run(capsys, fx.argv(query, mode=mode, **{
            "--content-policy": other["path"], "--content-policy-sha256": other["sha256"]}))
        assert code == 2 and out == "", name
        assert json.loads(err) == {"error": "mind_local_fts_refused", "reason": "content_policy_unbound",
                                   "authority": "none"}, name
        assert removed_token not in err and str(fx.offsets[_REMOVED_INDEX]) not in err, name
        assert fx.fingerprints() == before, name
    # A bundle that deploys the other document accepts it: the rule is equality, not a fixed file.
    deployed_other = _other_content_policy(fx, removed_source_refs=["f" * 64])
    other = fx.other_file("content-policy-deployed-other.json", deployed_other)
    pins = fx.approval(hashlib.sha256(fx.empty_identifier_raw).hexdigest(), message_policy=deployed_other)
    if mode == "direct":
        shown = _answer(capsys, fx.argv(_ALPHA, mode=mode, **pins, **{
            "--content-policy": other["path"], "--content-policy-sha256": other["sha256"]}))
        assert _offsets(shown) == [fx.offsets[0]]
    # And under that bundle the fixture's own policy is the one that differs.
    _refused(capsys, fx.argv(_ALPHA, mode=mode, **pins), "content_policy_unbound")


def test_content_policy_binding_fails_closed_without_a_deployed_policy(fx: _Fixture, capsys) -> None:
    digest = hashlib.sha256(fx.empty_identifier_raw).hexdigest()
    # The bundle records no message policy at all.
    _refused(capsys, fx.argv(_ALPHA, **fx.approval(digest, message_policy=None)), "content_policy_unbound")
    # The record exists, the file does not.
    pins = fx.approval(digest, "c" * 64)
    assert _offsets(_answer(capsys, fx.argv(_ALPHA, **pins))) == [fx.offsets[0]]
    deployed = Path(pins["--bundle-root"]) / _DEPLOYED_POLICY
    deployed.unlink()
    _refused(capsys, fx.argv(_ALPHA, **pins), "content_policy_unbound")
    # The file changed after the manifest recorded it.
    deployed.write_bytes(fx.policy_raw + b" ")
    _refused(capsys, fx.argv(_ALPHA, **pins), "content_policy_unbound")
    deployed.write_bytes(fx.policy_raw)
    assert _offsets(_answer(capsys, fx.argv(_ALPHA, **pins))) == [fx.offsets[0]]


def test_binding_runs_after_the_approval_and_keeps_the_earlier_refusals(fx: _Fixture, capsys) -> None:
    unbound = fx.approval(hashlib.sha256(fx.empty_identifier_raw).hexdigest(), message_policy=None)
    # Earlier steps still answer first, whatever the bundle deploys.
    _refused(capsys, fx.argv(_ALPHA, **unbound, **{"--content-policy-sha256": "0" * 64}), "content_policy_pin")
    _refused(capsys, fx.argv(_ALPHA, **unbound, **{"--quarantine-sha256": "0" * 64}), "quarantine_pin")
    _refused(capsys, fx.argv(_ALPHA, **{**unbound, "--approval-reference-sha256": "c" * 64}),
             "identifier_policy_unapproved")
    # One piece of code for the read and for the offline builder: the same call refuses there.
    tool_text = Path(session.__file__).read_text(encoding="utf-8")
    assert tool_text.count('raise _LocalFtsRefused("content_policy_unbound")') == 2
    assert tool_text.count("_local_fts_deployed_message_policy(") == 2
    assert tool_text.count("def _local_fts_policy_from_pins(direct, args):") == 1
