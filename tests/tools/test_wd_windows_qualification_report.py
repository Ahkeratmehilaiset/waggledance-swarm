# SPDX-License-Identifier: Apache-2.0
"""Windows qualification report: node-id failure lines and a per-account baseline diff (synthetic fixtures only)."""
from __future__ import annotations

import json

import pytest

from tools import wd_windows_qualification_report as report_tool
from tools.wd_windows_qualification_report import (
    ReportInputError, build_baseline, build_report, exit_status, format_text, main,
)

COLLECTION = [f"tests/test_mod_{m}.py::test_case[{i}]" for m in ("a", "b") for i in range(10)]
COLLECT_TEXT = "\n".join(COLLECTION) + "\n\n20 tests collected in 1.23s\n"
ROOTS = {"python": "3.13.7", "executable": r"C:\Py\.venv\Scripts\python.exe",
         "allowed_roots": [r"c:\worktree", r"c:\users\sandbox-account\appdata\local\temp"],
         "blocked_roots": ["f:\\", r"c:\python", r"c:\users"]}


def hook_text(rows, *, exit_code=1, complete=True, **summary_overrides):
    lines = [json.dumps(row) for row in rows]
    if complete:
        summary = dict(ROOTS, kind="summary", exit=exit_code, refused=0, failed_tests=[], refused_tests=[])
        summary.update(summary_overrides)
        lines.append(json.dumps(summary))
    return "\n".join(lines) + "\n"


FAILED_A3 = {"kind": "failed", "test": COLLECTION[3], "when": "call"}
REFUSED_B2 = {"kind": "refused", "test": COLLECTION[12], "event": "open",
              "path": r"c:\users\operator-name\appdata\local\programs\python\python313\python.exe"}
FAILED_B2 = {"kind": "failed", "test": COLLECTION[12], "when": "call"}


def progress_log(letters, total=len(COLLECTION), width=8, finished=False):
    rows, seen = [], 0
    for start in range(0, len(letters), width):
        chunk = letters[start:start + width]
        seen += len(chunk)
        rows.append(f"{chunk:<{width}} [{seen * 100 // total:3d}%]")
    if finished:
        rows.append("2 failed, 18 passed in 3.21s")
    return "\n".join(rows) + "\n"


def test_complete_hook_report_names_each_failure_by_node_id_and_redacts_the_profile():
    report = build_report(hook_text=hook_text([FAILED_A3, REFUSED_B2, FAILED_B2]), collection_text=COLLECT_TEXT)
    assert report["complete"] is True and report["source"] == "hook" and report["pytest_exit"] == 1
    assert list(report["failures"]) == [COLLECTION[3], COLLECTION[12]]
    assert report["failures"][COLLECTION[12]]["refused"] is True
    text = format_text(report)
    assert f"FAILURE FAILED {COLLECTION[3]} [call]" in text
    assert (f"FAILURE FAILED {COLLECTION[12]} [call] refused open "
            r"c:\users\<profile>\appdata\local\programs\python\python313\python.exe") in text
    assert "operator-name" not in text and "operator-name" not in json.dumps(report)
    assert "COUNTS" in text and "refused=1" in text
    # Without a baseline a red run stays red and a green run stays green.
    assert exit_status(report) == 1
    green = build_report(hook_text=hook_text([], exit_code=0))
    assert green["failures"] == {} and exit_status(green) == 0


def test_dots_only_log_maps_to_node_ids_only_when_every_percentage_fits():
    # The input problem: a run still going, no hook report yet, only letters and percentages.
    letters = "...F........E..."
    report = build_report(stdout_text=progress_log(letters), collection_text=COLLECT_TEXT,
                          hook_text=hook_text([FAILED_A3], complete=False))
    assert report["complete"] is False and report["source"] == "index"
    assert report["index_mapping"] == {"status": "consistent", "seen": 16, "total": 20}
    assert report["failures"][COLLECTION[3]]["outcome"] == "failed"
    assert report["failures"][COLLECTION[12]]["outcome"] == "error"
    assert all(info["phases"] == ["index"] for info in report["failures"].values())
    assert exit_status(report) == 2
    assert "QUALIFICATION incomplete pytest_exit=None source=index" in format_text(report)

    # A teardown error prints a second letter for one test; the percentages no longer fit, so nothing is mapped.
    shifted = progress_log("...F.E" + "." * 14)
    bad = shifted.replace("[ 40%]", "[ 35%]")
    report = build_report(stdout_text=bad, collection_text=COLLECT_TEXT)
    assert report["source"] == "none" and report["failures"] == {}
    assert report["index_mapping"]["status"] == "inconsistent"

    # More letters than collected items is also refused.
    report = build_report(stdout_text="." * 21 + "\n", collection_text=COLLECT_TEXT)
    assert report["source"] == "none"


