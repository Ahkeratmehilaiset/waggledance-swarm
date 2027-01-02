"""Package-list readiness and edge checks for the two offline Mind query modules.

Two groups of tests, told apart by name:

* ``test_static_*`` read text only: the package file list, the source of the two
  modules and a copy of them in a temporary folder (a fake stage). They import
  neither module, start no process and run no deployer.
* ``test_edge_*`` import the two modules inside the test and call them on invented
  files under tmp_path: an unfinished last row, a finished row after the anchored
  end, out-of-date candidate offsets and deleted rows. They never open a live log,
  policy or index.
"""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import shutil
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_LIST = ROOT / "ops" / "windows" / "reboot" / "bridge-code-files.json"
DIRECT = "tools/wd_mind_filtered_direct.py"
FTS = "tools/wd_mind_fts_candidates.py"
SESSION = "tools/wd_bridge_mind_session.py"
MODULES = (DIRECT, FTS)
INTERNAL_ROOTS = ("tools", "waggledance", "sandbox")
_REF_TIME = "2026-12-30T12:10:00Z"
_LANE = "gemini-build-1"
_SCOPE = "builders_shared"


def _definition() -> dict:
    return json.loads(PACKAGE_LIST.read_text(encoding="utf-8"))


def _tree(relative: str, root: Path = ROOT) -> ast.Module:
    return ast.parse((root / relative).read_bytes())


def _dotted(relative: str) -> str:
    return relative[:-3].replace("/", ".")


def _imported_modules(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
            names.update(node.module + "." + alias.name for alias in node.names)
    return names


# --------------------------------------------------------------------------- static


def test_static_package_list_names_both_modules_exactly_once() -> None:
    definition = _definition()
    for relative in MODULES:
        assert definition["python_files"].count(relative) == 1, relative
        assert definition["import_smoke"]["package_modules"].count(_dotted(relative)) == 1, relative
        assert (ROOT / relative).is_file(), relative
    assert definition["python_files"].count("tools/__init__.py") == 1


def test_static_both_modules_are_libraries_not_entrypoints() -> None:
    definition = _definition()
    entrypoints = set(definition["python_entrypoints"].values())
    manual = set(definition["manual_execution_capability"]["entrypoints"].values())
    for relative in MODULES:
        assert relative not in entrypoints and relative not in manual, relative
        tree = _tree(relative)
        assert not any(isinstance(node, ast.If) for node in tree.body), relative  # no __main__ block
        assert "argparse" not in _imported_modules(tree), relative


def test_static_importing_either_module_runs_no_statement_with_effects() -> None:
    allowed = (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign, ast.FunctionDef, ast.ClassDef)
    effect_calls = {"open", "print", "exec", "eval", "connect", "system", "run", "Popen", "mkdir",
                    "unlink", "write_text", "write_bytes", "import_module", "environ"}
    for relative in MODULES:
        tree = _tree(relative)
        body = list(tree.body)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]  # the module docstring
        assert all(isinstance(node, allowed) for node in body), relative
        for node in body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                for inner in ast.walk(node):
                    name = (inner.attr if isinstance(inner, ast.Attribute)
                            else inner.id if isinstance(inner, ast.Name) else None)
                    assert name not in effect_calls, (relative, node.lineno, name)


def test_static_imports_are_standard_library_or_the_packaged_sibling() -> None:
    packaged = set(_definition()["python_files"])
    standard = set(sys.stdlib_module_names) | {"__future__"}
    for relative in MODULES:
        tree = _tree(relative)
        for name in _imported_modules(tree):
            top = name.split(".")[0]
            assert top not in INTERNAL_ROOTS, (relative, name)
            assert top in standard, (relative, name)
    # The index module reaches the reader only by name through importlib, in one function.
    tree = _tree(FTS)
    loaders = [node for node in tree.body
               if isinstance(node, ast.FunctionDef) and node.name == "_filtered_direct_module"]
    assert len(loaders) == 1
    strings = {inner.value for inner in ast.walk(loaders[0])
               if isinstance(inner, ast.Constant) and isinstance(inner.value, str)}
    assert "wd_mind_filtered_direct" in strings
    assert DIRECT in packaged
    other_loads = [inner for node in tree.body if node is not loaders[0] for inner in ast.walk(node)
                   if isinstance(inner, ast.Attribute) and inner.attr == "import_module"]
    assert other_loads == []
    assert "importlib" not in _imported_modules(_tree(DIRECT))


