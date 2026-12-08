"""Contract and end-to-end proof for same-head per-Python serial vs four-shard parity."""
from __future__ import annotations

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
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "shard-parity-measure.yml"
COMPARATOR_PATH = ROOT / "tools" / "compare_ci_shard_parity.py"

HEAD_A = "67b2b50e5780b64c92dc9d358f9b02fe0953f2ad"
HEAD_B = "c2abac7aa69db1399f9d8e924881cfeaa76a1818"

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


def _load_workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _extract_heredoc_python(run_text: str) -> str:
    match = re.search(r"<<'EOF'\n(.*)\nEOF\s*$", run_text, re.DOTALL)
    assert match, "expected inline Python heredoc"
    return match.group(1)


def _build_synthetic_workspace(workspace: Path) -> None:
    (workspace / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    tests_dir = workspace / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test_0_param.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('n', [1, 2])\n"
        "def test_param(n):\n    assert n > 0\n",
        encoding="utf-8",
    )
    (tests_dir / "test_1_skip.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='static')\n"
        "def test_static_skip():\n    assert False\n"
        "def test_runtime_skip():\n    pytest.skip('runtime')\n",
        encoding="utf-8",
    )
    (tests_dir / "test_2_xfail.py").write_text(
        "import pytest\n"
        "@pytest.mark.xfail(reason='expected')\n"
        "def test_xfail():\n    assert False\n"
        "@pytest.mark.xfail(strict=False, reason='xpass')\n"
        "def test_xpass():\n    assert True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_3_subtest.py").write_text(
        "import unittest\n"
        "class Cases(unittest.TestCase):\n"
        "    def test_subtests(self):\n"
        "        for i in range(2):\n"
        "            with self.subTest(i=i):\n"
        "                self.assertGreaterEqual(i, 0)\n"
        "        with self.subTest(kind='skip'):\n"
        "            self.skipTest('subtest skip')\n",
        encoding="utf-8",
    )
    for rel in MIND_TESTS:
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"def test_{target.stem}():\n    assert True\n", encoding="utf-8")