def baseline_from(rows, *, exit_code=1, head="main-head"):
    return build_baseline(build_report(hook_text=hook_text(rows, exit_code=exit_code)), head=head)


def test_baseline_diff_separates_new_known_changed_fixed_and_not_run():
    gone = "tests/test_removed.py::test_old"
    base = baseline_from([FAILED_A3, FAILED_B2,
                          {"kind": "failed", "test": COLLECTION[5], "when": "call"},
                          {"kind": "failed", "test": gone, "when": "call"}])
    current = hook_text([FAILED_A3, REFUSED_B2, FAILED_B2, {"kind": "failed", "test": COLLECTION[7], "when": "setup"}])
    log = progress_log("...F...E....F.......")
    report = build_report(hook_text=current, stdout_text=log, collection_text=COLLECT_TEXT, baseline=base)
    assert report["pass_evidence"] == {"status": "consistent", "passed_nodes": 6, "trusted_positions": 7}
    assert report["baseline"] == "comparable" and report["baseline_head"] == "main-head"
    assert report["classes"] == {
        "new": [COLLECTION[7]], "known": [COLLECTION[3]], "changed": [COLLECTION[12]],
        "fixed": [COLLECTION[5]], "not_run": [gone], "baseline_unverified": [], "unclassified": [],
    }
    text = format_text(report)
    assert f"NEW ERROR {COLLECTION[7]} [setup]" in text
    assert f"KNOWN FAILED {COLLECTION[3]} [call]" in text
    assert f"CHANGED FAILED {COLLECTION[12]} [call] refused open" in text
    assert f"FIXED {COLLECTION[5]}" in text and f"NOT RUN {gone}" in text
    # Known failures never turn a red run green.
    known_only = build_report(hook_text=hook_text([FAILED_A3]), collection_text=COLLECT_TEXT, baseline=base)
    assert known_only["classes"]["new"] == [] and exit_status(known_only) == 1


def test_baseline_only_failure_needs_proof_of_full_execution():
    # Lead reproduction 5658d244 case 1: an interrupted summary-only run reported the old failure fixed.
    base = baseline_from([FAILED_A3])
    interrupted = hook_text([], exit_code=2)
    for collection in (None, COLLECT_TEXT):
        report = build_report(hook_text=interrupted, collection_text=collection, baseline=base)
        assert report["baseline"] == "comparable"
        assert report["classes"]["fixed"] == [] and report["classes"]["not_run"] == []
        assert report["classes"]["baseline_unverified"] == [COLLECTION[3]]
        assert f"BASELINE UNVERIFIED {COLLECTION[3]}" in format_text(report)
        assert exit_status(report) == 1  # still a red run
    # A normal finish without a collection cannot tell fixed from not run either.
    report = build_report(hook_text=hook_text([], exit_code=0), baseline=base)
    assert report["classes"]["baseline_unverified"] == [COLLECTION[3]] and report["classes"]["fixed"] == []
    assert exit_status(report) == 0
    # Other abnormal pytest exits are not full executions.
    for code in (3, 4, 5):
        report = build_report(hook_text=hook_text([], exit_code=code), collection_text=COLLECT_TEXT, baseline=base)
        assert report["classes"]["baseline_unverified"] == [COLLECTION[3]]
    # A normal finish with its collection is still no per-node proof; its pass letter is.
    report = build_report(hook_text=hook_text([], exit_code=0), collection_text=COLLECT_TEXT, baseline=base)
    assert report["classes"]["fixed"] == [] and report["classes"]["baseline_unverified"] == [COLLECTION[3]]
    report = build_report(hook_text=hook_text([], exit_code=0), stdout_text=progress_log("." * 20),
                          collection_text=COLLECT_TEXT, baseline=base)
    assert report["classes"]["fixed"] == [COLLECTION[3]] and report["classes"]["baseline_unverified"] == []
    # An interrupted run is never stored as a baseline.
    with pytest.raises(ReportInputError):
        baseline_from([FAILED_A3], exit_code=2)


FAILFAST_NODES = ["test_early_stop.py::test_first", "test_early_stop.py::test_second"]
FAILFAST_COLLECT = "\n".join(FAILFAST_NODES) + "\n\n2 tests collected in 0.01s\n"
FAILFAST_LOG = """F
================================== FAILURES ===================================
FAILED test_early_stop.py::test_first - assert False
!!!!!!!!!!!!!!!!!!!!!!!!!! stopping after 1 failures !!!!!!!!!!!!!!!!!!!!!!!!!!
1 failed in 0.10s
"""