def test_static_fake_stage_of_the_listed_files_is_complete_and_equal(tmp_path: Path) -> None:
    """Copy only what the list names into an empty folder; the pair must stand alone there."""
    definition = _definition()
    stage = tmp_path / "tools-bootstrap"
    wanted = ["tools/__init__.py", *MODULES]
    for relative in wanted:
        assert relative in definition["python_files"], relative
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    staged = sorted(path.relative_to(stage).as_posix() for path in stage.rglob("*") if path.is_file())
    assert staged == sorted(wanted)
    for relative in wanted:
        assert (hashlib.sha256((stage / relative).read_bytes()).hexdigest()
                == hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()), relative
    standard = set(sys.stdlib_module_names) | {"__future__"}
    for relative in MODULES:
        for name in _imported_modules(_tree(relative, stage)):
            assert name.split(".")[0] in standard, (relative, name)
    assert (stage / "tools" / "wd_mind_filtered_direct.py").is_file()  # the sibling the index loads


def test_static_defaults_are_inert() -> None:
    direct_tree = _tree(DIRECT)
    seen = 0
    for node in ast.walk(direct_tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
            if arg.arg == "synthetic_only":
                seen += 1
                assert isinstance(default, ast.Constant) and default.value is True, node.name
        positional = node.args.posonlyargs + node.args.args
        for arg, default in zip(positional[len(positional) - len(node.args.defaults):], node.args.defaults):
            if arg.arg == "synthetic_only":
                seen += 1
                assert isinstance(default, ast.Constant) and default.value is True, node.name
    assert seen >= 4
    fts_tree = _tree(FTS)
    keywords = [kw for node in ast.walk(fts_tree) if isinstance(node, ast.Call) for kw in node.keywords
                if kw.arg == "synthetic_only"]
    pairs = [(key, value) for node in ast.walk(fts_tree) if isinstance(node, ast.Dict)
             for key, value in zip(node.keys, node.values)
             if isinstance(key, ast.Constant) and key.value == "synthetic_only"]
    assert keywords or pairs
    for value in [kw.value for kw in keywords] + [value for _, value in pairs]:
        assert isinstance(value, ast.Constant) and value.value is True
    for relative in MODULES:
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "synthetic_only=False" not in source.replace(" ", ""), relative


def test_static_no_packaged_file_calls_the_pair_except_the_opt_in_session_entry() -> None:
    wanted = {_dotted(relative) for relative in MODULES} | {"wd_mind_filtered_direct", "wd_mind_fts_candidates"}
    callers: dict[str, list[int]] = {}
    for relative in _definition()["python_files"]:
        if not relative.endswith(".py") or relative in MODULES or not (ROOT / relative).is_file():
            continue
        tree = _tree(relative)
        lines = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(alias.name in wanted for alias in node.names):
                lines.append(node.lineno)
            elif isinstance(node, ast.ImportFrom) and node.module and (
                    node.module in wanted
                    or any(node.module + "." + alias.name in wanted for alias in node.names)):
                lines.append(node.lineno)
        if lines:
            callers[relative] = lines
    # Exactly one packaged caller: the session tool, in one lazy import inside its opt-in entry.
    assert set(callers) == {SESSION}, sorted(callers)
    assert len(callers[SESSION]) == 1
    tree = _tree(SESSION)
    entries = [node for node in tree.body
               if isinstance(node, ast.FunctionDef) and node.name == "_local_fts_cli_entry"]
    assert len(entries) == 1
    entry = entries[0]
    import_line = callers[SESSION][0]
    assert entry.lineno < import_line <= entry.end_lineno
    # The import sits after both environment switches and the roster identity check.
    source_lines = (ROOT / SESSION).read_text(encoding="utf-8").splitlines()
    before_import = "\n".join(source_lines[entry.lineno - 1:import_line - 1])
    for gate in ('os.environ.get("WD_MIND_READ_ENABLED") != "1"',
                 'os.environ.get(_LOCAL_FTS_ENABLE_ENV) != "1"',
                 "_fleet_roster(",
                 'raise _LocalFtsRefused("session_identity_unmatched")'):
        assert gate in before_import, gate
    # The entry is reachable only through its own flag, by one branch in main.
    mains = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"]
    assert len(mains) == 1
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "_local_fts_cli_entry"]
    assert len(calls) == 1 and mains[0].lineno < calls[0].lineno <= mains[0].end_lineno
    guards = [node for node in mains[0].body if isinstance(node, ast.If)
              and ast.unparse(node.test) == "_LOCAL_FTS_FLAG in argv"]
    assert len(guards) == 1 and guards[0].lineno < calls[0].lineno <= guards[0].end_lineno


