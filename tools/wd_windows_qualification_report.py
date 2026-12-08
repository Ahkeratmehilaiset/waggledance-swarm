#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Report a Windows qualification run by pytest node id and compare it with a per-account baseline.

Read-only. Inputs are the artifacts a qualification run already leaves:

* ``--hook-report``: the D15 measurement hook JSONL (``failed``, ``collect_error``,
  ``refused`` rows and one final ``summary`` row). Written only when pytest ends,
  so its summary row is the completion proof and the source of real node ids.
* ``--stdout``: the ``pytest -q`` progress log (dots and letters only).
* ``--collection``: ``pytest --collect-only -q`` output for the same head and arguments.

With a complete hook report every failure line names its node id. Without one
(a run still going, or a lost report) the progress log is mapped onto the
collection by index, but only when every progress percentage is consistent with
the collection size; such lines are marked ``index`` because a teardown error
adds a second letter for one test and can shift later positions.

``--baseline`` compares with an earlier complete run of the same environment
(same interpreter, version and hook roots; the account shows only through its
roots and is kept as a hash). A different or unknown environment (any identity
field missing on either side) is ``incomparable``: the failures are still listed,
never classified as new or known. A baseline failure absent now counts as
``fixed`` only when this run's progress log shows a pass letter for that node
(see ``pass_evidence``), and as ``not_run`` only when this run's collection does
not list it; otherwise it stays ``baseline_unverified``.
``--write-baseline`` stores a complete, normally finished run as the baseline. Paths in refusal rows are redacted below
``C:\\Users\\<profile>``.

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
                node(test)["refusals"].append(
                    f"{row.get('event', 'unknown')} {redact_path(str(row.get('path', '')))}")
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
    return {"outcome": outcome, "phases": sorted(set(phases)) or ["collect"], "reports": max(len(phases), 1),
            "refusals": info["refusals"][:3], "refused": bool(info["refusals"])}


def parse_progress(text: str) -> dict[str, Any]:
    """Progress letters and percentages of a ``pytest -q`` log; a trailing line without a percentage is partial."""
    lines, partial, final = [], "", None
    for raw in text.splitlines():
        line = raw.rstrip()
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
    return {"lines": lines, "partial": partial, "final": final}


def map_progress(progress: dict[str, Any], collection: list[str]) -> dict[str, Any]:
    """Map F and E letters onto collection node ids when every percentage fits the collection size."""
    total = len(collection)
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
                                               "refusals": [], "refused": False})
            entry["reports"] += 1
    return {"status": "consistent", "failures": failures, "seen": len(letters), "total": total}


def pass_evidence(progress: dict[str, Any] | None, collection: list[str] | None,
                  failures: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Node ids the progress log shows as passed ('.'), the only positive per-node evidence of a recovery.

    Used only where it is unambiguous: the log must map consistently onto the collection, every position
    up to the first E letter (a teardown error adds an extra E and shifts what follows), no F there may
    fall on a node the hook report does not list, and no node the hook report lists as failed in setup or
    call may show as passed. Skipped, xfail and xpass letters, positions after the run stopped (-x,
    interrupt) and node ids collected twice are never evidence.
    """
    if progress is None or collection is None:
        return {"status": "unavailable", "passed": set(), "trusted_positions": 0}
    mapping = map_progress(progress, collection)
    if mapping["status"] != "consistent":
        return {"status": "inconsistent", "passed": set(), "trusted_positions": 0}
    letters = "".join(chunk for chunk, _ in progress["lines"]) + progress["partial"]
    cutoff = letters.find("E")
    cutoff = len(letters) if cutoff < 0 else cutoff
    counts = Counter(collection)
    passed = set()
    for index in range(cutoff):
        test, letter = collection[index], letters[index]
        if letter == "F" and test not in failures:
            return {"status": "contradicts_hook", "passed": set(), "trusted_positions": 0}
        if letter == "." and set(failures.get(test, {}).get("phases", [])) & {"setup", "call", "collect"}:
            return {"status": "contradicts_hook", "passed": set(), "trusted_positions": 0}
        if letter == "." and counts[test] == 1:
            passed.add(test)
    return {"status": "consistent", "passed": passed, "trusted_positions": cutoff}


def _environment_label(current: str | None, baseline: dict[str, Any] | None) -> str:
    if baseline is None:
        return "none"
    known = baseline.get("environment_sha256")
    if current is None or not isinstance(known, str) or not known or known != current:
        return "incomparable"
    return "comparable"


def build_report(*, hook_text: str | None = None, stdout_text: str | None = None,
                 collection_text: str | None = None, baseline: dict[str, Any] | None = None) -> dict[str, Any]:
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
    classes: dict[str, list[str]] = {"new": [], "known": [], "changed": [], "fixed": [], "not_run": [],
                                     "baseline_unverified": [], "unclassified": []}
    # A baseline failure absent now is fixed only with a pass letter for that node in this run's log, and
    # not run only when this run's collection does not list it; anything else stays baseline_unverified.
    # A normal pytest exit is not taken to mean every collected test ran (-x, -k, skips).
    evidence = pass_evidence(progress, collection, failures) if complete else None
    if env_label == "comparable" and complete:
        known = baseline["failures"]
        collected = set(collection) if collection is not None else set()
        for test, info in failures.items():
            if test not in known:
                classes["new"].append(test)
            elif (known[test].get("outcome"), known[test].get("refused")) != (info["outcome"], info["refused"]):
                classes["changed"].append(test)
            else:
                classes["known"].append(test)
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
            "status": evidence["status"], "passed_nodes": len(evidence["passed"]),
            "trusted_positions": evidence["trusted_positions"]},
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
    label = {test: name.upper() for name, tests in report["classes"].items() for test in tests}
    for test, info in report["failures"].items():
        prefix = label.get(test, "UNCLASSIFIED")
        if prefix == "UNCLASSIFIED":
            prefix = "FAILURE"
        text = f"{prefix} {info['outcome'].upper()} {test} [{','.join(info['phases'])}]"
        if info["reports"] > 1:
            text += f" x{info['reports']}"
        if info["refusals"]:
            text += " refused " + "; ".join(info["refusals"])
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