def test_fail_fast_run_never_marks_the_unexecuted_test_fixed():
    # Lead reproduction c8763f30: pytest -x collected 2, failed the first, stopped with exit 1.
    base = baseline_from([{"kind": "failed", "test": FAILFAST_NODES[0], "when": "call"},
                          {"kind": "failed", "test": FAILFAST_NODES[1], "when": "call"}])
    hook = hook_text([{"kind": "failed", "test": FAILFAST_NODES[0], "when": "call"}], exit_code=1)
    for log in (None, FAILFAST_LOG):
        report = build_report(hook_text=hook, stdout_text=log, collection_text=FAILFAST_COLLECT, baseline=base)
        assert report["classes"]["known"] == [FAILFAST_NODES[0]]
        assert report["classes"]["fixed"] == [] and report["classes"]["baseline_unverified"] == [FAILFAST_NODES[1]]
        assert exit_status(report) == 1
    # The same run without the stop passes the second test: its pass letter is the evidence.
    ran = build_report(hook_text=hook, stdout_text="F.  [100%]\n1 failed, 1 passed in 0.2s\n",
                       collection_text=FAILFAST_COLLECT, baseline=base)
    assert ran["classes"]["fixed"] == [FAILFAST_NODES[1]]


@pytest.mark.parametrize("letter", ["s", "x", "X"])
def test_skip_and_xfail_letters_are_not_recovery(letter):
    base = baseline_from([FAILED_A3])
    log = progress_log("..." + letter + "." * 16)
    report = build_report(hook_text=hook_text([], exit_code=0), stdout_text=log, collection_text=COLLECT_TEXT,
                          baseline=base)
    assert report["classes"]["fixed"] == [] and report["classes"]["baseline_unverified"] == [COLLECTION[3]]


def test_pass_letters_after_an_error_or_against_the_hook_are_not_evidence():
    base = baseline_from([{"kind": "failed", "test": COLLECTION[5], "when": "call"}])
    # An E (possibly an extra teardown letter) makes every later position untrusted.
    report = build_report(hook_text=hook_text([{"kind": "failed", "test": COLLECTION[2], "when": "setup"}]),
                          stdout_text=progress_log("..E" + "." * 17), collection_text=COLLECT_TEXT, baseline=base)
    assert report["pass_evidence"]["trusted_positions"] == 2
    assert report["classes"]["baseline_unverified"] == [COLLECTION[5]]
    # An F on a node the hook report does not list means the log and the hook disagree: no evidence at all.
    report = build_report(hook_text=hook_text([], exit_code=1), stdout_text=progress_log("F" + "." * 19),
                          collection_text=COLLECT_TEXT, baseline=base)
    assert report["pass_evidence"]["status"] == "contradicts_hook"
    assert report["classes"]["baseline_unverified"] == [COLLECTION[5]]
    # A pass letter on a node the hook report lists as failed in call: no evidence either.
    report = build_report(hook_text=hook_text([FAILED_A3]), stdout_text=progress_log("." * 20),
                          collection_text=COLLECT_TEXT, baseline=base)
    assert report["pass_evidence"]["status"] == "contradicts_hook" and report["classes"]["fixed"] == []
    # A node id collected twice is ambiguous.
    twice = COLLECT_TEXT.replace(COLLECTION[19], COLLECTION[5])
    report = build_report(hook_text=hook_text([], exit_code=0), stdout_text=progress_log("." * 20),
                          collection_text=twice, baseline=base)
    assert report["classes"]["fixed"] == [] and report["classes"]["baseline_unverified"] == [COLLECTION[5]]


@pytest.mark.parametrize("missing", ["python", "executable", "allowed_roots", "blocked_roots", "all"])
def test_missing_environment_identity_is_unknown_and_incomparable(missing):
    # Lead reproduction 5658d244 case 2: two summaries without environment fields compared as comparable.
    fields = list(ROOTS) if missing == "all" else [missing]
    blank = {name: None for name in fields}
    current = hook_text([FAILED_A3], **blank)
    report = build_report(hook_text=current)
    assert report["environment_sha256"] is None
    with pytest.raises(ReportInputError):
        build_baseline(report, head="h")
    # Empty values count as missing too.
    empty = {name: ([] if name.endswith("roots") else "") for name in fields}
    assert build_report(hook_text=hook_text([FAILED_A3], **empty))["environment_sha256"] is None
    # Against a stored baseline, and against a forged baseline whose identity is also absent.
    for base in (baseline_from([FAILED_A3]),
                 {"schema": report_tool.BASELINE_SCHEMA, "environment_sha256": None, "failures": {}}):
        compared = build_report(hook_text=current, baseline=base)
        assert compared["baseline"] == "incomparable"
        assert compared["classes"]["unclassified"] == [COLLECTION[3]] and compared["classes"]["known"] == []
        assert exit_status(compared) == 2


