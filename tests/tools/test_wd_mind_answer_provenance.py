"""Synthetic tests for the offline answer provenance checker (no real bridge rows)."""

import ast
import builtins
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import time

import pytest

from tools import wd_mind_answer_provenance as prov


AS_OF = "2026-01-10T12:00:00Z"
A, B, C = "lane-a", "lane-b", "lane-c"
HEAD1, HEAD2 = "1" * 40, "2" * 40


def row(minute, agent, **fields):
    return {"agent": agent, "ts_utc": f"2026-01-10T09:{minute:02d}:00.1234567Z", **fields}


def build(rows):
    """Prefix bytes plus the source ID of every row, in order."""
    lines = [json.dumps(item, sort_keys=True).encode() for item in rows]
    return b"".join(line + b"\n" for line in lines), [hashlib.sha256(line).hexdigest() for line in lines]


def check(rows, cited_positions, authors=(A, B), as_of=AS_OF):
    prefix, ids = build(rows)
    result = prov.check_citations([ids[i] for i in cited_positions], prov.index_prefix(prefix),
                                  as_of=as_of, allowed_authors=list(authors))
    return result, ids


EIGHTEEN = [
    # 0..3 are replaced by an explicit link later in the list.
    row(0, A, type="message", status="answered", task_id="t1", in_reply_to_request_id="r1", message="first answer"),
    row(1, A, type="message", status="requested", task_id="t2", request_id="r2", message="please measure"),
    row(2, B, type="decision", status="changes_requested", task_id="br-1", payload={"pr": 7, "head": HEAD1}),
    row(3, B, type="decision", status="rco_pass", task_id="br-2", payload={"pr": 8, "head": HEAD1}),
    # 4..17 are not replaced.
    row(4, A, type="decision", status="decided", task_id="t3", message="reserve 15 points"),
    row(5, A, type="decision", status="decided", task_id="t3", message="stale data means normal scope"),
    row(6, A, type="message", status="answered", task_id="t3", in_reply_to_request_id="r9", message="unrelated"),
    row(7, B, type="message", status="answered", task_id="t1", in_reply_to_request_id="r1", message="other lane"),
    row(8, B, type="decision", status="rco_pass", task_id="br-3", payload={"pr": 9, "head": HEAD1}),
    row(9, A, type="decision", status="rco_pass", task_id="br-3", payload={"pr": 9, "head": HEAD2}),
    row(10, B, type="message", status="requested", task_id="t4", request_id="r4", message="ask"),
    row(11, A, type="message", status="superseded", task_id="t4", in_reply_to_request_id="r4", message="not mine"),
    row(12, A, type="message", status="progress", task_id="t1", message="newer row, same task"),
    row(13, B, type="decision", status="rco_pass", task_id="br-4", payload={"pr": 10, "head": HEAD1}),
    row(14, B, type="decision", status="retracted", task_id="br-4", payload={"pr": 10}),
    row(15, A, type="message", status="answered", task_id="t1", in_reply_to_request_id="r1", message="second answer"),
    row(16, A, type="message", status="superseded", task_id="t2", in_reply_to_request_id="r2", message="closed"),
    row(17, B, type="decision", status="changes_requested_retracted", task_id="br-1", payload={"pr": 7}),
]
EIGHTEEN.append(row(18, B, type="decision", status="rco_pass", task_id="br-2", payload={"pr": 8, "head": HEAD2}))


def test_explicit_links_find_all_four_and_flag_nothing_else():
    cited = list(range(18))
    result, ids = check(EIGHTEEN, cited)
    stale = {i for i, verdict in zip(cited, result) if verdict["verdict"] == "stale"}
    assert stale == {0, 1, 2, 3}
    assert [v["superseded_by"] for v in result[:4]] == [[ids[15]], [ids[16]], [ids[17]], [ids[18]]]
    assert all(v["verdict"] == "admissible" and v["superseded_by"] == [] for v in result[4:])


