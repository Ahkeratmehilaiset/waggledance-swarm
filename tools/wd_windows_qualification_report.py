#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Report a Windows qualification run by pytest node id and compare it with a per-account baseline.

Read-only. Inputs are the artifacts a qualification run already leaves:

* ``--hook-report``: the D15 measurement hook JSONL (``failed``, ``collect_error``,
  ``refused`` rows and one final ``summary`` row). Written only when pytest ends,
  so its summary row is the completion proof and the source of real node ids.
* ``--stdout``: the ``pytest -q`` progress log (dots and letters only).
* ``--collection``: ``pytest --collect-only -q`` output for the same head and arguments.
* ``--node-results`` (optional): per-node results of the same run, either a log
  of a run started with ``-rA`` or its ``--junitxml`` file. The ``short test
  summary info`` section of ``--stdout`` is read the same way when present. Only
  ``PASSED <node id>`` summary lines prove a pass; JUnit adds failure, error and
  skip results but cannot prove a pass on its own (a non-strict XPASS looks the
  same), so run with ``-rA``.

With a complete hook report every failure line names its node id. Without one
(a run still going, or a lost report) the progress log is mapped onto the
collection by index, but only when every progress percentage is consistent with
the collection size and no pytest-xdist marker is present; such lines are marked
``index`` and never classified, because their order is an assumption (a teardown
error adds a second letter, and a missing xdist banner does not prove a serial run).

``--baseline`` compares with an earlier complete run of the same environment
(same interpreter, version and hook roots; the account shows only through its
roots and is kept as a hash). A different or unknown environment (any identity
field missing on either side) is ``incomparable``: the failures are still listed,
never classified as new or known. A node failing in both runs is ``known`` only
with the same outcome and the same set of redacted refusal details (compared as
one digest); otherwise ``changed``, or ``known_unverified`` when the baseline has
no usable digest (older baselines). A baseline failure absent now counts as
``fixed`` only with node-bound proof that this node passed in this run (a
``PASSED <node id>`` summary line and no other result for it; progress dots carry
no node id and are never used, see ``pass_evidence``), and as ``not_run`` only
when this run's collection does not list it; otherwise it stays
``baseline_unverified``. ``--write-baseline`` stores a complete, normally finished
run as the baseline. Paths in refusal rows are redacted below ``C:\\Users\\<profile>``.

Exit status keeps the run's meaning: 0 only for a complete run whose pytest exit
was 0; 1 for a complete run whose pytest exit was not 0 (whatever the baseline
says, so known failures never turn a red run green); 2 for an incomplete run or
an incomparable baseline; 3 for unusable input.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

REPORT_SCHEMA = "wd.windows-qualification-report.v1"
BASELINE_SCHEMA = "wd.windows-qualification-baseline.v1"
MAX_INPUT_BYTES = 64 * 1024 * 1024
PROGRESS = re.compile(r"^([.FEsxX]+)\s+\[\s*(\d{1,3})%\]\s*$")
PARTIAL = re.compile(r"^([.FEsxX]+)\s*$")
SECTION = re.compile(r"^=+ .* =+$")
JUNIT_NO_FAILURE = "junit_no_failure"
SUMMARY_LINE = re.compile(r"^(PASSED|FAILED|ERROR|XFAIL|XPASS) (.+)$")
# pytest-xdist prints these; its progress letters come in completion order, not collection order.
PARALLEL = re.compile(r"^(bringing up nodes|created: \d+/\d+ workers?|\d+ workers? \[|\[gw\d+\])")
PROFILE = re.compile(r"^([a-z]:\\users\\)[^\\]+", re.IGNORECASE)
FAIL_LETTERS = {"F": "failed", "E": "error"}
# pytest exit codes after which every collected test ran: 0 all passed, 1 some failed.
# 2 interrupted, 3 internal error, 4 usage error and 5 nothing collected are not full executions.
FULL_EXECUTION_EXITS = frozenset({0, 1})