# --------------------------------------------------------------------------- edge


def _event(agent: str, message: str, *, event_type: str = "message", payload: dict | None = None) -> dict:
    return {"ts_utc": "2026-12-30T12:00:00Z", "agent": agent, "type": event_type,
            "task_id": "syn-stage-1", "status": "info", "to": "codex-tools-1", "role": "builder",
            "message": message, "payload": {} if payload is None else payload}


def _line(event: dict) -> bytes:
    return (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class _Edge:
    def __init__(self, tmp_path: Path) -> None:
        from tools import wd_mind_filtered_direct as direct

        self.direct = direct
        self.events = [_event("codex-lead-1", "amber_first_row kept"),
                       _event("grok-build-1", "amber_second_row kept")]
        self.lines = [_line(event) for event in self.events]
        self.offsets = [0, len(self.lines[0])]
        self.log = tmp_path / "synthetic-events.jsonl"
        self.log.write_bytes(b"".join(self.lines))
        self.anchor = direct.compute_source_anchor(
            self.log, source_identity="syn-stage-id", generation="syn-stage-gen")
        self.policy = direct.build_default_five_builder_policy()

    def envelope(self, candidates: list[dict], **overrides: object) -> dict:
        envelope = {
            "schema": self.direct.SCHEMA_CANDIDATES, "authority": "none",
            "source_identity": self.anchor.source_identity, "generation": self.anchor.generation,
            "indexed_end_offset": self.anchor.boundary_offset,
            "policy_sha256": self.policy.policy_sha256(), "index_state": "READY",
            "candidates": candidates, "proposals_truncated": False,
        }
        envelope.update(overrides)
        return envelope

    def verify(self, envelope: dict, *, policy: object = None) -> dict:
        return self.direct.verify_candidates(
            source_path=self.log, anchor=self.anchor,
            policy=self.policy if policy is None else policy,
            reader_lane=_LANE, reader_scope=_SCOPE, candidate_envelope=envelope,
            reference_time_utc=_REF_TIME)

    def never_returns(self, call, offset: int) -> None:
        """A refusal or an answer without the row are both acceptable; the row itself is not."""
        try:
            result = call()
        except self.direct.FilteredDirectRefused:
            return
        assert result["authority"] == "none" and result["raw_fallback_used"] is False
        assert offset not in [hit["source_offset"] for hit in result["results"]]

    def refused(self, call, code: str) -> None:
        with pytest.raises(self.direct.FilteredDirectRefused) as caught:
            call()
        assert caught.value.code == code


def test_edge_clean_candidate_is_verified(tmp_path: Path) -> None:
    edge = _Edge(tmp_path)
    result = edge.verify(edge.envelope([{"source_offset": edge.offsets[1]}]))
    assert result["status"] == "FOUND" and result["authority"] == "none"
    assert [hit["source_offset"] for hit in result["results"]] == [edge.offsets[1]]


def test_edge_unfinished_last_row_refuses_every_read(tmp_path: Path) -> None:
    """The source is read before any candidate is looked at, so nothing is answered at all."""
    edge = _Edge(tmp_path)
    partial = _line(_event("fable-5", "amber_unfinished_tail_row"))[:-9]  # cut inside the row, no newline
    with edge.log.open("ab") as stream:
        stream.write(partial)
    tail_offset = edge.anchor.boundary_offset
    for candidates in ([{"source_offset": tail_offset}], [{"source_offset": edge.offsets[1]}], []):
        edge.refused(lambda candidates=candidates: edge.verify(edge.envelope(candidates)), "tail_partial_line")
    for query in ("amber_unfinished_tail_row", "amber_second_row"):
        edge.refused(lambda query=query: edge.direct.search_filtered_direct(
            source_path=edge.log, anchor=edge.anchor, policy=edge.policy, reader_lane=_LANE,
            reader_scope=_SCOPE, query=query, reference_time_utc=_REF_TIME), "tail_partial_line")
    # An anchor cannot be taken over a file that ends inside a row.
    edge.refused(lambda: edge.direct.compute_source_anchor(
        edge.log, source_identity="syn-stage-id", generation="syn-stage-gen"), "boundary_not_line_aligned")


def test_edge_finished_row_after_the_anchored_end_is_out_of_reach(tmp_path: Path) -> None:
    edge = _Edge(tmp_path)
    later = _line(_event("fable-5", "amber_later_row kept"))
    with edge.log.open("ab") as stream:
        stream.write(later)
    tail_offset = edge.anchor.boundary_offset
    # A candidate at or past the anchored end is refused by the candidate check.
    edge.refused(lambda: edge.verify(edge.envelope([{"source_offset": tail_offset}])), "candidate_span_invalid")
    edge.refused(lambda: edge.verify(edge.envelope(
        [{"source_offset": edge.offsets[1], "source_length": len(edge.lines[1]) + 4}])), "candidate_span_invalid")
    # The direct scan covers the anchored part only.
    result = edge.direct.search_filtered_direct(
        source_path=edge.log, anchor=edge.anchor, policy=edge.policy, reader_lane=_LANE,
        reader_scope=_SCOPE, query="amber_later_row", reference_time_utc=_REF_TIME)
    assert result["status"] == "NOT_FOUND" and result["results"] == []
    assert result["authority"] == "none" and result["raw_fallback_used"] is False
    # Rows inside the anchored part are still answered, and the answer says how much it did not cover.
    kept = edge.verify(edge.envelope([{"source_offset": edge.offsets[1]}]))
    assert [hit["source_offset"] for hit in kept["results"]] == [edge.offsets[1]]
    assert kept["coverage"]["covered_end_offset"] == tail_offset
    assert kept["coverage"]["uncovered_tail_bytes"] == len(later)


def test_edge_out_of_date_candidate_references_fail_closed(tmp_path: Path) -> None:
    edge = _Edge(tmp_path)
    good = [{"source_offset": edge.offsets[0]}]
    edge.refused(lambda: edge.verify(edge.envelope(good, generation="syn-stage-old")), "candidate_source_mismatch")
    edge.refused(lambda: edge.verify(edge.envelope(good, indexed_end_offset=edge.anchor.boundary_offset - 1)),
                 "candidate_boundary_mismatch")
    edge.refused(lambda: edge.verify(edge.envelope(good, boundary_sha256="0" * 64)), "candidate_boundary_mismatch")
    edge.refused(lambda: edge.verify(edge.envelope(good, policy_sha256="0" * 64)), "candidate_policy_mismatch")
    edge.refused(lambda: edge.verify(edge.envelope(good, index_state="STALE_TAIL")), "index_not_ready_stale_tail")
    edge.refused(lambda: edge.verify(edge.envelope(good, index_state="REBUILD_REQUIRED")),
                 "index_not_ready_rebuild_required")
    # An offset that no longer starts a row (an index built for other bytes) returns no row.
    for shifted in (edge.offsets[0] + 3, edge.offsets[1] - 1, edge.offsets[1] + 5):
        edge.never_returns(lambda shifted=shifted: edge.verify(edge.envelope([{"source_offset": shifted}])), shifted)
    edge.never_returns(lambda: edge.verify(edge.envelope(
        [{"source_offset": edge.offsets[0], "source_length": len(edge.lines[0]) - 2}])), edge.offsets[0])


def test_edge_deleted_rows_are_not_returned_through_a_candidate(tmp_path: Path) -> None:
    edge = _Edge(tmp_path)
    digest = edge.direct.canonical_event_sha256(edge.events[0])
    candidate = [{"source_offset": edge.offsets[0]}]
    # Deleted by policy: the envelope is bound to the new policy, the row still is not returned.
    removed_policy = edge.direct.build_default_five_builder_policy(removed_source_refs=(digest,))
    edge.never_returns(lambda: edge.verify(
        edge.envelope(candidate, policy_sha256=removed_policy.policy_sha256()), policy=removed_policy),
        edge.offsets[0])
    # An envelope made under the old policy is refused under the new one.
    edge.refused(lambda: edge.verify(edge.envelope(candidate), policy=removed_policy), "candidate_policy_mismatch")
    # Deleted by a withdrawal row written after the anchored end.
    with edge.log.open("ab") as stream:
        stream.write(_line(_event("codex-lead-1", "withdrawal of the first row", event_type="withdrawal",
                                  payload={"withdrawn_event_sha256": digest})))
    edge.never_returns(lambda: edge.verify(edge.envelope(candidate)), edge.offsets[0])
    # The other row is untouched by either deletion.
    result = edge.verify(edge.envelope([{"source_offset": edge.offsets[1]}]))
    assert [hit["source_offset"] for hit in result["results"]] == [edge.offsets[1]]