def test_independent_decisions_in_one_task_both_stay_admissible_and_correction_replaces():
    rows = [row(0, A, type="message", status="answered", task_id="cap", in_reply_to_request_id="q", message="10"),
            row(1, A, type="decision", status="decided", task_id="cap", message="stale rule"),
            row(2, A, type="message", status="answered", task_id="cap", in_reply_to_request_id="other", message="x")]
    result, _ = check(rows, [0, 1])
    assert [v["verdict"] for v in result] == ["admissible", "admissible"]
    rows.append(row(3, A, type="message", status="answered", task_id="cap", in_reply_to_request_id="q", message="15"))
    result, ids = check(rows, [0, 1])
    assert [v["verdict"] for v in result] == ["stale", "admissible"]
    assert result[0]["superseded_by"] == [ids[3]]


@pytest.mark.parametrize("case", ["absent", "after_cutoff", "out_of_scope", "not_json", "no_agent", "bad_time"])
def test_rows_the_recipient_cannot_see_are_denied_with_one_reason(case):
    rows = [row(0, A, type="message", status="answered", task_id="t", message="seen")]
    special = {"after_cutoff": {"agent": A, "ts_utc": "2026-01-10T12:00:01Z"},
               "out_of_scope": {"agent": C, "ts_utc": "2026-01-10T09:00:00Z"},
               "no_agent": {"ts_utc": "2026-01-10T09:00:00Z"},
               "bad_time": {"agent": A, "ts_utc": "2026-01-10 09:00:00"}}
    prefix, ids = build(rows + ([special[case]] if case in special else []))
    if case == "not_json":
        prefix += b"{not json\n"
        cited = hashlib.sha256(b"{not json").hexdigest()
    elif case == "absent":
        cited = "f" * 64
    else:
        cited = ids[1]
    [result] = prov.check_citations([cited], prov.index_prefix(prefix), as_of=AS_OF, allowed_authors=[A])
    assert result == {"source_event_sha256": cited, "verdict": "denied", "reason": "not_visible", "superseded_by": []}


@pytest.mark.parametrize("hidden", [{"agent": C}, {"ts_utc": "2026-01-10T13:00:00Z"}])
def test_a_replacement_the_recipient_cannot_see_neither_stales_nor_leaks(hidden):
    rows = [row(0, A, type="message", status="answered", task_id="t", in_reply_to_request_id="r", message="old"),
            {**row(1, A, type="message", status="answered", task_id="t", in_reply_to_request_id="r"), **hidden}]
    result, _ = check(rows, [0], authors=(A, B))
    assert result == [{"source_event_sha256": result[0]["source_event_sha256"], "verdict": "admissible",
                       "reason": "no_explicit_supersession", "superseded_by": []}]


def test_cutoff_is_inclusive_and_seven_fraction_digits_parse():
    rows = [row(0, A, type="message", status="answered", task_id="t", in_reply_to_request_id="r"),
            {"agent": A, "ts_utc": AS_OF, "type": "message", "status": "answered", "task_id": "t",
             "in_reply_to_request_id": "r"}]
    result, ids = check(rows, [0, 1])
    assert [v["verdict"] for v in result] == ["stale", "admissible"]
    assert prov.parse_utc("2026-01-10T09:00:00.1234567Z") % 1_000_000_000 == 123_456_700
    late = [{"agent": A, "ts_utc": "2026-01-10T12:00:00.0000001Z", "type": "message", "status": "progress"}]
    assert check(late, [0])[0][0]["verdict"] == "denied"
    assert prov.parse_utc("2026-01-10T09:00:00+02:00") is None
    assert prov.parse_utc("2026-02-30T09:00:00Z") is None


