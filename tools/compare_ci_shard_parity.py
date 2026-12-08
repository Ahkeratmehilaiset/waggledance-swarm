"""Fail-closed comparator for same-head serial vs sharded pytest CI artifacts.

Compares exact collected node IDs (with multiplicity), executed node IDs (with
multiplicity), complete per-execution (when, outcome) phase sequences, pytest 9
SubtestReport outcomes, and the finite Mind release scope between a serial run
and an N-shard run on the same commit SHA and Python version.
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
import re
import sys
from typing import Any

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


def _load_collected(folder: Path, scope: str) -> tuple[collections.Counter[str] | None, str | None]:
    json_path = folder / f"{scope}-collected.json"
    if json_path.is_file():
        data = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            return None, f"{json_path} is not a JSON list of strings"
        return collections.Counter(data), None
    txt_path = folder / f"{scope}-collected.txt"
    if txt_path.is_file():
        lines = [line for line in txt_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return collections.Counter(lines), None
    return None, f"missing {scope}-collected.json (or .txt) in {folder}"


def _load_serial_meta(folder: Path) -> tuple[dict[str, Any], list[str]]:
    problems: list[str] = []
    meta_file = folder / "meta.json"
    if meta_file.is_file():
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data, problems
        problems.append(f"serial meta.json in {folder} is not a JSON object")
        return {}, problems
    runner_file = folder / "runner.txt"
    if runner_file.is_file():
        rec: dict[str, Any] = {}
        for line in runner_file.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                rec[k.strip()] = v.strip()
            elif line.startswith("Python "):
                parts = line.split()[1].split(".")
                if len(parts) >= 2:
                    rec.setdefault("python_version", f"{parts[0]}.{parts[1]}")
        meta: dict[str, Any] = {
            "head": rec.get("head"),
            "python_version": rec.get("python_version"),
            "pytest_exit_tests": int(rec["pytest_exit_tests"]) if "pytest_exit_tests" in rec else None,
            "pytest_exit_mind": int(rec["pytest_exit_mind"]) if "pytest_exit_mind" in rec else None,
            "elapsed_seconds_tests": float(rec["elapsed_seconds_tests"]) if "elapsed_seconds_tests" in rec else None,
            "elapsed_seconds_mind": float(rec["elapsed_seconds_mind"]) if "elapsed_seconds_mind" in rec else None,
        }
        return meta, problems
    problems.append(f"serial directory {folder} missing meta.json and runner.txt")
    return {}, problems


def _parse_reports(
    report_file: Path,
    label: str,
) -> tuple[
    collections.Counter[str],
    dict[str, list[tuple[tuple[str, str], ...]]],
    dict[str, list[tuple[str, str]]],
    collections.Counter[str],
    collections.Counter[str],
    list[str],
]:
    problems: list[str] = []
    runs: dict[str, list[list[tuple[str, str]]]] = collections.defaultdict(list)
    subtests: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    subtest_counts: collections.Counter[str] = collections.Counter()

    if not report_file.is_file():
        return collections.Counter(), {}, {}, collections.Counter(), subtest_counts, [f"{label}: missing {report_file}"]

    for line_no, line in enumerate(report_file.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(f"{label}: invalid JSON on line {line_no}: {exc}")
            continue
        nodeid = entry.get("nodeid")
        when = entry.get("when")
        outcome = entry.get("outcome")
        if not (isinstance(nodeid, str) and isinstance(when, str) and isinstance(outcome, str)):
            problems.append(f"{label}: malformed report entry on line {line_no}")
            continue
        if entry.get("subtest"):
            subtests[nodeid].append((when, outcome))
            subtest_counts[outcome] += 1
            continue
        if when == "setup" or not runs[nodeid]:
            runs[nodeid].append([])
        runs[nodeid][-1].append((when, outcome))

    incomplete: list[tuple[str, list[tuple[str, str]]]] = []
    outcomes: collections.Counter[str] = collections.Counter()
    normalized_phases: dict[str, list[tuple[tuple[str, str], ...]]] = {}

    for nodeid, executions in runs.items():
        norm_execs: list[tuple[tuple[str, str], ...]] = []
        for phases in executions:
            whens = [w for w, _ in phases]
            setup = [o for w, o in phases if w == "setup"]
            ok_phases = (
                whens.count("setup") == 1
                and whens.count("teardown") == 1
                and whens[0] == "setup"
                and whens[-1] == "teardown"
                and whens.count("call") == (1 if setup == ["passed"] else 0)
            )
            if not ok_phases:
                incomplete.append((nodeid, phases))
            elif any(o not in ("passed", "skipped") for _, o in phases):
                outcomes["failed"] += 1
            elif any(o == "skipped" for _, o in phases):
                outcomes["skipped"] += 1
            else:
                outcomes["passed"] += 1
            norm_execs.append(tuple(phases))
        normalized_phases[nodeid] = sorted(norm_execs)

    if incomplete:
        problems.append(f"{label}: {len(incomplete)} tests with incomplete phase evidence, e.g. {incomplete[:10]}")

    executed = collections.Counter({nodeid: len(items) for nodeid, items in runs.items()})
    sorted_subtests = {nodeid: sorted(entries) for nodeid, entries in subtests.items()}
    return executed, normalized_phases, sorted_subtests, outcomes, subtest_counts, problems


def _merge_phase_maps(
    target_phases: dict[str, list[tuple[tuple[str, str], ...]]],
    src_phases: dict[str, list[tuple[tuple[str, str], ...]]],
    target_subtests: dict[str, list[tuple[str, str]]],
    src_subtests: dict[str, list[tuple[str, str]]],
) -> None:
    for nodeid, execs in src_phases.items():
        target_phases.setdefault(nodeid, []).extend(execs)
        target_phases[nodeid].sort()
    for nodeid, entries in src_subtests.items():
        target_subtests.setdefault(nodeid, []).extend(entries)
        target_subtests[nodeid].sort()


def _compare_scope(
    scope: str,
    serial_collected: collections.Counter[str],
    serial_executed: collections.Counter[str],
    serial_phases: dict[str, list[tuple[tuple[str, str], ...]]],
    serial_subtests: dict[str, list[tuple[str, str]]],
    sharded_collected: collections.Counter[str],
    sharded_executed: collections.Counter[str],
    sharded_phases: dict[str, list[tuple[tuple[str, str], ...]]],
    sharded_subtests: dict[str, list[tuple[str, str]]],
) -> list[str]:
    problems: list[str] = []
    if not serial_collected:
        problems.append(f"{scope}: serial collection is empty")
    if serial_collected != serial_executed:
        missing = sorted((serial_collected - serial_executed).elements())
        extra = sorted((serial_executed - serial_collected).elements())
        problems.append(
            f"{scope}: serial collected vs executed differ ({len(missing)} missing, {len(extra)} extra): {missing[:10]} {extra[:10]}"
        )
    if sharded_collected != serial_collected:
        missing = sorted((serial_collected - sharded_collected).elements())
        extra = sorted((sharded_collected - serial_collected).elements())
        problems.append(
            f"{scope}: collected parity mismatch vs serial ({len(missing)} missing, {len(extra)} extra): {missing[:10]} {extra[:10]}"
        )
    if sharded_executed != serial_executed:
        missing = sorted((serial_executed - sharded_executed).elements())
        extra = sorted((sharded_executed - serial_executed).elements())
        problems.append(
            f"{scope}: executed parity mismatch vs serial ({len(missing)} missing, {len(extra)} extra): {missing[:10]} {extra[:10]}"
        )

    all_nodes = sorted(set(serial_phases) | set(sharded_phases) | set(serial_subtests) | set(sharded_subtests))
    outcome_diffs = []
    for nodeid in all_nodes:
        s_sig = (serial_phases.get(nodeid, []), serial_subtests.get(nodeid, []))
        sh_sig = (sharded_phases.get(nodeid, []), sharded_subtests.get(nodeid, []))
        if s_sig != sh_sig:
            outcome_diffs.append((nodeid, s_sig, sh_sig))
    if outcome_diffs:
        sample = [(n, s, sh) for n, s, sh in outcome_diffs[:10]]
        problems.append(f"{scope}: {len(outcome_diffs)} tests have different phase/subtest outcomes vs serial, e.g. {sample}")
    return problems


def compare_parity(
    *,
    serial_dir: Path,
    shards_dir: Path,
    shard_prefix: str,
    shard_count: int,
    python_version: str,
    expected_head: str,
    shard_run_head: str | None = None,
    allow_nonzero_exit: bool = False,
) -> dict[str, Any]:
    problems: list[str] = []

    if not SHA40_RE.match(expected_head):
        problems.append(f"expected_head must be an exact 40-char lowercase SHA, got {expected_head!r}")
    if shard_count < 2:
        problems.append(f"shard_count must be >= 2, got {shard_count!r}")
    if shard_run_head is not None and shard_run_head != expected_head:
        problems.append(f"shard_run_head {shard_run_head!r} != expected_head {expected_head!r}")

    serial_meta, meta_problems = _load_serial_meta(serial_dir)
    problems.extend(meta_problems)

    serial_head = serial_meta.get("head")
    if serial_head != expected_head:
        problems.append(f"serial head {serial_head!r} != expected_head {expected_head!r}")
    if str(serial_meta.get("python_version")) != python_version:
        problems.append(f"serial python_version {serial_meta.get('python_version')!r} != {python_version!r}")
    if not allow_nonzero_exit:
        if serial_meta.get("pytest_exit_tests") != 0:
            problems.append(f"serial pytest_exit_tests={serial_meta.get('pytest_exit_tests')!r}")
        if serial_meta.get("pytest_exit_mind") != 0:
            problems.append(f"serial pytest_exit_mind={serial_meta.get('pytest_exit_mind')!r}")

    s_tests_col, err = _load_collected(serial_dir, "tests")
    if err:
        problems.append(f"serial/tests: {err}")
        s_tests_col = collections.Counter()
    s_tests_exec, s_tests_phases, s_tests_subtests, s_tests_outcomes, s_tests_sub_counts, p_err = _parse_reports(
        serial_dir / "tests-reports.jsonl", "serial/tests"
    )
    problems.extend(p_err)

    s_mind_col, err = _load_collected(serial_dir, "mind")
    if err:
        problems.append(f"serial/mind: {err}")
        s_mind_col = collections.Counter()
    s_mind_exec, s_mind_phases, s_mind_subtests, s_mind_outcomes, s_mind_sub_counts, p_err = _parse_reports(
        serial_dir / "mind-reports.jsonl", "serial/mind"
    )
    problems.extend(p_err)

    sh_tests_col: collections.Counter[str] = collections.Counter()
    sh_tests_exec: collections.Counter[str] = collections.Counter()
    sh_tests_phases: dict[str, list[tuple[tuple[str, str], ...]]] = {}
    sh_tests_subtests: dict[str, list[tuple[str, str]]] = {}
    sh_tests_outcomes: collections.Counter[str] = collections.Counter()
    sh_tests_sub_counts: collections.Counter[str] = collections.Counter()

    sh_mind_col: collections.Counter[str] = collections.Counter()
    sh_mind_exec: collections.Counter[str] = collections.Counter()
    sh_mind_phases: dict[str, list[tuple[tuple[str, str], ...]]] = {}
    sh_mind_subtests: dict[str, list[tuple[str, str]]] = {}
    sh_mind_outcomes: collections.Counter[str] = collections.Counter()
    sh_mind_sub_counts: collections.Counter[str] = collections.Counter()

    seen_files: collections.Counter[str] = collections.Counter()
    shard_timings: list[float] = []
    shard_head_verified = shard_run_head == expected_head

    for idx in range(shard_count):
        folder = shards_dir / f"{shard_prefix}{idx}"
        meta_file = folder / "meta.json"
        if not meta_file.is_file():
            problems.append(f"shard {idx}: missing meta.json in {folder}")
            continue
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if meta.get("shard_index") != idx or meta.get("shard_count") != shard_count:
            problems.append(f"shard {idx}: shard_index/shard_count mismatch: {meta}")
        if str(meta.get("python_version")) != python_version:
            problems.append(f"shard {idx}: python_version {meta.get('python_version')!r} != {python_version!r}")
        if "head" in meta and meta["head"] is not None:
            if meta["head"] != expected_head:
                problems.append(f"shard {idx}: head {meta['head']!r} != expected_head {expected_head!r}")
            else:
                shard_head_verified = True
        if not allow_nonzero_exit and meta.get("pytest_exit_tests") != 0:
            problems.append(f"shard {idx}: pytest_exit_tests={meta.get('pytest_exit_tests')!r}")
        shard_files = meta.get("shard_files") or []
        if not shard_files:
            problems.append(f"shard {idx}: empty shard_files")
        for f in shard_files:
            seen_files[f] += 1
        shard_timings.append(float(meta.get("elapsed_seconds_tests") or 0.0))

        sc, err = _load_collected(folder, "tests")
        if err:
            problems.append(f"shard-{idx}/tests: {err}")
            sc = collections.Counter()
        se, sp, ss, so, ssc, p_err = _parse_reports(folder / "tests-reports.jsonl", f"shard-{idx}/tests")
        problems.extend(p_err)
        if sc != se:
            missing = sorted((sc - se).elements())
            extra = sorted((se - sc).elements())
            problems.append(f"shard-{idx}/tests: collected vs executed mismatch ({len(missing)} missing, {len(extra)} extra)")
        sh_tests_col += sc
        sh_tests_exec += se
        sh_tests_outcomes += so
        sh_tests_sub_counts += ssc
        _merge_phase_maps(sh_tests_phases, sp, sh_tests_subtests, ss)

        m_col_json = folder / "mind-collected.json"
        m_col_txt = folder / "mind-collected.txt"
        m_rep = folder / "mind-reports.jsonl"
        if idx == 0:
            if not allow_nonzero_exit and meta.get("pytest_exit_mind") != 0:
                problems.append(f"shard 0: pytest_exit_mind={meta.get('pytest_exit_mind')!r}")
            mc, err = _load_collected(folder, "mind")
            if err:
                problems.append(f"shard-0/mind: {err}")
                mc = collections.Counter()
            me, mp, ms, mo, msc, p_err = _parse_reports(m_rep, "shard-0/mind")
            problems.extend(p_err)
            sh_mind_col = mc
            sh_mind_exec = me
            sh_mind_phases = mp
            sh_mind_subtests = ms
            sh_mind_outcomes = mo
            sh_mind_sub_counts = msc
        elif m_col_json.exists() or m_col_txt.exists() or m_rep.exists() or meta.get("pytest_exit_mind") is not None:
            problems.append(f"shard {idx}: unexpected duplicate Mind execution")

    if not shard_head_verified:
        problems.append("shard artifacts lack head provenance: provide --shard-run-head or include head in shard meta.json")

    dup_files = sorted(f for f, count in seen_files.items() if count != 1)
    if dup_files:
        problems.append(f"duplicate file assignment across shards: {dup_files[:10]}")

    problems.extend(
        _compare_scope(
            "tests",
            s_tests_col,
            s_tests_exec,
            s_tests_phases,
            s_tests_subtests,
            sh_tests_col,
            sh_tests_exec,
            sh_tests_phases,
            sh_tests_subtests,
        )
    )
    problems.extend(
        _compare_scope(
            "mind",
            s_mind_col,
            s_mind_exec,
            s_mind_phases,
            s_mind_subtests,
            sh_mind_col,
            sh_mind_exec,
            sh_mind_phases,
            sh_mind_subtests,
        )
    )

    return {
        "ok": not problems,
        "python_version": python_version,
        "expected_head": expected_head,
        "shard_count": shard_count,
        "tests": {
            "serial_collected": sum(s_tests_col.values()),
            "serial_executed": sum(s_tests_exec.values()),
            "sharded_collected": sum(sh_tests_col.values()),
            "sharded_executed": sum(sh_tests_exec.values()),
            "serial_outcomes": dict(s_tests_outcomes),
            "sharded_outcomes": dict(sh_tests_outcomes),
            "serial_subtests": dict(s_tests_sub_counts),
            "sharded_subtests": dict(sh_tests_sub_counts),
            "disjoint_files": len(seen_files),
        },
        "mind": {
            "serial_collected": sum(s_mind_col.values()),
            "serial_executed": sum(s_mind_exec.values()),
            "sharded_collected": sum(sh_mind_col.values()),
            "sharded_executed": sum(sh_mind_exec.values()),
            "serial_outcomes": dict(s_mind_outcomes),
            "sharded_outcomes": dict(sh_mind_outcomes),
            "serial_subtests": dict(s_mind_sub_counts),
            "sharded_subtests": dict(sh_mind_sub_counts),
        },
        "timings": {
            "serial_seconds_tests": serial_meta.get("elapsed_seconds_tests"),
            "serial_seconds_mind": serial_meta.get("elapsed_seconds_mind"),
            "shard_seconds_tests": shard_timings,
            "max_shard_seconds_tests": round(max(shard_timings), 3) if shard_timings else None,
            "sum_shard_seconds_tests": round(sum(shard_timings), 3) if shard_timings else None,
        },
        "problems": problems,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare same-head serial vs sharded pytest CI artifacts.")
    parser.add_argument("--serial-dir", required=True, type=Path)
    parser.add_argument("--shards-dir", required=True, type=Path)
    parser.add_argument("--shard-prefix", required=True)
    parser.add_argument("--shard-count", type=int, default=4)
    parser.add_argument("--python-version", required=True)
    parser.add_argument("--expected-head", required=True)
    parser.add_argument("--shard-run-head", default=None)
    parser.add_argument("--allow-nonzero-exit", action="store_true")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = compare_parity(
        serial_dir=args.serial_dir,
        shards_dir=args.shards_dir,
        shard_prefix=args.shard_prefix,
        shard_count=args.shard_count,
        python_version=args.python_version,
        expected_head=args.expected_head,
        shard_run_head=args.shard_run_head,
        allow_nonzero_exit=args.allow_nonzero_exit,
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(
        f"PARITY py={report['python_version']} head={report['expected_head']} ok={report['ok']} "
        f"tests={report['tests']['serial_executed']}/{report['tests']['sharded_executed']} "
        f"mind={report['mind']['serial_executed']}/{report['mind']['sharded_executed']}"
    )
    for problem in report["problems"]:
        print("ERROR:", problem)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
