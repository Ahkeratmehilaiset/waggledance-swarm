"""Contract, checkout provenance, and end-to-end tests for shard-parity-measure."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import compare_ci_shard_parity as parity  # noqa: E402

WORKFLOW_PATH = ROOT / ".github" / "workflows" / "shard-parity-measure.yml"
COMPARATOR_PATH = ROOT / "tools" / "compare_ci_shard_parity.py"

BASE_SHA = "c2abac7aa69db1399f9d8e924881cfeaa76a1818"
PR_HEAD_SHA = "67b2b50e5780b64c92dc9d358f9b02fe0953f2ad"
MERGE_COMMIT_SHA = "1d804bc7ede3103688043efc6a4c6786d4b70264"
ALT_MERGE_SHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
TREE_SHA = "0f08692be08a3b5514f912471129fbcbc80871a2"

MIND_TESTS = (
    "sandbox/mind/test_mind_capture_producer_reader.py",
    "sandbox/mind/test_mind_capture_producer_state.py",
    "sandbox/mind/test_join_turn.py",
    "sandbox/mind/test_join_card.py",
    "sandbox/mind/test_join_card_delivery.py",
    "sandbox/mind/step1/test_adapter.py",
    "sandbox/mind/step1/test_lane_view.py",
    "sandbox/mind/capture/test_capacity_lens.py",
    "sandbox/mind/capture/test_overlap_lens.py",
    "sandbox/mind/test_mind_chain_driver.py",
)

SHARD_PLUGIN_SOURCE = """import json, os, pytest
_rep = None
def pytest_configure(config):
    global _rep
    path = os.environ.get('WD_REPORTS_OUT')
    if path:
        _rep = open(path, 'w', encoding='utf-8')
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    if os.environ.get('WD_SHARD_INDEX') is not None:
        shard_index = int(os.environ['WD_SHARD_INDEX'])
        shard_count = int(os.environ['WD_SHARD_COUNT'])
        full_nodeids = [item.nodeid for item in items]
        all_files = sorted({nid.split('::', 1)[0] for nid in full_nodeids})
        shard_files = [f for idx, f in enumerate(all_files) if idx % shard_count == shard_index]
        keep = set(shard_files)
        selected = [item for item in items if item.nodeid.split('::', 1)[0] in keep]
        deselected = [item for item in items if item.nodeid.split('::', 1)[0] not in keep]
        if deselected:
            config.hook.pytest_deselected(items=deselected)
        items[:] = selected
        with open(os.environ['WD_SHARD_FILES_OUT'], 'w', encoding='utf-8') as f:
            json.dump(shard_files, f)
    path = os.environ.get('WD_COLLECT_OUT')
    if path:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump([item.nodeid for item in items], f)
def pytest_runtest_logreport(report):
    if _rep is not None:
        _rep.write(json.dumps({
            'nodeid': report.nodeid,
            'when': report.when,
            'outcome': report.outcome,
            'subtest': type(report).__name__ == 'SubtestReport',
        }) + '\\n')
        _rep.flush()
def pytest_unconfigure(config):
    if _rep is not None:
        _rep.close()