@pytest.mark.parametrize("fields,reason", [
    ({"type": "decision", "status": "rco_pass", "task_id": "br", "payload": {"pr": "7", "head": HEAD1}},
     "decision_binding_malformed"),
    ({"type": "decision", "status": "rco_pass", "task_id": "br", "payload": {"pr": 7, "head": "abc"}},
     "decision_binding_malformed"),
    ({"type": "decision", "status": "rco_pass", "task_id": "br", "payload": ["pr"]}, "decision_binding_malformed"),
    ({"type": "message", "status": "answered", "task_id": "t", "in_reply_to_request_id": 5}, "link_field_malformed"),
    ({"type": "message", "status": "requested", "task_id": "t", "request_id": ""}, "link_field_malformed"),
    ({"type": "message", "status": ["answered"], "task_id": "t"}, "link_field_malformed"),
])
def test_visible_row_with_malformed_link_fields_is_unknown_never_admissible(fields, reason):
    result, _ = check([row(0, A, **fields)], [0])
    assert (result[0]["verdict"], result[0]["reason"]) == ("unknown", reason)


@pytest.mark.parametrize("event_type", [[], {}, 42, ""])
def test_malformed_event_type_is_isolated_from_valid_citations(event_type):
    rows = [row(0, A, type="message", task_id="t", request_id="q"),
            row(1, A, type=event_type, task_id="t", status="superseded", in_reply_to_request_id="q")]
    results, _ = check(rows, [0, 1])
    assert [(r["verdict"], r["reason"]) for r in results] == [
        ("admissible", "no_explicit_supersession"), ("unknown", "link_field_malformed")]


def test_order_and_duplicates_are_kept():
    result, ids = check(EIGHTEEN, [5, 0, 5, 0])
    assert [v["source_event_sha256"] for v in result] == [ids[5], ids[0], ids[5], ids[0]]
    assert [v["verdict"] for v in result] == ["admissible", "stale", "admissible", "stale"]


@pytest.mark.parametrize("kwargs,reason", [
    ({"as_of": "2026-01-10 12:00"}, "as_of"),
    ({"citations": ["F" * 64]}, "citation"),
    ({"citations": "a" * 64}, "citations must be a list"),
    ({"allowed_authors": [""]}, "allowed_authors"),
])
def test_invalid_input_is_refused(kwargs, reason):
    args = {"citations": [], "index": {}, "as_of": AS_OF, "allowed_authors": [A], **kwargs}
    with pytest.raises(prov.ProvenanceError, match=reason):
        prov.check_citations(args.pop("citations"), args.pop("index"), **args)


def test_prefix_must_end_at_a_row_boundary():
    with pytest.raises(prov.ProvenanceError, match="row boundary"):
        prov.index_prefix(b'{"agent": "a"}')
    assert prov.index_prefix(b"") == {}


def test_check_citations_does_no_io_and_module_imports_only_the_standard_library(monkeypatch):
    prefix, ids = build(EIGHTEEN)
    index = prov.index_prefix(prefix)

    def refuse(*args, **kwargs):
        raise AssertionError("I/O attempted")

    tree = ast.parse(Path(prov.__file__).read_text(encoding="utf-8"))
    for target, name in ((builtins, "open"), (socket, "socket"), (subprocess, "Popen")):
        monkeypatch.setattr(target, name, refuse)
    assert len(prov.check_citations(ids, index, as_of=AS_OF, allowed_authors=[A, B])) == len(ids)
    monkeypatch.undo()
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom) and node.module}
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}


def test_ten_thousand_rows_and_a_hundred_citations_check_quickly():
    rows = [row(i % 60, A if i % 2 else B, type="message", status="answered", task_id=f"t{i % 50}",
                in_reply_to_request_id=f"r{i % 400}", message=str(i)) for i in range(10_000)]
    prefix, ids = build(rows)
    index = prov.index_prefix(prefix)
    started = time.perf_counter()
    result = prov.check_citations(ids[::100], index, as_of=AS_OF, allowed_authors=[A, B])
    assert len(result) == 100 and time.perf_counter() - started < 1.0