class ReportInputError(ValueError):
    """An input cannot be used. The report never guesses around it."""


def _read_text(path: Path) -> str:
    data = Path(path).read_bytes()
    if len(data) > MAX_INPUT_BYTES:
        raise ReportInputError(f"{path} is larger than {MAX_INPUT_BYTES} bytes")
    return data.decode("utf-8-sig", errors="replace")


def redact_path(path: str) -> str:
    return PROFILE.sub(lambda m: m.group(1) + "<profile>", path)


def parse_collection(text: str) -> list[str]:
    """Node ids in collection order from ``pytest --collect-only -q`` output."""
    ids = [line.strip() for line in text.splitlines() if "::" in line and not line.startswith((" ", "<"))]
    if not ids:
        raise ReportInputError("collection lists no node ids")
    return ids


def parse_hook_report(text: str) -> dict[str, Any]:
    """Per-node failures and refusals from a D15 hook report; complete only with one final summary row."""
    rows = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ReportInputError(f"hook report line {number} is not JSON") from exc
        if not isinstance(row, dict) or not isinstance(row.get("kind"), str):
            raise ReportInputError(f"hook report line {number} has no kind")
        rows.append(row)
    summaries = [index for index, row in enumerate(rows) if row["kind"] == "summary"]
    complete = summaries == [len(rows) - 1] if rows else False
    summary = rows[-1] if complete else None
    nodes: dict[str, dict[str, Any]] = {}

    def node(test: Any) -> dict[str, Any]:
        if not isinstance(test, str) or not test:
            raise ReportInputError("hook report row has no test id")
        return nodes.setdefault(test, {"phases": [], "refusals": [], "collect_error": False})

    for row in rows:
        kind = row["kind"]
        if kind == "failed":
            when = row.get("when") if row.get("when") in ("setup", "call", "teardown") else "unknown"
            node(row.get("test"))["phases"].append(when)
        elif kind == "collect_error":
            node(row.get("test"))["collect_error"] = True
        elif kind == "refused":
            test = row.get("test")
            if isinstance(test, str) and "::" in test:
                event = row.get("event") if isinstance(row.get("event"), str) and row.get("event") else "unknown"
                node(test)["refusals"].append(f"{event} {redact_path(str(row.get('path', '')))}".casefold())
    failures = {test: info for test, info in nodes.items() if info["phases"] or info["collect_error"]}
    environment = None
    pytest_exit = None
    if summary is not None:
        if type(summary.get("exit")) is int:
            pytest_exit = summary["exit"]
        environment = environment_identity(summary)
    return {"complete": complete, "pytest_exit": pytest_exit, "environment_sha256": environment,
            "python": summary.get("python") if summary else None,
            "failures": {test: _outcome(info) for test, info in failures.items()},
            "refused_outside_failures": sorted(t for t, i in nodes.items() if i["refusals"] and t not in failures)}


