"""Fail-closed provenance verifier and parity comparator for serial vs sharded CI.

Solves the GitHub Actions pull_request checkout provenance gap:
- On ``pull_request`` events, the Runs API reports ``head_sha`` (the PR branch
  head), whereas default ``actions/checkout`` checks out the GitHub test merge
  commit (``refs/remotes/pull/<N>/merge``), which has a distinct commit SHA.
- ``verify-provenance`` inspects workflow path, run status, run_attempt, every
  required shard job's attempt/status/head_sha, and every shard job's actual
  ``actions/checkout`` log (``git log -1 --format=%H`` cross-checked against
  ``HEAD is now at``) plus Git commit lineage so serial runs execute on the
  exact verified commit checked out by all 12 shard jobs while recording
  ``pr_head`` and ``checked_out_sha`` separately.
- ``compare`` enforces exact node-ID, multiplicity, phase-sequence, pytest 9
  ``SubtestReport`` outcome, Mind scope, disjoint file, workflow/attempt, and
  checked-out SHA parity between serial and sharded artifacts.
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
TS_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+")
GIT_LOG_CMD_RE = re.compile(r"^\[command\](?:/usr/bin/)?git\s+log\s+-1\s+--format=%H\s*$")
HEAD_NOW_AT_RE = re.compile(r"^HEAD is now at ([0-9a-f]{7,40})\b")
ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
ALLOWED_PYTHONS = ("3.11", "3.12", "3.13")

CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
TESTS_WORKFLOW_PATH = ".github/workflows/tests.yml"
REQUIRED_CI_SHARD_JOBS = (
    "test-shard-311 (0)",
    "test-shard-311 (1)",
    "test-shard-311 (2)",
    "test-shard-311 (3)",
    "test-shard-312 (0)",
    "test-shard-312 (1)",
    "test-shard-312 (2)",
    "test-shard-312 (3)",
)
REQUIRED_TESTS_SHARD_JOBS = (
    "unified-shard (0)",
    "unified-shard (1)",
    "unified-shard (2)",
    "unified-shard (3)",
)
PY_TO_EXPECTED_WORKFLOW = {
    "3.11": (CI_WORKFLOW_PATH, "ci", "test-shard-311"),
    "3.12": (CI_WORKFLOW_PATH, "ci", "test-shard-312"),
    "3.13": (TESTS_WORKFLOW_PATH, "tests", "unified-shard"),
}


def _strip_log_ts(line: str) -> str:
    return TS_PREFIX_RE.sub("", line.rstrip("\r\n"))


def parse_checkout_sha_from_log(log_text: str) -> tuple[str | None, list[str]]:
    """Extract and cross-check the exact 40-char checked-out commit SHA from a job log."""
    problems: list[str] = []
    if not isinstance(log_text, str) or not log_text.strip():
        return None, ["absent job log for checkout verification"]

    lines = [_strip_log_ts(raw) for raw in log_text.splitlines()]
    log_shas: list[str] = []
    head_shorts: list[str] = []

    for idx, line in enumerate(lines):
        if GIT_LOG_CMD_RE.match(line):
            next_sha = None
            for follow in lines[idx + 1 : idx + 6]:
                stripped = follow.strip()
                if not stripped:
                    continue
                if SHA40_RE.match(stripped):
                    next_sha = stripped
                break
            if next_sha is None:
                problems.append("git log -1 --format=%H was not followed by a 40-char lowercase SHA")
            else:
                log_shas.append(next_sha)
        else:
            m = HEAD_NOW_AT_RE.match(line)
            if m:
                head_shorts.append(m.group(1))

    if not log_shas:
        problems.append("absent checkout SHA evidence (no 'git log -1 --format=%H' output in job log)")
        return None, problems

    distinct = sorted(set(log_shas))
    if len(distinct) != 1:
        problems.append(f"mixed checkout SHAs within single job log: {distinct}")
        return None, problems

    sha = distinct[0]
    for short in head_shorts:
        if not sha.startswith(short):
            problems.append(f"contradictory checkout log: 'HEAD is now at {short}' does not match {sha}")
    if problems:
        return None, problems
    return sha, []


def _verify_single_run_provenance(
    *,
    label: str,
    expected_workflow_path: str,
    required_job_names: tuple[str, ...],
    pr_head: str,
    run_meta: dict[str, Any],
    jobs: list[dict[str, Any]],
    job_logs: dict[int, str],
    expected_attempt: int | None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    problems: list[str] = []
    observed_shas: list[str] = []

    run_id = run_meta.get("id")
    wf_path = run_meta.get("path")
    status = run_meta.get("status")
    run_attempt = run_meta.get("run_attempt")
    run_head_sha = run_meta.get("head_sha")

    if wf_path != expected_workflow_path:
        problems.append(f"{label} run {run_id}: workflow path {wf_path!r} != {expected_workflow_path!r}")
    if status != "completed":
        problems.append(f"{label} run {run_id}: status is {status!r}, not 'completed'")
    if run_head_sha != pr_head:
        problems.append(f"{label} run {run_id}: run API head_sha {run_head_sha!r} != pr_head {pr_head!r}")
    if not isinstance(run_attempt, int) or isinstance(run_attempt, bool) or run_attempt < 1:
        problems.append(f"{label} run {run_id}: invalid run_attempt {run_attempt!r}")
    elif expected_attempt is not None and run_attempt != expected_attempt:
        problems.append(
            f"{label} run {run_id}: run_attempt {run_attempt} != expected_attempt {expected_attempt}"
        )

    jobs_by_name: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for job in jobs:
        jobs_by_name[str(job.get("name") or "")].append(job)

    verified_jobs: dict[str, dict[str, Any]] = {}
    for req_name in required_job_names:
        matches = jobs_by_name.get(req_name, [])
        if len(matches) != 1:
            problems.append(f"{label} run {run_id}: expected exactly 1 job named {req_name!r}, found {len(matches)}")
            continue
        job = matches[0]
        jid = job.get("id")
        j_status = job.get("status")
        j_attempt = job.get("run_attempt")
        j_head = job.get("head_sha")

        if j_status != "completed":
            problems.append(f"{label} job {req_name!r} ({jid}): status is {j_status!r}, not 'completed'")
        if isinstance(run_attempt, int) and not isinstance(run_attempt, bool) and j_attempt != run_attempt:
            problems.append(
                f"{label} job {req_name!r} ({jid}): run_attempt {j_attempt!r} != run attempt {run_attempt!r}"
            )
        if j_head != pr_head:
            problems.append(f"{label} job {req_name!r} ({jid}): head_sha {j_head!r} != pr_head {pr_head!r}")

        log_text = job_logs.get(jid) if isinstance(jid, int) else None
        sha, log_probs = parse_checkout_sha_from_log(log_text or "")
        for p in log_probs:
            problems.append(f"{label} job {req_name!r} ({jid}): {p}")
        if sha is not None:
            observed_shas.append(sha)

        verified_jobs[req_name] = {
            "job_id": jid,
            "name": req_name,
            "status": j_status,
            "conclusion": job.get("conclusion"),
            "run_attempt": j_attempt,
            "head_sha": j_head,
            "checked_out_sha": sha,
        }

    summary = {
        "run_id": run_id,
        "workflow_id": run_meta.get("workflow_id"),
        "workflow_path": wf_path,
        "event": run_meta.get("event"),
        "status": status,
        "conclusion": run_meta.get("conclusion"),
        "run_attempt": run_attempt,
        "head_sha": run_head_sha,
        "jobs": verified_jobs,
    }
    return summary, observed_shas, problems


def verify_runs_provenance(
    *,
    pr_head: str,
    ci_run: dict[str, Any],
    ci_jobs: list[dict[str, Any]],
    ci_job_logs: dict[int, str],
    tests_run: dict[str, Any],
    tests_jobs: list[dict[str, Any]],
    tests_job_logs: dict[int, str],
    checked_out_commit_info: dict[str, Any] | None = None,
    pr_head_commit_info: dict[str, Any] | None = None,
    expected_ci_attempt: int | None = None,
    expected_tests_attempt: int | None = None,
) -> dict[str, Any]:
    """Verify workflow/attempt identity and single consistent checked-out SHA across all 12 shard jobs."""
    problems: list[str] = []
    if not SHA40_RE.match(pr_head):
        problems.append(f"pr_head must be an exact 40-char lowercase SHA, got {pr_head!r}")
    if ci_run.get("id") == tests_run.get("id"):
        problems.append(f"ci_run_id and tests_run_id must be distinct runs, both are {ci_run.get('id')!r}")

    ci_summary, ci_shas, ci_probs = _verify_single_run_provenance(
        label="ci",
        expected_workflow_path=CI_WORKFLOW_PATH,
        required_job_names=REQUIRED_CI_SHARD_JOBS,
        pr_head=pr_head,
        run_meta=ci_run,
        jobs=ci_jobs,
        job_logs=ci_job_logs,
        expected_attempt=expected_ci_attempt,
    )
    problems.extend(ci_probs)

    tests_summary, tests_shas, tests_probs = _verify_single_run_provenance(
        label="tests",
        expected_workflow_path=TESTS_WORKFLOW_PATH,
        required_job_names=REQUIRED_TESTS_SHARD_JOBS,
        pr_head=pr_head,
        run_meta=tests_run,
        jobs=tests_jobs,
        job_logs=tests_job_logs,
        expected_attempt=expected_tests_attempt,
    )
    problems.extend(tests_probs)

    all_shas = ci_shas + tests_shas
    distinct_shas = sorted(set(all_shas))
    checked_out_sha: str | None = None
    if len(all_shas) != len(REQUIRED_CI_SHARD_JOBS) + len(REQUIRED_TESTS_SHARD_JOBS):
        problems.append(
            f"incomplete checkout provenance: verified {len(all_shas)} of "
            f"{len(REQUIRED_CI_SHARD_JOBS) + len(REQUIRED_TESTS_SHARD_JOBS)} shard jobs"
        )
    if len(distinct_shas) > 1:
        problems.append(f"mixed checked-out commits across shard jobs: {distinct_shas}")
    elif len(distinct_shas) == 1:
        checked_out_sha = distinct_shas[0]

    checked_out_tree: str | None = None
    checked_out_parents: list[str] = []
    pr_head_tree: str | None = None
    same_tree_as_pr_head: bool | None = None

    if checked_out_sha is not None:
        if checked_out_commit_info is None:
            problems.append(f"missing git commit metadata for checked_out_sha {checked_out_sha}")
        else:
            if checked_out_commit_info.get("sha") != checked_out_sha:
                problems.append(
                    f"checked_out_commit_info sha {checked_out_commit_info.get('sha')!r} != {checked_out_sha!r}"
                )
            checked_out_tree = (checked_out_commit_info.get("tree") or {}).get("sha")
            checked_out_parents = [p["sha"] for p in (checked_out_commit_info.get("parents") or []) if "sha" in p]
            if checked_out_sha != pr_head and pr_head not in checked_out_parents:
                problems.append(
                    f"checked_out_sha {checked_out_sha} is neither pr_head {pr_head} nor a merge commit "
                    f"with parent {pr_head} (parents={checked_out_parents})"
                )
        if pr_head_commit_info is not None:
            if pr_head_commit_info.get("sha") != pr_head:
                problems.append(f"pr_head_commit_info sha {pr_head_commit_info.get('sha')!r} != {pr_head!r}")
            pr_head_tree = (pr_head_commit_info.get("tree") or {}).get("sha")
            if checked_out_tree and pr_head_tree:
                same_tree_as_pr_head = checked_out_tree == pr_head_tree

    return {
        "schema": "wd.ci-shard-provenance.v1",
        "ok": not problems,
        "pr_head": pr_head,
        "pr_head_tree_sha": pr_head_tree,
        "checked_out_sha": checked_out_sha,
        "checked_out_tree_sha": checked_out_tree,
        "checked_out_parents": checked_out_parents,
        "checkout_matches_pr_head": checked_out_sha == pr_head if checked_out_sha else None,
        "same_tree_as_pr_head": same_tree_as_pr_head,
        "runs": {
            "ci": ci_summary,
            "tests": tests_summary,
        },
        "problems": problems,
    }


def _sanitize_terminal_text(text: str) -> str:
    """Strip ANSI escape sequences and C0/C1 control characters before terminal output."""
    cleaned = ANSI_OSC_RE.sub("", text)
    cleaned = ANSI_CSI_RE.sub("", cleaned)
    cleaned = cleaned.replace("\x1b", "")
    return CONTROL_CHARS_RE.sub("", cleaned)


def _decode_gh_stderr(stderr: Any) -> str:
    err_bytes = stderr if isinstance(stderr, (bytes, bytearray)) else b""
    return _sanitize_terminal_text(err_bytes.decode("utf-8", errors="replace")).strip()


def _gh_api_bytes(endpoint: str, *, allow_escape_sequences: bool = False) -> bytes:
    """Invoke ``gh api`` in binary mode so host default codepages (e.g. Windows cp1252) never decode stdout/stderr.

    When ``allow_escape_sequences`` is True (used for GitHub Actions job logs containing
    ANSI color codes), passes ``--allow-escape-sequences`` first for newer gh CLI releases
    and falls back once to plain ``gh api`` if an older gh CLI (<= 2.92) rejects the flag.
    """
    cmd = ["gh", "api", "--allow-escape-sequences", endpoint] if allow_escape_sequences else ["gh", "api", endpoint]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        err_text = _decode_gh_stderr(proc.stderr)
        if allow_escape_sequences and "unknown flag" in err_text.lower() and "--allow-escape-sequences" in err_text:
            proc = subprocess.run(["gh", "api", endpoint], capture_output=True)
            if proc.returncode != 0:
                err_text = _decode_gh_stderr(proc.stderr)
                raise RuntimeError(f"gh api {endpoint} failed (rc={proc.returncode}): {err_text}")
        else:
            raise RuntimeError(f"gh api {endpoint} failed (rc={proc.returncode}): {err_text}")
    if not isinstance(proc.stdout, (bytes, bytearray)):
        raise RuntimeError(f"gh api {endpoint} returned unexpected stdout type {type(proc.stdout).__name__}")
    return bytes(proc.stdout)


def _gh_api_json(endpoint: str) -> Any:
    raw = _gh_api_bytes(endpoint, allow_escape_sequences=False)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"gh api {endpoint} returned invalid UTF-8 JSON bytes: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api {endpoint} returned invalid JSON: {exc}") from exc


def _gh_api_text(endpoint: str) -> str:
    raw = _gh_api_bytes(endpoint, allow_escape_sequences=True)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"gh api {endpoint} returned invalid UTF-8 text bytes: {exc}") from exc


def _fetch_attempt_jobs(repo: str, run_id: int, attempt: int) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    page = 1
    while True:
        data = _gh_api_json(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page={page}")
        batch = data.get("jobs") or []
        jobs.extend(batch)
        total = int(data.get("total_count", len(jobs)))
        if not batch or len(jobs) >= total:
            break
        page += 1
    return jobs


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
            "checked_out_sha": rec.get("checked_out_sha") or rec.get("head"),
            "pr_head": rec.get("pr_head") or rec.get("head"),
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


def _validate_provenance_for_python(
    provenance: dict[str, Any] | None,
    *,
    python_version: str,
    shard_count: int,
    expected_checked_out_sha: str,
    expected_pr_head: str,
) -> tuple[dict[str, Any], list[str]]:
    problems: list[str] = []
    if provenance is None:
        return {}, ["missing provenance evidence (--provenance-json is required)"]
    if provenance.get("schema") != "wd.ci-shard-provenance.v1":
        problems.append(f"unexpected provenance schema {provenance.get('schema')!r}")
    if provenance.get("ok") is not True:
        problems.append(f"provenance is not ok: {provenance.get('problems')}")
    if provenance.get("checked_out_sha") != expected_checked_out_sha:
        problems.append(
            f"provenance checked_out_sha {provenance.get('checked_out_sha')!r} != {expected_checked_out_sha!r}"
        )
    if provenance.get("pr_head") != expected_pr_head:
        problems.append(f"provenance pr_head {provenance.get('pr_head')!r} != {expected_pr_head!r}")

    expected_wf_path, run_key, job_prefix = PY_TO_EXPECTED_WORKFLOW[python_version]
    run_entry = ((provenance.get("runs") or {}).get(run_key)) or {}
    if run_entry.get("workflow_path") != expected_wf_path:
        problems.append(
            f"provenance {run_key} workflow_path {run_entry.get('workflow_path')!r} != {expected_wf_path!r}"
        )
    if run_entry.get("status") != "completed":
        problems.append(f"provenance {run_key} status {run_entry.get('status')!r} != 'completed'")
    run_attempt = run_entry.get("run_attempt")
    if not isinstance(run_attempt, int) or isinstance(run_attempt, bool) or run_attempt < 1:
        problems.append(f"provenance {run_key} invalid run_attempt {run_attempt!r}")
    if run_entry.get("head_sha") != expected_pr_head:
        problems.append(f"provenance {run_key} head_sha {run_entry.get('head_sha')!r} != {expected_pr_head!r}")

    jobs_map = run_entry.get("jobs") or {}
    verified_job_ids: dict[str, int | None] = {}
    for idx in range(shard_count):
        jname = f"{job_prefix} ({idx})"
        jrec = jobs_map.get(jname)
        if not isinstance(jrec, dict):
            problems.append(f"provenance missing shard job {jname!r}")
            continue
        if jrec.get("status") != "completed":
            problems.append(f"provenance job {jname!r} status {jrec.get('status')!r} != 'completed'")
        if jrec.get("run_attempt") != run_attempt:
            problems.append(
                f"provenance job {jname!r} run_attempt {jrec.get('run_attempt')!r} != run_attempt {run_attempt!r}"
            )
        if jrec.get("checked_out_sha") != expected_checked_out_sha:
            problems.append(
                f"provenance job {jname!r} checked_out_sha {jrec.get('checked_out_sha')!r} != {expected_checked_out_sha!r}"
            )
        verified_job_ids[jname] = jrec.get("job_id")

    summary = {
        "run_id": run_entry.get("run_id"),
        "workflow_path": run_entry.get("workflow_path"),
        "run_attempt": run_attempt,
        "checked_out_sha": provenance.get("checked_out_sha"),
        "checked_out_tree_sha": provenance.get("checked_out_tree_sha"),
        "pr_head": provenance.get("pr_head"),
        "pr_head_tree_sha": provenance.get("pr_head_tree_sha"),
        "same_tree_as_pr_head": provenance.get("same_tree_as_pr_head"),
        "shard_job_ids": verified_job_ids,
    }
    return summary, problems


def compare_parity(
    *,
    serial_dir: Path,
    shards_dir: Path,
    shard_prefix: str,
    shard_count: int,
    python_version: str,
    expected_checked_out_sha: str,
    expected_pr_head: str,
    provenance: dict[str, Any] | None,
    allow_nonzero_exit: bool = False,
) -> dict[str, Any]:
    problems: list[str] = []

    if python_version not in ALLOWED_PYTHONS:
        problems.append(f"unsupported python_version {python_version!r}, expected one of {ALLOWED_PYTHONS}")
    if not SHA40_RE.match(expected_checked_out_sha):
        problems.append(
            f"expected_checked_out_sha must be an exact 40-char lowercase SHA, got {expected_checked_out_sha!r}"
        )
    if not SHA40_RE.match(expected_pr_head):
        problems.append(f"expected_pr_head must be an exact 40-char lowercase SHA, got {expected_pr_head!r}")
    if shard_count < 2:
        problems.append(f"shard_count must be >= 2, got {shard_count!r}")
    if not shard_prefix or "/" in shard_prefix or "\\" in shard_prefix:
        problems.append(f"invalid shard_prefix {shard_prefix!r}")

    prov_summary: dict[str, Any] = {}
    if python_version in ALLOWED_PYTHONS and shard_count >= 2:
        prov_summary, prov_probs = _validate_provenance_for_python(
            provenance,
            python_version=python_version,
            shard_count=shard_count,
            expected_checked_out_sha=expected_checked_out_sha,
            expected_pr_head=expected_pr_head,
        )
        problems.extend(prov_probs)

    serial_meta, meta_problems = _load_serial_meta(serial_dir)
    problems.extend(meta_problems)

    serial_checked_out = serial_meta.get("checked_out_sha")
    serial_pr_head = serial_meta.get("pr_head")
    if serial_checked_out != expected_checked_out_sha:
        problems.append(f"serial checked_out_sha {serial_checked_out!r} != {expected_checked_out_sha!r}")
    if serial_pr_head != expected_pr_head:
        problems.append(f"serial pr_head {serial_pr_head!r} != {expected_pr_head!r}")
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
    expected_workflow_short = PY_TO_EXPECTED_WORKFLOW.get(python_version, ("", "", ""))[1]

    if shards_dir.is_dir():
        matching_dirs = sorted(p.name for p in shards_dir.iterdir() if p.is_dir() and p.name.startswith(shard_prefix))
        expected_dirs = [f"{shard_prefix}{i}" for i in range(max(shard_count, 0))]
        if matching_dirs != expected_dirs:
            problems.append(f"shard directories mismatch: found {matching_dirs}, expected {expected_dirs}")

    for idx in range(max(shard_count, 0)):
        folder = shards_dir / f"{shard_prefix}{idx}"
        meta_file = folder / "meta.json"
        if not meta_file.is_file():
            problems.append(f"shard {idx}: missing meta.json in {folder}")
            continue
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if expected_workflow_short and meta.get("workflow") != expected_workflow_short:
            problems.append(f"shard {idx}: workflow {meta.get('workflow')!r} != {expected_workflow_short!r}")
        if meta.get("shard_index") != idx or meta.get("shard_count") != shard_count:
            problems.append(f"shard {idx}: shard_index/shard_count mismatch: {meta}")
        if str(meta.get("python_version")) != python_version:
            problems.append(f"shard {idx}: python_version {meta.get('python_version')!r} != {python_version!r}")
        if "checked_out_sha" in meta and meta["checked_out_sha"] != expected_checked_out_sha:
            problems.append(f"shard {idx}: checked_out_sha {meta['checked_out_sha']!r} != {expected_checked_out_sha!r}")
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
        "schema": "wd.ci-shard-parity-report.v1",
        "ok": not problems,
        "python_version": python_version,
        "checked_out_sha": expected_checked_out_sha,
        "pr_head": expected_pr_head,
        "serial_tree_sha": serial_meta.get("tree_sha"),
        "provenance": prov_summary,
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


def _cmd_verify_provenance(args: argparse.Namespace) -> int:
    ci_run = _gh_api_json(f"repos/{args.repo}/actions/runs/{args.ci_run_id}")
    tests_run = _gh_api_json(f"repos/{args.repo}/actions/runs/{args.tests_run_id}")

    ci_attempt = args.ci_run_attempt if args.ci_run_attempt is not None else ci_run.get("run_attempt")
    tests_attempt = args.tests_run_attempt if args.tests_run_attempt is not None else tests_run.get("run_attempt")

    ci_jobs = _fetch_attempt_jobs(args.repo, args.ci_run_id, ci_attempt) if isinstance(ci_attempt, int) and ci_attempt >= 1 else []
    tests_jobs = _fetch_attempt_jobs(args.repo, args.tests_run_id, tests_attempt) if isinstance(tests_attempt, int) and tests_attempt >= 1 else []

    ci_job_logs: dict[int, str] = {}
    for job in ci_jobs:
        if job.get("name") in REQUIRED_CI_SHARD_JOBS and job.get("status") == "completed" and isinstance(job.get("id"), int):
            ci_job_logs[job["id"]] = _gh_api_text(f"repos/{args.repo}/actions/jobs/{job['id']}/logs")

    tests_job_logs: dict[int, str] = {}
    for job in tests_jobs:
        if job.get("name") in REQUIRED_TESTS_SHARD_JOBS and job.get("status") == "completed" and isinstance(job.get("id"), int):
            tests_job_logs[job["id"]] = _gh_api_text(f"repos/{args.repo}/actions/jobs/{job['id']}/logs")

    # Resolve unique checked_out_sha from logs before querying git commit metadata.
    prelim = verify_runs_provenance(
        pr_head=args.pr_head,
        ci_run=ci_run,
        ci_jobs=ci_jobs,
        ci_job_logs=ci_job_logs,
        tests_run=tests_run,
        tests_jobs=tests_jobs,
        tests_job_logs=tests_job_logs,
        checked_out_commit_info=None,
        pr_head_commit_info=None,
        expected_ci_attempt=args.ci_run_attempt,
        expected_tests_attempt=args.tests_run_attempt,
    )
    checked_out_sha = prelim.get("checked_out_sha")
    checked_out_commit_info = (
        _gh_api_json(f"repos/{args.repo}/git/commits/{checked_out_sha}") if checked_out_sha else None
    )
    pr_head_commit_info = (
        _gh_api_json(f"repos/{args.repo}/git/commits/{args.pr_head}") if SHA40_RE.match(args.pr_head) else None
    )

    provenance = verify_runs_provenance(
        pr_head=args.pr_head,
        ci_run=ci_run,
        ci_jobs=ci_jobs,
        ci_job_logs=ci_job_logs,
        tests_run=tests_run,
        tests_jobs=tests_jobs,
        tests_job_logs=tests_job_logs,
        checked_out_commit_info=checked_out_commit_info,
        pr_head_commit_info=pr_head_commit_info,
        expected_ci_attempt=args.ci_run_attempt,
        expected_tests_attempt=args.tests_run_attempt,
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")

    print(
        f"PROVENANCE ok={provenance['ok']} pr_head={provenance['pr_head']} "
        f"checked_out_sha={provenance['checked_out_sha']} same_tree={provenance['same_tree_as_pr_head']} "
        f"ci={args.ci_run_id}#{ci_run.get('run_attempt')} tests={args.tests_run_id}#{tests_run.get('run_attempt')}"
    )
    for problem in provenance["problems"]:
        print("ERROR:", _sanitize_terminal_text(str(problem)))
    return 0 if provenance["ok"] else 1


def _cmd_compare(args: argparse.Namespace) -> int:
    provenance = None
    if args.provenance_json is not None and args.provenance_json.is_file():
        provenance = json.loads(args.provenance_json.read_text(encoding="utf-8"))

    report = compare_parity(
        serial_dir=args.serial_dir,
        shards_dir=args.shards_dir,
        shard_prefix=args.shard_prefix,
        shard_count=args.shard_count,
        python_version=args.python_version,
        expected_checked_out_sha=args.expected_checked_out_sha,
        expected_pr_head=args.expected_pr_head,
        provenance=provenance,
        allow_nonzero_exit=args.allow_nonzero_exit,
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(
        f"PARITY py={report['python_version']} checked_out={report['checked_out_sha']} "
        f"pr_head={report['pr_head']} ok={report['ok']} "
        f"tests={report['tests']['serial_executed']}/{report['tests']['sharded_executed']} "
        f"mind={report['mind']['serial_executed']}/{report['mind']['sharded_executed']}"
    )
    for problem in report["problems"]:
        print("ERROR:", _sanitize_terminal_text(str(problem)))
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify checkout provenance and compare serial vs sharded CI parity.")
    sub = parser.add_subparsers(dest="command", required=True)

    vp = sub.add_parser("verify-provenance", help="Verify workflow/attempt identity and per-job checkout SHAs via gh api.")
    vp.add_argument("--repo", required=True)
    vp.add_argument("--pr-head", required=True)
    vp.add_argument("--ci-run-id", required=True, type=int)
    vp.add_argument("--ci-run-attempt", type=int, default=None)
    vp.add_argument("--tests-run-id", required=True, type=int)
    vp.add_argument("--tests-run-attempt", type=int, default=None)
    vp.add_argument("--json-out", type=Path, default=None)

    cp = sub.add_parser("compare", help="Compare serial vs N-shard artifacts with verified checkout provenance.")
    cp.add_argument("--serial-dir", required=True, type=Path)
    cp.add_argument("--shards-dir", required=True, type=Path)
    cp.add_argument("--shard-prefix", required=True)
    cp.add_argument("--shard-count", type=int, default=4)
    cp.add_argument("--python-version", required=True)
    cp.add_argument("--expected-checked-out-sha", required=True)
    cp.add_argument("--expected-pr-head", required=True)
    cp.add_argument("--provenance-json", required=True, type=Path)
    cp.add_argument("--allow-nonzero-exit", action="store_true")
    cp.add_argument("--json-out", type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "verify-provenance":
            return _cmd_verify_provenance(args)
        return _cmd_compare(args)
    except RuntimeError as exc:
        print(f"ERROR: {_sanitize_terminal_text(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