def replay_files(root, runs):
    sources = [row(0, A, type="message", status="answered", task_id="t", in_reply_to_request_id="r", message="x"),
               row(1, C, type="message", status="answered", task_id="t", message="hidden"),
               row(2, A, type="message", status="answered", task_id="t", in_reply_to_request_id="r", message="y")]
    prefix, ids = build(sources)
    (root / "sources.jsonl").write_bytes(prefix)
    scope = json.dumps({"recipient_id": "reader", "allowed_authors": [A]}, sort_keys=True).encode() + b"\n"
    (root / "scope.json").write_bytes(scope)
    manifest = {"schema": prov.REPLAY_SCHEMA, "as_of": AS_OF, "source_file": "sources.jsonl",
                "prefix_sha256": hashlib.sha256(prefix).hexdigest(), "scope_file": "scope.json",
                "scope_sha256": hashlib.sha256(scope).hexdigest(),
                "cases": [{"case_id": "q1", "recipient_id": "reader"}, {"case_id": "q2", "recipient_id": "reader"}]}
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    body = [{"case_id": case, "arm": "direct", "source_event_sha256": [ids[i] for i in cited]} for case, cited in runs]
    (root / "runs.jsonl").write_text("".join(json.dumps(item) + "\n" for item in body), encoding="utf-8")
    return manifest, ids