"""


def _clean_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("WD_", "AGENT_BRIDGE_", "PYTEST_"))
    }
    env.pop("PYTHONPATH", None)
    return env


def _bash() -> str:
    if sys.platform == "win32":
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, check=True).stdout
        candidate = Path(exec_path.strip()).parents[2] / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
        pytest.fail(f"Git Bash not found at {candidate}")
    found = shutil.which("bash")
    assert found, "bash is required"
    return found


def _load_workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _extract_heredoc_python(run_text: str) -> str:
    match = re.search(r"<<'EOF'\n(.*)\nEOF\s*$", run_text, re.DOTALL)
    assert match, "expected inline Python heredoc"
    return match.group(1)


def _sample_checkout_log(sha: str, *, short: str | None = None) -> str:
    s = short or sha[:7]
    return (
        "2026-12-08T23:12:41.1472011Z ##[group]Checking out the ref\n"
        "2026-12-08T23:12:41.1475411Z [command]/usr/bin/git checkout --progress --force refs/remotes/pull/2289/merge\n"
        f"2026-12-08T23:12:41.6368977Z HEAD is now at {s} Merge {PR_HEAD_SHA} into {BASE_SHA}\n"
        "2026-12-08T23:12:41.6384137Z ##[endgroup]\n"
        "2026-12-08T23:12:41.6435307Z [command]/usr/bin/git log -1 --format=%H\n"
        f"2026-12-08T23:12:41.6463966Z {sha}\n"
    )


def _make_provenance_fixture(
    *,
    pr_head: str = PR_HEAD_SHA,
    checked_out: str = MERGE_COMMIT_SHA,
    ci_attempt: int = 1,
    tests_attempt: int = 1,
) -> dict:
    ci_run = {
        "id": 48184382036,
        "workflow_id": 248920244,
        "path": ".github/workflows/ci.yml",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": ci_attempt,
        "head_sha": pr_head,
    }
    tests_run = {
        "id": 48184381967,
        "workflow_id": 241815451,
        "path": ".github/workflows/tests.yml",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": tests_attempt,
        "head_sha": pr_head,
    }
    ci_jobs = []
    ci_logs = {}
    for idx, name in enumerate(parity.REQUIRED_CI_SHARD_JOBS, start=1001):
        ci_jobs.append({
            "id": idx, "name": name, "status": "completed", "conclusion": "success",
            "run_attempt": ci_attempt, "head_sha": pr_head,
        })
        ci_logs[idx] = _sample_checkout_log(checked_out)

    tests_jobs = []
    tests_logs = {}
    for idx, name in enumerate(parity.REQUIRED_TESTS_SHARD_JOBS, start=2001):
        tests_jobs.append({
            "id": idx, "name": name, "status": "completed", "conclusion": "success",
            "run_attempt": tests_attempt, "head_sha": pr_head,
        })
        tests_logs[idx] = _sample_checkout_log(checked_out)

    checked_out_info = {
        "sha": checked_out,
        "tree": {"sha": TREE_SHA},
        "parents": [{"sha": BASE_SHA}, {"sha": pr_head}] if checked_out != pr_head else [{"sha": BASE_SHA}],
    }
    pr_head_info = {
        "sha": pr_head,
        "tree": {"sha": TREE_SHA},
        "parents": [{"sha": BASE_SHA}],
    }
    return {
        "pr_head": pr_head,
        "ci_run": ci_run,
        "ci_jobs": ci_jobs,
        "ci_job_logs": ci_logs,
        "tests_run": tests_run,
        "tests_jobs": tests_jobs,
        "tests_job_logs": tests_logs,
        "checked_out_commit_info": checked_out_info,
        "pr_head_commit_info": pr_head_info,
    }


def _build_real_git_merge_workspace(workspace: Path) -> tuple[str, str]:
    """Create a real git repo with a PR commit and a distinct merge commit (same tree) checked out."""
    env = _clean_env()
    env.update({
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    })

    def git(*args: str) -> str:
        p = subprocess.run(["git", *args], cwd=workspace, env=env, capture_output=True, text=True, check=True)
        return p.stdout.strip()

    git("init", "-b", "main")
    (workspace / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    git("add", "pyproject.toml")
    git("commit", "-m", "base commit")
    base_sha = git("rev-parse", "HEAD")

    git("checkout", "-b", "pr-branch")
    tests_dir = workspace / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test_0_param.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n', [1, 2])\ndef test_param(n):\n    assert n > 0\n",
        encoding="utf-8",
    )
    (tests_dir / "test_1_skip.py").write_text(
        "import pytest\n@pytest.mark.skip(reason='static')\ndef test_static_skip():\n    assert False\n"
        "def test_runtime_skip():\n    pytest.skip('runtime')\n",
        encoding="utf-8",
    )
    (tests_dir / "test_2_xfail.py").write_text(
        "import pytest\n@pytest.mark.xfail(reason='expected')\ndef test_xfail():\n    assert False\n"
        "@pytest.mark.xfail(strict=False, reason='xpass')\ndef test_xpass():\n    assert True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_3_subtest.py").write_text(
        "import unittest\nclass Cases(unittest.TestCase):\n    def test_subtests(self):\n"
        "        for i in range(2):\n            with self.subTest(i=i):\n                self.assertGreaterEqual(i, 0)\n"
        "        with self.subTest(kind='skip'):\n            self.skipTest('subtest skip')\n",
        encoding="utf-8",
    )
    for rel in MIND_TESTS:
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"def test_{target.stem}():\n    assert True\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "pr head commit")
    pr_head = git("rev-parse", "HEAD")

    # Create a distinct GitHub-style merge commit (--no-ff) with identical tree to pr_head!
    git("checkout", "main")
    git("merge", "--no-ff", "pr-branch", "-m", f"Merge {pr_head} into {base_sha}")
    merge_sha = git("rev-parse", "HEAD")
    assert merge_sha != pr_head
    assert git("rev-parse", f"{merge_sha}^{{tree}}") == git("rev-parse", f"{pr_head}^{{tree}}")
    return pr_head, merge_sha


def test_workflow_structure_and_bash_syntax_enforce_provenance_first():
    wf = _load_workflow()
    triggers = wf[True]  # YAML 1.1: on -> True
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"pr_head", "ci_run_id", "ci_run_attempt", "tests_run_id", "tests_run_attempt"}
    assert wf["permissions"] == {"contents": "read", "actions": "read"}
    assert set(wf["jobs"]) == {"resolve-provenance", "serial", "compare"}
    # Expensive serial legs MUST depend on resolve-provenance succeeding first.
    assert wf["jobs"]["serial"]["needs"] == ["resolve-provenance"]
    assert wf["jobs"]["compare"]["needs"] == ["resolve-provenance", "serial"]
    assert wf["jobs"]["serial"]["strategy"] == {
        "fail-fast": False,
        "matrix": {"python-version": ["3.11", "3.12", "3.13"]},
    }
    # serial must check out the resolved checked_out_sha, NOT raw inputs.pr_head!
    checkout_steps = [s for s in wf["jobs"]["serial"]["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkout_steps) == 1
    assert checkout_steps[0]["with"]["ref"] == "${{ needs.resolve-provenance.outputs.checked_out_sha }}"

    bash = _bash()
    for job_id, job in wf["jobs"].items():
        for step in job["steps"]:
            if str(step.get("uses", "")).startswith("actions/setup-python@"):
                assert "cache" not in (step.get("with") or {})
            if "run" in step:
                check = subprocess.run([bash, "-n"], input=step["run"], text=True, capture_output=True, timeout=15)
                assert check.returncode == 0, f"bash -n failed in {job_id}::{step.get('name')}: {check.stderr}"


def test_parse_checkout_sha_handles_pr_merge_log_and_fails_closed_on_absent_or_mixed():
    sha, probs = parity.parse_checkout_sha_from_log(_sample_checkout_log(MERGE_COMMIT_SHA))
    assert sha == MERGE_COMMIT_SHA and probs == []

    # Absent log.
    sha, probs = parity.parse_checkout_sha_from_log("")
    assert sha is None and probs

    # Missing git log -1 --format=%H output.
    sha, probs = parity.parse_checkout_sha_from_log("HEAD is now at 1d804bc Merge ...\n")
    assert sha is None and any("absent checkout SHA" in p for p in probs)

    # Mixed checkout SHAs in the same job log.
    mixed = _sample_checkout_log(MERGE_COMMIT_SHA) + _sample_checkout_log(PR_HEAD_SHA)
    sha, probs = parity.parse_checkout_sha_from_log(mixed)
    assert sha is None and any("mixed checkout SHAs" in p for p in probs)

    # Contradictory HEAD is now at prefix.
    contradictory = _sample_checkout_log(MERGE_COMMIT_SHA, short="67b2b50")
    sha, probs = parity.parse_checkout_sha_from_log(contradictory)
    assert sha is None and any("contradictory checkout log" in p for p in probs)


def test_verify_runs_provenance_accepts_pr2289_merge_commit_and_rejects_all_tampering():
    base = _make_provenance_fixture()
    res = parity.verify_runs_provenance(**base)
    assert res["ok"] is True, res["problems"]
    assert res["pr_head"] == PR_HEAD_SHA
    assert res["checked_out_sha"] == MERGE_COMMIT_SHA
    assert res["checkout_matches_pr_head"] is False
    assert res["same_tree_as_pr_head"] is True

    # 1. Mixed checked-out commit across shard jobs (e.g. one shard checked out raw PR head).
    mixed_shards = deepcopy(base)
    mixed_shards["tests_job_logs"][2004] = _sample_checkout_log(PR_HEAD_SHA)
    r1 = parity.verify_runs_provenance(**mixed_shards)
    assert r1["ok"] is False and any("mixed checked-out commits" in p for p in r1["problems"])

    # 2. Absent job log on one shard job.
    absent_log = deepcopy(base)
    del absent_log["ci_job_logs"][1005]
    r2 = parity.verify_runs_provenance(**absent_log)
    assert r2["ok"] is False and any("absent job log" in p for p in r2["problems"])

    # 3. Wrong workflow identity (passing tests.yml as ci_run_id).
    wrong_wf = deepcopy(base)
    wrong_wf["ci_run"]["path"] = ".github/workflows/tests.yml"
    r3 = parity.verify_runs_provenance(**wrong_wf)
    assert r3["ok"] is False and any("workflow path" in p for p in r3["problems"])

    # 4. Duplicate run IDs.
    dup_run = deepcopy(base)
    dup_run["tests_run"]["id"] = dup_run["ci_run"]["id"]
    r4 = parity.verify_runs_provenance(**dup_run)
    assert r4["ok"] is False and any("distinct runs" in p for p in r4["problems"])

    # 5. Mixed attempt identity (one shard job from attempt 1 while run is attempt 2).
    mixed_attempt = deepcopy(base)
    mixed_attempt["ci_run"]["run_attempt"] = 2
    for j in mixed_attempt["ci_jobs"][:-1]:
        j["run_attempt"] = 2
    r5 = parity.verify_runs_provenance(**mixed_attempt)
    assert r5["ok"] is False and any("run_attempt" in p for p in r5["problems"])

    # 6. Explicit expected_ci_attempt mismatch.
    r6 = parity.verify_runs_provenance(**base, expected_ci_attempt=2)
    assert r6["ok"] is False and any("expected_attempt" in p for p in r6["problems"])

    # 7. Uncompleted shard job.
    in_prog = deepcopy(base)
    in_prog["tests_jobs"][0]["status"] = "in_progress"
    r7 = parity.verify_runs_provenance(**in_prog)
    assert r7["ok"] is False and any("not 'completed'" in p for p in r7["problems"])

    # 8. Unrelated merge commit whose parents do not contain pr_head.
    unrelated = deepcopy(base)
    unrelated["checked_out_commit_info"]["parents"] = [{"sha": BASE_SHA}, {"sha": ALT_MERGE_SHA}]
    r8 = parity.verify_runs_provenance(**unrelated)
    assert r8["ok"] is False and any("neither pr_head" in p for p in r8["problems"])


def test_end_to_end_real_merge_commit_serial_vs_four_shard_parity_and_refusals(tmp_path):
    """Run verbatim serial script on a real merge commit and prove provenance + parity enforcement."""
    pr_head, merge_sha = _build_real_git_merge_workspace(tmp_path)

    # 1. Run verbatim serial step from shard-parity-measure.yml on merge_sha with pr_head recorded separately.
    wf = _load_workflow()
    serial_step = [s for s in wf["jobs"]["serial"]["steps"] if s.get("name") == "Run serial suite with full phase evidence"][0]
    serial_py = _extract_heredoc_python(serial_step["run"])
    proc = subprocess.run(
        [sys.executable, "-", "3.13", merge_sha, pr_head],
        input=serial_py,
        cwd=tmp_path,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    serial_dir = tmp_path / "serial"
    serial_meta = json.loads((serial_dir / "meta.json").read_text(encoding="utf-8"))
    assert serial_meta["checked_out_sha"] == merge_sha
    assert serial_meta["pr_head"] == pr_head
    assert serial_meta["checked_out_sha"] != serial_meta["pr_head"]

    # 2. Run 4 isolated shards on the exact same merge_sha checkout.
    plugin_dir = tmp_path / "shard-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "wd_shard_plugin.py").write_text(SHARD_PLUGIN_SOURCE, encoding="utf-8")
    shards_root = tmp_path / "shards"
    shards_root.mkdir()
    base_env = _clean_env()
    base_env["PYTHONPATH"] = str(plugin_dir.resolve())
    for idx in range(4):
        folder = shards_root / f"unified-shard-{idx}"
        folder.mkdir()
        sf, tc, tr = folder / "shard-files.json", folder / "tests-collected.json", folder / "tests-reports.jsonl"
        p_t = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/", "-v", "--tb=short", "-p", "wd_shard_plugin"],
            cwd=tmp_path,
            env=dict(base_env, WD_SHARD_INDEX=str(idx), WD_SHARD_COUNT="4",
                     WD_SHARD_FILES_OUT=str(sf.resolve()), WD_COLLECT_OUT=str(tc.resolve()), WD_REPORTS_OUT=str(tr.resolve())),
            capture_output=True, text=True, timeout=60,
        )
        assert p_t.returncode == 0, p_t.stdout + p_t.stderr
        mind_exit = None
        if idx == 0:
            mc, mr = folder / "mind-collected.json", folder / "mind-reports.jsonl"
            p_m = subprocess.run(
                [sys.executable, "-m", "pytest", *MIND_TESTS, "-v", "--tb=short", "-p", "wd_shard_plugin"],
                cwd=tmp_path,
                env=dict(base_env, WD_COLLECT_OUT=str(mc.resolve()), WD_REPORTS_OUT=str(mr.resolve())),
                capture_output=True, text=True, timeout=60,
            )
            assert p_m.returncode == 0, p_m.stdout + p_m.stderr
            mind_exit = p_m.returncode
        (folder / "meta.json").write_text(json.dumps({
            "workflow": "tests", "python_version": "3.13", "shard_index": idx, "shard_count": 4,
            "shard_files": json.loads(sf.read_text(encoding="utf-8")),
            "pytest_exit_tests": p_t.returncode, "elapsed_seconds_tests": 0.4,
            "pytest_exit_mind": mind_exit, "elapsed_seconds_mind": 0.2 if idx == 0 else None,
        }, indent=2), encoding="utf-8")

    # 3. Build verified provenance JSON for (pr_head, merge_sha).
    prov = parity.verify_runs_provenance(**_make_provenance_fixture(pr_head=pr_head, checked_out=merge_sha))
    assert prov["ok"] is True
    prov_file = tmp_path / "provenance.json"
    prov_file.write_text(json.dumps(prov, indent=2), encoding="utf-8")

    def run_cli(*, prov_path: Path = prov_file, checked_out: str = merge_sha, exp_pr_head: str = pr_head, py_ver: str = "3.13", json_out: Path | None = None):
        cmd = [
            sys.executable, str(COMPARATOR_PATH), "compare",
            "--serial-dir", str(serial_dir),
            "--shards-dir", str(shards_root),
            "--shard-prefix", "unified-shard-",
            "--shard-count", "4",
            "--python-version", py_ver,
            "--expected-checked-out-sha", checked_out,
            "--expected-pr-head", exp_pr_head,
            "--provenance-json", str(prov_path),
        ]
        if json_out is not None:
            cmd.extend(["--json-out", str(json_out)])
        return subprocess.run(cmd, env=_clean_env(), capture_output=True, text=True, timeout=60)

    # Control: exact pass on merge_sha with pr_head recorded separately.
    out_json = tmp_path / "report.json"
    ok = run_cli(json_out=out_json)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    rep = json.loads(out_json.read_text(encoding="utf-8"))
    assert rep["ok"] is True
    assert rep["checked_out_sha"] == merge_sha
    assert rep["pr_head"] == pr_head
    assert rep["tests"]["serial_executed"] == rep["tests"]["sharded_executed"] == 7
    assert rep["mind"]["serial_executed"] == rep["mind"]["sharded_executed"] == 10
    assert rep["tests"]["serial_subtests"] == rep["tests"]["sharded_subtests"] == {"passed": 2, "skipped": 1}

    # Regression for draft #2290 bug: serial ran on raw pr_head while shards ran on merge_sha -> MUST fail!
    bug_serial = tmp_path / "serial-raw-pr-head"
    shutil.copytree(serial_dir, bug_serial)
    sm = json.loads((bug_serial / "meta.json").read_text(encoding="utf-8"))
    sm["checked_out_sha"] = pr_head
    (bug_serial / "meta.json").write_text(json.dumps(sm), encoding="utf-8")
    bug_res = parity.compare_parity(
        serial_dir=bug_serial, shards_dir=shards_root, shard_prefix="unified-shard-",
        shard_count=4, python_version="3.13",
        expected_checked_out_sha=merge_sha, expected_pr_head=pr_head, provenance=prov,
    )
    assert bug_res["ok"] is False and any("serial checked_out_sha" in p for p in bug_res["problems"])

    # Absent provenance file -> MUST fail!
    no_prov = run_cli(prov_path=tmp_path / "missing-provenance.json")
    assert no_prov.returncode != 0 and "missing provenance evidence" in no_prov.stdout

    # Wrong workflow in shard meta.json -> MUST fail!
    backup = tmp_path / "shards-backup"
    shutil.copytree(shards_root, backup)

    def reset_shards():
        shutil.rmtree(shards_root)
        shutil.copytree(backup, shards_root)

    m0p = shards_root / "unified-shard-0" / "meta.json"
    m0 = json.loads(m0p.read_text(encoding="utf-8"))
    m0["workflow"] = "ci"
    m0p.write_text(json.dumps(m0), encoding="utf-8")
    wf_bad = run_cli()
    assert wf_bad.returncode != 0 and "workflow 'ci' != 'tests'" in wf_bad.stdout

    # Outcome flip (passed -> skipped) -> MUST fail!
    reset_shards()
    r0p = shards_root / "unified-shard-0" / "tests-reports.jsonl"
    ents = [json.loads(ln) for ln in r0p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for e in ents:
        if not e.get("subtest") and e["when"] == "call" and e["outcome"] == "passed":
            e["outcome"] = "skipped"
            break
    r0p.write_text("\n".join(json.dumps(e) for e in ents) + "\n", encoding="utf-8")
    flip = run_cli()
    assert flip.returncode != 0 and "different phase/subtest outcomes" in flip.stdout

    # Subtest outcome flip -> MUST fail!
    reset_shards()
    r3p = shards_root / "unified-shard-3" / "tests-reports.jsonl"
    ents3 = [json.loads(ln) for ln in r3p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for e in ents3:
        if e.get("subtest") and e["outcome"] == "passed":
            e["outcome"] = "skipped"
            break
    r3p.write_text("\n".join(json.dumps(e) for e in ents3) + "\n", encoding="utf-8")
    sub_flip = run_cli()
    assert sub_flip.returncode != 0 and "different phase/subtest outcomes" in sub_flip.stdout

    # Extra unexpected shard directory -> MUST fail!
    reset_shards()
    (shards_root / "unified-shard-4").mkdir()
    extra_dir = run_cli()
    assert extra_dir.returncode != 0 and "shard directories mismatch" in extra_dir.stdout


def test_gh_api_helpers_decode_utf8_with_cp1252_undefined_byte_under_non_utf8_host_default(tmp_path):
    """Regression for Windows cp1252 byte 0x81 crash in subprocess._readerthread on real job logs."""
    # U+2081 ('₁') encodes to UTF-8 b'\xe2\x82\x81', whose byte 0x81 is undefined in cp1252.
    utf8_with_0x81 = "2026-12-08T23:12:41Z \u2081 log line\n"
    raw_bytes = utf8_with_0x81.encode("utf-8")
    assert b"\x81" in raw_bytes
    with pytest.raises(UnicodeDecodeError):
        raw_bytes.decode("cp1252")

    # Run inside a real child Python process with PYTHONUTF8=0 (and LC_ALL=C on POSIX)
    # driving a real OS pipe via subprocess.run so _readerthread is exercised end-to-end.
    probe = (
        "import json, subprocess, sys\n"
        f"sys.path.insert(0, {str(ROOT / 'tools')!r})\n"
        "import compare_ci_shard_parity as parity\n"
        "orig_run = subprocess.run\n"
        "payload_map = {\n"
        "    'repos/o/r/actions/jobs/1/logs': ('2026-12-08T23:12:41Z \\x1b[36;1m\\u2081\\x1b[0m ok\\n').encode('utf-8'),\n"
        "    'repos/o/r/actions/runs/1': json.dumps({'name': 'CI \\u2081', 'ok': True}, ensure_ascii=False).encode('utf-8'),\n"
        "}\n"
        "def fake_gh_run(cmd, *args, **kwargs):\n"
        "    assert cmd[:2] == ['gh', 'api'], cmd\n"
        "    assert not kwargs.get('text') and not kwargs.get('universal_newlines'), kwargs\n"
        "    endpoint = cmd[-1]\n"
        "    data = payload_map[endpoint]\n"
        "    emitter = f'import sys; sys.stdout.buffer.write({data!r})'\n"
        "    return orig_run([sys.executable, '-c', emitter], *args, **kwargs)\n"
        "parity.subprocess.run = fake_gh_run\n"
        "txt = parity._gh_api_text('repos/o/r/actions/jobs/1/logs')\n"
        "assert '\\u2081' in txt, repr(txt)\n"
        "obj = parity._gh_api_json('repos/o/r/actions/runs/1')\n"
        "assert obj == {'name': 'CI \\u2081', 'ok': True}, repr(obj)\n"
        "print('NON_UTF8_HOST_OK')\n"
    )
    env = _clean_env()
    env["PYTHONUTF8"] = "0"
    env["LC_ALL"] = "C"
    done = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", probe],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "NON_UTF8_HOST_OK" in done.stdout


def test_gh_api_helpers_fail_clearly_on_invalid_utf8_invalid_json_and_errors(monkeypatch, capsys):
    def _stub(stdout: bytes, stderr: bytes = b"", returncode: int = 0):
        def _fake_run(cmd, *args, **kwargs):
            assert not kwargs.get("text") and not kwargs.get("universal_newlines")
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)
        monkeypatch.setattr(parity.subprocess, "run", _fake_run)

    # Invalid UTF-8 in _gh_api_text.
    _stub(b"prefix\xff\x81suffix")
    with pytest.raises(RuntimeError, match="repos/o/r/logs.*invalid UTF-8 text bytes"):
        parity._gh_api_text("repos/o/r/logs")

    # Invalid UTF-8 in _gh_api_json.
    _stub(b'{"k":"\xff\x81"}')
    with pytest.raises(RuntimeError, match="repos/o/r/run.*invalid UTF-8 JSON bytes"):
        parity._gh_api_json("repos/o/r/run")

    # Invalid JSON in _gh_api_json.
    _stub(b"{not-valid-json")
    with pytest.raises(RuntimeError, match="repos/o/r/run.*invalid JSON"):
        parity._gh_api_json("repos/o/r/run")

    # Non-zero exit with non-UTF-8 stderr bytes still fails clearly without UnicodeDecodeError.
    _stub(b"", stderr=b"http 500 \xff\x81 fail", returncode=22)
    with pytest.raises(RuntimeError, match=r"repos/o/r/err failed \(rc=22\)"):
        parity._gh_api_text("repos/o/r/err")

    # CLI main() converts RuntimeError into a clean exit 1 with ERROR on stderr.
    rc = parity.main([
        "verify-provenance",
        "--repo", "o/r",
        "--pr-head", PR_HEAD_SHA,
        "--ci-run-id", "1",
        "--tests-run-id", "2",
    ])
    assert rc == 1
    assert "ERROR: gh api repos/o/r/actions/runs/1 failed (rc=22)" in capsys.readouterr().err


@pytest.mark.parametrize("cli_mode", ["hosted_gh_2_93_plus", "local_gh_2_92"])
def test_gh_api_text_covers_both_hosted_escape_flag_and_local_gh_2_92_without_leaking_controls(
    monkeypatch, capsys, cli_mode
):
    """Reproduce run 48245975580/job 148104434410: hosted gh requires --allow-escape-sequences, gh 2.92 rejects it."""
    log_with_ansi = (
        "2026-12-09T05:09:37.1000000Z \x1b[36;1mRun actions/checkout@v7\x1b[0m\n"
        + _sample_checkout_log(MERGE_COMMIT_SHA)
    ).encode("utf-8")
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd, *args, **kwargs):
        assert not kwargs.get("text") and not kwargs.get("universal_newlines")
        seen_cmds.append(list(cmd))
        has_flag = "--allow-escape-sequences" in cmd
        endpoint = cmd[-1]
        if endpoint.endswith("/logs"):
            if cli_mode == "hosted_gh_2_93_plus":
                if not has_flag:
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout=b"",
                        stderr=b"the response contains terminal escape sequences; pass --allow-escape-sequences to output it anyway\n",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout=log_with_ansi, stderr=b"")
            # local_gh_2_92: rejects --allow-escape-sequences as an unknown flag, succeeds on plain gh api.
            if has_flag:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=b"", stderr=b"unknown flag: --allow-escape-sequences\nUsage:  gh api <endpoint> [flags]\n"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=log_with_ansi, stderr=b"")
        # JSON endpoints must never receive --allow-escape-sequences.
        assert not has_flag, cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=b'{"ok": true}', stderr=b"")

    monkeypatch.setattr(parity.subprocess, "run", _fake_run)

    # 1. Job log fetch succeeds across both CLI versions and parses exact checkout SHA cleanly.
    text = parity._gh_api_text("repos/o/r/actions/jobs/148063971787/logs")
    sha, probs = parity.parse_checkout_sha_from_log(text)
    assert sha == MERGE_COMMIT_SHA and probs == []
    if cli_mode == "hosted_gh_2_93_plus":
        assert seen_cmds == [["gh", "api", "--allow-escape-sequences", "repos/o/r/actions/jobs/148063971787/logs"]]
    else:
        assert seen_cmds == [
            ["gh", "api", "--allow-escape-sequences", "repos/o/r/actions/jobs/148063971787/logs"],
            ["gh", "api", "repos/o/r/actions/jobs/148063971787/logs"],
        ]

    # 2. JSON helper never passes --allow-escape-sequences.
    assert parity._gh_api_json("repos/o/r/actions/runs/1") == {"ok": True}

    # 3. Strict validation still refuses ANSI/control sequences injected into the checkout SHA line itself.
    corrupted = (
        "2026-12-09T05:09:37.9507525Z [command]/usr/bin/git log -1 --format=%H\n"
        f"2026-12-09T05:09:37.9508910Z \x1b[31m{MERGE_COMMIT_SHA}\x1b[0m\n"
    )
    bad_sha, bad_probs = parity.parse_checkout_sha_from_log(corrupted)
    assert bad_sha is None and bad_probs

    # 4. Raw terminal escapes/controls in gh stderr never reach stdout/stderr when failing closed.
    def _fail_with_esc(cmd, *args, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout=b"",
            stderr=b"HTTP 502 \x1b[31m\x1b]0;pwn\x07boom\x1b[0m\x07\n",
        )

    monkeypatch.setattr(parity.subprocess, "run", _fail_with_esc)
    rc = parity.main([
        "verify-provenance",
        "--repo", "o/r",
        "--pr-head", PR_HEAD_SHA,
        "--ci-run-id", "1",
        "--tests-run-id", "2",
    ])
    assert rc == 1
    captured = capsys.readouterr()
    assert "\x1b" not in captured.out and "\x1b" not in captured.err
    assert "\x07" not in captured.out and "\x07" not in captured.err
    assert "HTTP 502 boom" in captured.err