def _roots(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not value or not all(isinstance(r, str) and r for r in value):
        return None
    return sorted(r.lower() for r in value)


def environment_identity(summary: dict[str, Any]) -> str | None:
    """Hash of interpreter, version and hook roots; None (unknown) when any part is missing or malformed."""
    python, executable = summary.get("python"), summary.get("executable")
    allowed, blocked = _roots(summary.get("allowed_roots")), _roots(summary.get("blocked_roots"))
    if not (isinstance(python, str) and python and isinstance(executable, str) and executable
            and allowed is not None and blocked is not None):
        return None
    fingerprint = {"python": python, "executable": executable.lower(), "allowed_roots": allowed,
                   "blocked_roots": blocked}
    return hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()


def _outcome(info: dict[str, Any]) -> dict[str, Any]:
    phases = info["phases"]
    outcome = "failed" if "call" in phases else "error"
    # Refusal details are compared as one digest of the whole sorted, de-duplicated, case-folded and
    # redacted set, so order, repeats and the three-item display cut never change the comparison.
    details = sorted(set(info["refusals"]))
    digest = (hashlib.sha256(json.dumps(details).encode()).hexdigest() if details else None)
    return {"outcome": outcome, "phases": sorted(set(phases)) or ["collect"], "reports": max(len(phases), 1),
            "refusals": details[:3], "refusal_count": len(details), "refusal_sha256": digest,
            "refused": bool(details)}


def compare_failure(old: Any, new: dict[str, Any]) -> str:
    """known, changed or known_unverified for a node failing in both the baseline and this run.

    A baseline entry without a usable refusal digest (older baselines kept only a flag and three
    details) cannot show that the same refusals happened, so a refused node is never called known then.
    """
    if not isinstance(old, dict) or not isinstance(old.get("outcome"), str) or type(old.get("refused")) is not bool:
        return "known_unverified"
    if old["outcome"] != new["outcome"] or old["refused"] != new["refused"]:
        return "changed"
    if not new["refused"]:
        return "known"
    digest = old.get("refusal_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return "known_unverified"
    return "known" if digest == new["refusal_sha256"] else "changed"


def parse_progress(text: str) -> dict[str, Any]:
    """Progress letters and percentages of a ``pytest -q`` log; a trailing line without a percentage is partial."""
    lines, partial, final, parallel = [], "", None, False
    for raw in text.splitlines():
        line = raw.rstrip()
        parallel |= bool(PARALLEL.match(line))
        match = PROGRESS.match(line)
        if match:
            if partial:
                raise ReportInputError("a partial progress line is followed by more progress")
            lines.append((match.group(1), int(match.group(2))))
            continue
        match = PARTIAL.match(line)
        if match and not final:
            partial = match.group(1)
            continue
        if re.match(r"^=*\s*\d+ (passed|failed|error|errors|skipped|deselected)", line.strip()) or re.search(
                r"\b(passed|failed)\b.* in [\d.]+s", line):
            final = line.strip().strip("= ")
    return {"lines": lines, "partial": partial, "final": final, "parallel": parallel}


def map_progress(progress: dict[str, Any], collection: list[str]) -> dict[str, Any]:
    """Map F and E letters onto collection node ids when every percentage fits the collection size.

    The order is an assumption that cannot be proven from the log (a missing xdist banner does not prove
    a serial run), so mapped lines are only a listing for an incomplete run and are never classified or
    used as pass evidence. A log with an xdist marker is not mapped at all.
    """
    total = len(collection)
    if progress["parallel"]:
        return {"status": "parallel", "failures": {}, "seen": 0, "total": total}
    seen = 0
    for letters, percent in progress["lines"]:
        seen += len(letters)
        if seen > total or seen * 100 // total != percent:
            return {"status": "inconsistent", "failures": {}, "seen": seen, "total": total}
    letters = "".join(chunk for chunk, _ in progress["lines"]) + progress["partial"]
    if len(letters) > total:
        return {"status": "inconsistent", "failures": {}, "seen": len(letters), "total": total}
    failures: dict[str, dict[str, Any]] = {}
    for index, letter in enumerate(letters):
        if letter in FAIL_LETTERS:
            test = collection[index]
            entry = failures.setdefault(test, {"outcome": FAIL_LETTERS[letter], "phases": ["index"], "reports": 0,
                                               "refusals": [], "refusal_count": 0, "refusal_sha256": None,
                                               "refused": False})
            entry["reports"] += 1
    return {"status": "consistent", "failures": failures, "seen": len(letters), "total": total}


def parse_summary_results(text: str) -> dict[str, set[str]]:
    """Node-bound outcomes from the ``short test summary info`` section of a run started with ``-rA``.

    Only that section is read (captured test output appears in earlier sections), and only lines of the
    form ``PASSED <node id>`` or ``FAILED|ERROR|XFAIL|XPASS <node id>[ - message]``. ``SKIPPED`` lines name
    a file and line, not a node, and are ignored.
    """
    outcomes: dict[str, set[str]] = {}
    inside = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if SECTION.match(line):
            inside = "short test summary info" in line
            continue
        if not inside:
            continue
        match = SUMMARY_LINE.match(line)
        if not match:
            continue
        word, rest = match.group(1), match.group(2)
        node = rest if word == "PASSED" else rest.split(" - ", 1)[0]
        if "::" in node:
            outcomes.setdefault(node, set()).add(word.lower())
    return outcomes


def junit_key(node_id: str) -> tuple[str, str]:
    """The (classname, name) pytest's junitxml writes for a node id (``mangle_test_address``, no prefix)."""
    path, bracket, params = node_id.partition("[")
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] += bracket + params
    return ".".join(names[:-1]), names[-1]


def parse_junit_results(text: str, collection: list[str]) -> tuple[dict[str, set[str]], bool]:
    """Node-bound outcomes from a ``--junitxml`` file, mapped back onto the collection.

    Returns the outcomes and whether every test case mapped to exactly one collected node.
    """
    import xml.etree.ElementTree as ElementTree

    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as exc:
        raise ReportInputError("node results are neither JUnit XML nor a pytest log") from exc
    by_key: dict[tuple[str, str], list[str]] = {}
    for node in collection:
        by_key.setdefault(junit_key(node), []).append(node)
    outcomes: dict[str, set[str]] = {}
    mapped = True
    for case in root.iter("testcase"):
        nodes = by_key.get((case.get("classname", ""), case.get("name", "")), [])
        if len(nodes) != 1:
            mapped = False
            continue
        kinds = {child.tag for child in case} & {"failure", "error", "skipped"}
        # pytest writes a non-strict XPASS exactly like a pass, so a bare test case is only "no failure seen".
        outcomes.setdefault(nodes[0], set()).update(kinds or {JUNIT_NO_FAILURE})
    return outcomes, mapped


def pass_evidence(sources: list[dict[str, set[str]]], collection: list[str] | None,
                  failures: dict[str, dict[str, Any]], *, mapped: bool = True) -> dict[str, Any]:
    """Node ids with node-bound proof of a pass in this run, the only evidence a baseline failure is fixed.

    Progress dots are never used: they carry no node id, and under pytest-xdist their order is the order
    tests finished, not the collection order. A node counts as passed only with an explicit
    ``PASSED <node id>`` summary line and no other result for it in any source; a JUnit test case without
    failure, error or skipped is accepted alongside but never alone, because pytest writes a non-strict
    XPASS the same way. JUnit failure, error and skipped entries always disqualify. All evidence is void
    when a source names a node outside the collection, when a JUnit test case maps to no or several
    collected nodes, or when a passed node is a setup or call failure in the hook report: then the sources
    do not belong to this run.
    """
    if not sources:
        return {"status": "unavailable", "passed": set()}
    merged: dict[str, set[str]] = {}
    for source in sources:
        for node, kinds in source.items():
            merged.setdefault(node, set()).update(kinds)
    counts = Counter(collection or [])
    if not mapped or (collection is not None and any(node not in counts for node in merged)):
        return {"status": "contradicts_collection", "passed": set()}
    passed = {node for node, kinds in merged.items() if "passed" in kinds and kinds <= {"passed", JUNIT_NO_FAILURE}}
    if any(set(failures.get(node, {}).get("phases", [])) & {"setup", "call", "collect"} for node in passed):
        return {"status": "contradicts_hook", "passed": set()}
    if collection is not None:
        passed = {node for node in passed if counts[node] == 1}
    return {"status": "consistent", "passed": passed}


def _environment_label(current: str | None, baseline: dict[str, Any] | None) -> str:
    if baseline is None:
        return "none"
    known = baseline.get("environment_sha256")
    if current is None or not isinstance(known, str) or not known or known != current:
        return "incomparable"
    return "comparable"


def build_report(*, hook_text: str | None = None, stdout_text: str | None = None,
                 collection_text: str | None = None, baseline: dict[str, Any] | None = None,
                 node_results_text: str | None = None) -> dict[str, Any]:
    if baseline is not None and (not isinstance(baseline, dict) or baseline.get("schema") != BASELINE_SCHEMA
                                 or not isinstance(baseline.get("failures"), dict)):
        raise ReportInputError("baseline is not a windows qualification baseline")
    collection = parse_collection(collection_text) if collection_text is not None else None
    hook = parse_hook_report(hook_text) if hook_text is not None else None
    progress = parse_progress(stdout_text) if stdout_text is not None else None
    if hook is None and progress is None:
        raise ReportInputError("give a hook report or a progress log")

    if hook is not None and hook["complete"]:
        source, failures, complete = "hook", hook["failures"], True
        mapping = None
    elif progress is not None and collection is not None:
        mapping = map_progress(progress, collection)
        source, failures, complete = "index", mapping["failures"], False
        if mapping["status"] != "consistent":
            source = "none"
    else:
        source, failures, complete, mapping = "none", {}, False, None
    environment = hook["environment_sha256"] if hook is not None else None
    env_label = _environment_label(environment, baseline)

    duplicates = sorted(t for t, n in Counter(collection or []).items() if n > 1)
    classes: dict[str, list[str]] = {"new": [], "known": [], "changed": [], "known_unverified": [], "fixed": [],
                                     "not_run": [], "baseline_unverified": [], "unclassified": []}
    # A baseline failure absent now is fixed only with node-bound proof that this node passed in this run,
    # and not run only when this run's collection does not list it; anything else stays
    # baseline_unverified. Neither a normal exit nor progress dots say which nodes ran (-x, skips, xdist).
    evidence = None
    if complete:
        sources, mapped = [], True
        if stdout_text is not None:
            sources.append(parse_summary_results(stdout_text))
        if node_results_text is not None:
            if node_results_text.lstrip().startswith("<"):
                if collection is None:
                    raise ReportInputError("JUnit node results need the run's collection to recover node ids")
                junit, mapped = parse_junit_results(node_results_text, collection)
                sources.append(junit)
            else:
                sources.append(parse_summary_results(node_results_text))
        evidence = pass_evidence([s for s in sources if s], collection, failures, mapped=mapped)
    if env_label == "comparable" and complete:
        known = baseline["failures"]
        collected = set(collection) if collection is not None else set()
        for test, info in failures.items():
            classes["new" if test not in known else compare_failure(known[test], info)].append(test)
        for test in known:
            if test not in failures:
                if collection is not None and test not in collected:
                    classes["not_run"].append(test)
                elif evidence is not None and test in evidence["passed"]:
                    classes["fixed"].append(test)
                else:
                    classes["baseline_unverified"].append(test)
    else:
        classes["unclassified"] = list(failures)
    for value in classes.values():
        value.sort()

    return {
        "schema": REPORT_SCHEMA,
        "complete": complete,
        "pytest_exit": hook["pytest_exit"] if hook is not None and hook["complete"] else None,
        "source": source,
        "index_mapping": None if mapping is None else {k: mapping[k] for k in ("status", "seen", "total")},
        "pass_evidence": None if evidence is None else {
            "status": evidence["status"], "passed_nodes": len(evidence["passed"])},
        "final_line": progress["final"] if progress is not None else None,
        "environment_sha256": environment,
        "baseline": env_label,
        "baseline_head": baseline.get("head") if baseline else None,
        "failures": {test: failures[test] for test in sorted(failures)},
        "classes": classes,
        "duplicate_node_ids": duplicates,
        "refused_outside_failures": hook["refused_outside_failures"] if hook is not None else [],
        "counts": {name: len(value) for name, value in classes.items()} | {
            "failures": len(failures), "refused": sum(1 for f in failures.values() if f["refused"])},
    }


def build_baseline(report: dict[str, Any], *, head: str | None) -> dict[str, Any]:
    if not report["complete"] or report["source"] != "hook" or report["environment_sha256"] is None:
        raise ReportInputError("a baseline needs a complete run with its hook report and a known environment")
    if report["pytest_exit"] not in FULL_EXECUTION_EXITS:
        raise ReportInputError("a baseline needs a run that pytest finished normally (exit 0 or 1)")
    return {"schema": BASELINE_SCHEMA, "head": head, "environment_sha256": report["environment_sha256"],
            "pytest_exit": report["pytest_exit"], "failures": report["failures"]}


def exit_status(report: dict[str, Any]) -> int:
    if not report["complete"] or report["baseline"] == "incomparable":
        return 2
    return 0 if report["pytest_exit"] == 0 else 1


def format_text(report: dict[str, Any], *, limit: int = 200) -> str:
    head = (f"QUALIFICATION {'complete' if report['complete'] else 'incomplete'} "
            f"pytest_exit={report['pytest_exit']} source={report['source']} baseline={report['baseline']}"
            f" env={(report['environment_sha256'] or 'unknown')[:12]}")
    if report["index_mapping"]:
        mapping = report["index_mapping"]
        head += f" index={mapping['status']} {mapping['seen']}/{mapping['total']}"
    if report.get("pass_evidence"):
        head += f" pass_evidence={report['pass_evidence']['status']}"
    lines = [head]
    label = {test: name.upper().replace("_", " ") for name, tests in report["classes"].items() for test in tests}
    for test, info in report["failures"].items():
        prefix = label.get(test, "UNCLASSIFIED")
        if prefix == "UNCLASSIFIED":
            prefix = "FAILURE"
        text = f"{prefix} {info['outcome'].upper()} {test} [{','.join(info['phases'])}]"
        if info["reports"] > 1:
            text += f" x{info['reports']}"
        if info["refusals"]:
            text += " refused " + "; ".join(info["refusals"])
            if info.get("refusal_count", 0) > len(info["refusals"]):
                text += f" (+{info['refusal_count'] - len(info['refusals'])} more)"
        lines.append(text)
    for name in ("fixed", "not_run", "baseline_unverified"):
        lines.extend(f"{name.upper().replace('_', ' ')} {test}" for test in report["classes"][name])
    if len(lines) > limit + 1:
        lines = lines[:limit + 1] + [f"... {len(lines) - limit - 1} more lines in the JSON report"]
    lines.append("COUNTS " + " ".join(f"{k}={v}" for k, v in report["counts"].items()))
    if report["duplicate_node_ids"]:
        lines.append(f"DUPLICATE NODE IDS {len(report['duplicate_node_ids'])}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--hook-report", type=Path)
    parser.add_argument("--stdout", type=Path)
    parser.add_argument("--collection", type=Path)
    parser.add_argument("--node-results", type=Path,
                        help="per-node results of the same run: a pytest -rA log (PASSED lines prove a pass) "
                             "or a --junitxml file (failures and skips only; never proves a pass alone)")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--write-baseline", type=Path)
    parser.add_argument("--head", help="head recorded in a written baseline")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--max-lines", type=int, default=200)
    args = parser.parse_args(argv)
    try:
        baseline = json.loads(_read_text(args.baseline)) if args.baseline else None
        report = build_report(
            hook_text=_read_text(args.hook_report) if args.hook_report and args.hook_report.exists() else None,
            stdout_text=_read_text(args.stdout) if args.stdout else None,
            collection_text=_read_text(args.collection) if args.collection else None,
            baseline=baseline,
            node_results_text=_read_text(args.node_results) if args.node_results else None,
        )
        if args.write_baseline:
            if args.write_baseline.exists():
                raise ReportInputError("the baseline file exists; write a new one")
            args.write_baseline.write_text(json.dumps(build_baseline(report, head=args.head), indent=1,
                                                      sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(f"wd_windows_qualification_report: {exc}", file=sys.stderr)
        return 3
    print(json.dumps(report, indent=1, sort_keys=True) if args.format == "json"
          else format_text(report, limit=args.max_lines))
    return exit_status(report)


if __name__ == "__main__":
    sys.exit(main())