def test_cli_writes_one_row_per_case_and_citation_in_the_replay_contract(tmp_path):
    manifest, ids = replay_files(tmp_path, [("q1", [0, 1, 0]), ("q2", [2])])
    code = prov.main(["verdicts", "--manifest", str(tmp_path / "manifest.json"), "--runs",
                      str(tmp_path / "runs.jsonl"), "--out", str(tmp_path / "provenance.jsonl")])
    assert code == 0
    rows = [json.loads(line) for line in (tmp_path / "provenance.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(r["case_id"], r["source_event_sha256"], r["verdict"]) for r in rows] == [
        ("q1", ids[0], "stale"), ("q1", ids[1], "denied"), ("q2", ids[2], "admissible")]
    for r in rows:
        assert r["recipient_id"] == "reader" and r["as_of"] == AS_OF and r["verdict"] in prov.VERDICTS
        assert (r["prefix_sha256"], r["scope_sha256"]) == (manifest["prefix_sha256"], manifest["scope_sha256"])
    assert rows[0]["superseded_by"] == [ids[2]] and rows[1]["superseded_by"] == []


@pytest.mark.parametrize("damage", ["digest", "path", "existing_out", "unknown_case"])
def test_cli_refuses_bad_input(tmp_path, damage, capsys):
    replay_files(tmp_path, [("q1", [0])] if damage != "unknown_case" else [("q9", [0])])
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    if damage == "digest":
        manifest["prefix_sha256"] = "0" * 64
    if damage == "path":
        manifest["source_file"] = "../sources.jsonl"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    out = tmp_path / "provenance.jsonl"
    if damage == "existing_out":
        out.write_bytes(b"keep")
    code = prov.main(["verdicts", "--manifest", str(tmp_path / "manifest.json"), "--runs",
                      str(tmp_path / "runs.jsonl"), "--out", str(out)])
    assert code == 2 and "refused" in capsys.readouterr().err
    assert out.read_bytes() == b"keep" if damage == "existing_out" else not out.exists()


def test_rco1_rows_bind_with_pr_number_and_exact_head():
    rows = [row(0, A, type="decision", status="rco_pass", task_id="br", payload={"pr_number": 8, "exact_head": HEAD1,
                                                                                   "head": HEAD1}),
            row(1, A, type="decision", status="rco_pass", task_id="br", payload={"pr_number": 8, "head": HEAD2})]
    result, ids = check(rows, [0, 1])
    assert [v["verdict"] for v in result] == ["stale", "admissible"] and result[0]["superseded_by"] == [ids[1]]


@pytest.mark.parametrize("payload", [{"pr": 8, "pr_number": 9, "head": HEAD1}, {"pr": 8, "head": HEAD1, "exact_head": HEAD2}])
def test_two_spellings_that_disagree_make_the_row_unknown(payload):
    result, _ = check([row(0, A, type="decision", status="rco_pass", task_id="br", payload=payload)], [0])
    assert (result[0]["verdict"], result[0]["reason"]) == ("unknown", "decision_binding_malformed")


def test_retraction_replaces_the_objection_but_not_an_earlier_pass_at_the_same_head():
    rows = [row(0, B, type="decision", status="rco_pass", task_id="br", payload={"pr": 8, "head": HEAD1}),
            row(1, B, type="decision", status="changes_requested", task_id="br", payload={"pr": 8, "head": HEAD1}),
            row(2, B, type="decision", status="changes_requested_retracted", task_id="br", payload={"pr": 8, "head": HEAD1})]
    result, ids = check(rows, [0, 1, 2])
    assert [v["verdict"] for v in result] == ["admissible", "stale", "admissible"]
    assert result[1]["superseded_by"] == [ids[2]]


def test_a_retracted_finding_row_is_stale():
    rows = [row(0, B, type="finding", status="confirmed_bug", task_id="br", payload={"pr": 8}),
            row(1, B, type="decision", status="changes_requested_retracted", task_id="br", payload={"pr": 8})]
    result, ids = check(rows, [0])
    assert result[0]["verdict"] == "stale" and result[0]["superseded_by"] == [ids[1]]


def test_a_retraction_only_reaches_objections_on_the_same_pr():
    rows = [row(0, B, type="decision", status="changes_requested", task_id="int", payload={"pr": 8}),
            row(1, B, type="decision", status="changes_requested", task_id="int", payload={"pr": 9}),
            row(2, B, type="decision", status="rco_pass", task_id="int", payload={"pr": 10, "head": HEAD1}),
            row(3, B, type="decision", status="changes_requested_retracted", task_id="int")]
    result, _ = check(rows, [0, 1, 2])
    assert [v["verdict"] for v in result] == ["admissible", "admissible", "admissible"]
    rows.append(row(4, B, type="decision", status="changes_requested_retracted", task_id="int", payload={"pr": 9}))
    result, ids = check(rows, [0, 1, 2])
    assert [v["verdict"] for v in result] == ["admissible", "stale", "admissible"]
    assert result[1]["superseded_by"] == [ids[4]]


@pytest.mark.parametrize("status", ["changes_requested_not_resolved", "veto_not_retracted", "changes_requested_unresolved",
                                    "retracted", "changes_requested_resolved_not"])
def test_negated_or_unlisted_clearing_statuses_never_retract(status):
    rows = [row(0, B, type="decision", status="changes_requested", task_id="br", payload={"pr": 8, "head": HEAD1}),
            row(1, B, type="decision", status=status, task_id="br", payload={"pr": 8, "head": HEAD1})]
    result, _ = check(rows, [0])
    assert result[0]["verdict"] == "admissible"


@pytest.mark.parametrize("status", ["progress", "received", "acknowledged", "notice"])
def test_a_correlated_follow_up_that_is_not_an_answer_replaces_nothing(status):
    rows = [row(0, A, type="message", status="answered", task_id="t", in_reply_to_request_id="r"),
            row(1, A, type="message", status=status, task_id="t", in_reply_to_request_id="r")]
    result, _ = check(rows, [0])
    assert result[0]["verdict"] == "admissible"


@pytest.mark.parametrize("damage", [{"task_id": ["malformed"]}, {"payload": {"pr": 8, "head": HEAD2, "pr_number": 9}}])
def test_a_replacement_row_with_malformed_link_fields_replaces_nothing(damage):
    rows = [row(0, B, type="decision", status="rco_pass", task_id="br", payload={"pr": 8, "head": HEAD1}),
            {**row(1, B, type="decision", status="rco_pass", task_id="br", payload={"pr": 8, "head": HEAD2}), **damage}]
    result, _ = check(rows, [0, 1])
    assert result[0]["verdict"] == "admissible" and result[1]["verdict"] == "unknown"