def test_other_environment_is_incomparable_and_never_classified():
    base = baseline_from([FAILED_A3])
    other = hook_text([FAILED_A3, FAILED_B2],
                      allowed_roots=[r"c:\worktree", r"c:\users\another-account\appdata\local\temp"])
    report = build_report(hook_text=other, baseline=base)
    assert report["baseline"] == "incomparable"
    assert report["classes"]["unclassified"] == [COLLECTION[3], COLLECTION[12]]
    assert report["classes"]["new"] == [] and report["classes"]["known"] == []
    assert exit_status(report) == 2
    # An incomplete run is never classified against a baseline either.
    report = build_report(stdout_text=progress_log("...F"), collection_text=COLLECT_TEXT, baseline=base)
    assert report["classes"]["known"] == [] and report["classes"]["unclassified"] == [COLLECTION[3]]


def test_multiplicity_and_duplicate_node_ids_are_reported():
    rows = [{"kind": "failed", "test": COLLECTION[3], "when": "call"},
            {"kind": "failed", "test": COLLECTION[3], "when": "teardown"},
            {"kind": "collect_error", "test": "tests/test_broken.py"}]
    report = build_report(hook_text=hook_text(rows), collection_text=COLLECT_TEXT + COLLECTION[0] + "\n")
    assert report["failures"][COLLECTION[3]] == {"outcome": "failed", "phases": ["call", "teardown"], "reports": 2,
                                                  "refusals": [], "refused": False}
    assert report["failures"]["tests/test_broken.py"]["phases"] == ["collect"]
    assert report["duplicate_node_ids"] == [COLLECTION[0]]
    text = format_text(report)
    assert f"{COLLECTION[3]} [call,teardown] x2" in text and "DUPLICATE NODE IDS 1" in text


def test_baseline_needs_a_complete_hook_run_and_bad_input_fails_closed():
    with pytest.raises(ReportInputError):
        build_baseline(build_report(stdout_text=progress_log("...F"), collection_text=COLLECT_TEXT), head="h")
    with pytest.raises(ReportInputError):
        build_report(hook_text='{"kind": "failed", "test": "x::y", "when": "call"}\nnot json\n')
    with pytest.raises(ReportInputError):
        build_report()
    with pytest.raises(ReportInputError):
        build_report(hook_text=hook_text([]), baseline={"schema": "other"})
    # Two summary rows, or a summary that is not last, is not a complete run.
    twice = hook_text([], exit_code=0) + hook_text([FAILED_A3], exit_code=1)
    assert build_report(hook_text=twice)["complete"] is False


def test_cli_writes_and_uses_a_baseline_and_keeps_exit_meaning(tmp_path, capsys):
    hook = tmp_path / "full.jsonl"
    hook.write_text(hook_text([FAILED_A3], exit_code=1), encoding="utf-8")
    collect = tmp_path / "collect.txt"
    collect.write_text(COLLECT_TEXT, encoding="utf-8")
    base = tmp_path / "baseline.json"
    assert main(["--hook-report", str(hook), "--collection", str(collect), "--write-baseline", str(base),
                 "--head", "main-head"]) == 1
    capsys.readouterr()
    assert json.loads(base.read_text(encoding="utf-8"))["schema"] == report_tool.BASELINE_SCHEMA
    # Refuses to overwrite a baseline.
    assert main(["--hook-report", str(hook), "--write-baseline", str(base)]) == 3
    capsys.readouterr()

    current = tmp_path / "pr.jsonl"
    current.write_text(hook_text([FAILED_A3, FAILED_B2], exit_code=1), encoding="utf-8")
    assert main(["--hook-report", str(current), "--collection", str(collect), "--baseline", str(base)]) == 1
    out = capsys.readouterr().out
    assert f"NEW FAILED {COLLECTION[12]} [call]" in out and f"KNOWN FAILED {COLLECTION[3]} [call]" in out
    assert main(["--hook-report", str(current), "--baseline", str(base), "--format", "json"]) == 1
    assert json.loads(capsys.readouterr().out)["counts"]["new"] == 1

    # A missing hook report (run still going) falls back to the log and reports incomplete.
    log = tmp_path / "run.stdout.log"
    log.write_text(progress_log("...F"), encoding="utf-8")
    assert main(["--hook-report", str(tmp_path / "absent.jsonl"), "--stdout", str(log),
                 "--collection", str(collect)]) == 2
    assert "source=index" in capsys.readouterr().out
    bad = tmp_path / "bad.jsonl"
    bad.write_text("not json\n", encoding="utf-8")
    assert main(["--hook-report", str(bad)]) == 3