def _produce_serial_and_shards(workspace: Path, py_ver: str = "3.13") -> tuple[Path, Path]:
    wf = _load_workflow()
    serial_step = [s for s in wf["jobs"]["serial"]["steps"] if s.get("name") == "Run serial suite with full phase evidence"][0]
    serial_py = _extract_heredoc_python(serial_step["run"])
    proc = subprocess.run(
        [sys.executable, "-", py_ver, HEAD_A],
        input=serial_py,
        cwd=workspace,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    serial_dir = workspace / "serial"

    plugin_dir = workspace / "shard-plugin"
    plugin_dir.mkdir(exist_ok=True)
    (plugin_dir / "wd_shard_plugin.py").write_text(SHARD_PLUGIN_SOURCE, encoding="utf-8")
    shards_root = workspace / "shards"
    shards_root.mkdir(exist_ok=True)

    base_env = _clean_env()
    base_env["PYTHONPATH"] = str(plugin_dir.resolve())
    for idx in range(4):
        folder = shards_root / f"unified-shard-{idx}"
        folder.mkdir()
        sf = folder / "shard-files.json"
        tc = folder / "tests-collected.json"
        tr = folder / "tests-reports.jsonl"
        p_t = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/", "-v", "--tb=short", "-p", "wd_shard_plugin"],
            cwd=workspace,
            env=dict(
                base_env,
                WD_SHARD_INDEX=str(idx),
                WD_SHARD_COUNT="4",
                WD_SHARD_FILES_OUT=str(sf.resolve()),
                WD_COLLECT_OUT=str(tc.resolve()),
                WD_REPORTS_OUT=str(tr.resolve()),
            ),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert p_t.returncode == 0, p_t.stdout + p_t.stderr
        mind_exit = None
        if idx == 0:
            mc = folder / "mind-collected.json"
            mr = folder / "mind-reports.jsonl"
            p_m = subprocess.run(
                [sys.executable, "-m", "pytest", *MIND_TESTS, "-v", "--tb=short", "-p", "wd_shard_plugin"],
                cwd=workspace,
                env=dict(base_env, WD_COLLECT_OUT=str(mc.resolve()), WD_REPORTS_OUT=str(mr.resolve())),
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert p_m.returncode == 0, p_m.stdout + p_m.stderr
            mind_exit = p_m.returncode
        meta = {
            "workflow": "tests",
            "python_version": py_ver,
            "shard_index": idx,
            "shard_count": 4,
            "shard_files": json.loads(sf.read_text(encoding="utf-8")),
            "pytest_exit_tests": p_t.returncode,
            "elapsed_seconds_tests": 0.5,
            "pytest_exit_mind": mind_exit,
            "elapsed_seconds_mind": 0.2 if idx == 0 else None,
        }
        (folder / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return serial_dir, shards_root


def _run_comparator(
    serial_dir: Path,
    shards_dir: Path,
    *,
    expected_head: str = HEAD_A,
    shard_run_head: str | None = HEAD_A,
    python_version: str = "3.13",
    json_out: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        str(COMPARATOR_PATH),
        "--serial-dir", str(serial_dir),
        "--shards-dir", str(shards_dir),
        "--shard-prefix", "unified-shard-",
        "--shard-count", "4",
        "--python-version", python_version,
        "--expected-head", expected_head,
    ]
    if shard_run_head is not None:
        cmd.extend(["--shard-run-head", shard_run_head])
    if json_out is not None:
        cmd.extend(["--json-out", str(json_out)])
    return subprocess.run(cmd, env=_clean_env(), capture_output=True, text=True, timeout=60)


def test_workflow_is_advisory_dispatch_only_and_reuses_existing_sharded_runs():
    wf = _load_workflow()
    triggers = wf[True]  # YAML 1.1: on -> True
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"head", "ci_run_id", "tests_run_id"}
    assert all(inputs[k]["required"] is True for k in ("head", "ci_run_id", "tests_run_id"))
    assert wf["permissions"] == {"contents": "read", "actions": "read"}
    assert set(wf["jobs"]) == {"serial", "compare"}
    assert wf["jobs"]["serial"]["strategy"] == {
        "fail-fast": False,
        "matrix": {"python-version": ["3.11", "3.12", "3.13"]},
    }
    for job in wf["jobs"].values():
        for step in job["steps"]:
            if str(step.get("uses", "")).startswith("actions/setup-python@"):
                assert "cache" not in (step.get("with") or {})
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    for path in MIND_TESTS:
        assert path in text
    assert "tools/compare_ci_shard_parity.py" in text
    assert "libvoikko1 voikko-fi" in text
    assert "SubtestReport" in text


def test_verbatim_serial_vs_four_shard_parity_passes_and_catches_every_mismatch(tmp_path):
    _build_synthetic_workspace(tmp_path)
    serial_dir, shards_dir = _produce_serial_and_shards(tmp_path, py_ver="3.13")
    report_path = tmp_path / "parity.json"

    # 1. Clean exact match.
    ok = _run_comparator(serial_dir, shards_dir, json_out=report_path)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["tests"]["serial_executed"] == report["tests"]["sharded_executed"] == 7
    assert report["mind"]["serial_executed"] == report["mind"]["sharded_executed"] == 10
    assert report["tests"]["serial_subtests"] == report["tests"]["sharded_subtests"] == {"passed": 2, "skipped": 1}

    # Snapshot clean shards for mutation cases.
    backup = tmp_path / "shards-backup"
    shutil.copytree(shards_dir, backup)

    def reset():
        shutil.rmtree(shards_dir)
        shutil.copytree(backup, shards_dir)

    # 2. Head provenance refusal (missing shard_run_head when meta.json omits head).
    no_head = _run_comparator(serial_dir, shards_dir, shard_run_head=None)
    assert no_head.returncode != 0 and "lack head provenance" in no_head.stdout

    # 3. Cross-head refusal.
    bad_head = _run_comparator(serial_dir, shards_dir, shard_run_head=HEAD_B)
    assert bad_head.returncode != 0 and "shard_run_head" in bad_head.stdout

    # 4. Outcome flip (passed -> skipped on one node ID while counts stay identical).
    rep0 = shards_dir / "unified-shard-0" / "tests-reports.jsonl"
    entries = [json.loads(ln) for ln in rep0.read_text(encoding="utf-8").splitlines() if ln.strip()]
    flipped = False
    for e in entries:
        if not e.get("subtest") and e["when"] == "call" and e["outcome"] == "passed":
            e["outcome"] = "skipped"
            flipped = True
            break
    assert flipped
    rep0.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    flip_res = _run_comparator(serial_dir, shards_dir)
    assert flip_res.returncode != 0 and "different phase/subtest outcomes" in flip_res.stdout

    # 5. Subtest outcome flip (passed -> skipped inside SubtestReport).
    reset()
    rep3 = shards_dir / "unified-shard-3" / "tests-reports.jsonl"
    entries3 = [json.loads(ln) for ln in rep3.read_text(encoding="utf-8").splitlines() if ln.strip()]
    sub_flipped = False
    for e in entries3:
        if e.get("subtest") and e["outcome"] == "passed":
            e["outcome"] = "skipped"
            sub_flipped = True
            break
    assert sub_flipped
    rep3.write_text("\n".join(json.dumps(e) for e in entries3) + "\n", encoding="utf-8")
    sub_res = _run_comparator(serial_dir, shards_dir)
    assert sub_res.returncode != 0 and "different phase/subtest outcomes" in sub_res.stdout

    # 6. Dropped node ID.
    reset()
    col1 = shards_dir / "unified-shard-1" / "tests-collected.json"
    rep1 = shards_dir / "unified-shard-1" / "tests-reports.jsonl"
    ids1 = json.loads(col1.read_text(encoding="utf-8"))
    dropped = ids1.pop()
    col1.write_text(json.dumps(ids1), encoding="utf-8")
    kept = [ln for ln in rep1.read_text(encoding="utf-8").splitlines() if json.loads(ln)["nodeid"] != dropped]
    rep1.write_text("\n".join(kept) + "\n", encoding="utf-8")
    drop_res = _run_comparator(serial_dir, shards_dir)
    assert drop_res.returncode != 0 and "collected parity mismatch" in drop_res.stdout

    # 7. Duplicate Mind execution on shard 1.
    reset()
    m1_path = shards_dir / "unified-shard-1" / "meta.json"
    m1 = json.loads(m1_path.read_text(encoding="utf-8"))
    m1["pytest_exit_mind"] = 0
    m1_path.write_text(json.dumps(m1), encoding="utf-8")
    dup_mind = _run_comparator(serial_dir, shards_dir)
    assert dup_mind.returncode != 0 and "unexpected duplicate Mind execution" in dup_mind.stdout

    # 8. Backward compatibility with xdist-measure runner.txt + *-collected.txt format.
    reset()
    legacy_serial = tmp_path / "legacy-serial"
    legacy_serial.mkdir()
    shutil.copy(serial_dir / "tests-reports.jsonl", legacy_serial / "tests-reports.jsonl")
    shutil.copy(serial_dir / "mind-reports.jsonl", legacy_serial / "mind-reports.jsonl")
    (legacy_serial / "tests-collected.txt").write_text(
        "\n".join(json.loads((serial_dir / "tests-collected.json").read_text(encoding="utf-8"))) + "\n",
        encoding="utf-8",
    )
    (legacy_serial / "mind-collected.txt").write_text(
        "\n".join(json.loads((serial_dir / "mind-collected.json").read_text(encoding="utf-8"))) + "\n",
        encoding="utf-8",
    )
    (legacy_serial / "runner.txt").write_text(
        f"mode=serial\nhead={HEAD_A}\nPython 3.13.18\npytest_exit_tests=0\nelapsed_seconds_tests=1.0\npytest_exit_mind=0\nelapsed_seconds_mind=0.2\n",
        encoding="utf-8",
    )
    legacy_ok = _run_comparator(legacy_serial, shards_dir)
    assert legacy_ok.returncode == 0, legacy_ok.stdout + legacy_ok.stderr
