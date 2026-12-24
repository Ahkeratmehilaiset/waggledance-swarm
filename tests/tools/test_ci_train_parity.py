# SPDX-License-Identifier: BUSL-1.1
"""Offline synthetic-repo unit tests for tools/ci_train_parity.py."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "ci_train_parity.py"
VETO_SCANNER = ROOT / "tools" / "check_bridge_changes_requested.py"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Train Test",
            "GIT_AUTHOR_EMAIL": "train-test@example.invalid",
            "GIT_COMMITTER_NAME": "Train Test",
            "GIT_COMMITTER_EMAIL": "train-test@example.invalid",
            "GIT_AUTHOR_DATE": "2026-12-12T00:00:00Z",
            "GIT_COMMITTER_DATE": "2026-12-12T00:00:00Z",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.autocrlf=false", "-c", "core.quotePath=false", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args} failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    return proc


def _init_repo(path: Path, initial_files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Train Test")
    _git(path, "config", "user.email", "train-test@example.invalid")
    for rel, content in initial_files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8", newline="\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial base")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _commit_on_new_branch(
    repo: Path,
    base: str,
    branch: str,
    updates: dict[str, str | None],
    message: str,
) -> str:
    _git(repo, "checkout", "-B", branch, base)
    for rel, content in updates.items():
        fp = repo / rel
        if content is None:
            if fp.exists():
                fp.unlink()
        else:
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _run_checker(
    args: list[str],
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, dict]:
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.stdout.strip(), f"expected JSON stdout, got stderr={proc.stderr!r}"
    return proc.returncode, json.loads(proc.stdout)


def _clean_bridge(tmp_path: Path, name: str = "bridge_clean") -> Path:
    bridge_root = tmp_path / name
    shared = bridge_root / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "events.jsonl").write_text("", encoding="utf-8")
    return bridge_root


def test_disjoint_train_passes_and_lists_veto_tasks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_alpha.py": "def test_a():\n    assert True\n",
            "tests/tools/test_hex_beta.py": "def test_b():\n    assert True\n",
        },
    )
    c1 = _commit_on_new_branch(
        repo,
        base,
        "lane-a/pr-101",
        {"tests/tools/test_hex_alpha.py": "def test_a():\n    assert 1 + 1 == 2\n"},
        "pr 101",
    )
    c2 = _commit_on_new_branch(
        repo,
        base,
        "lane-b/pr-102",
        {"tests/tools/test_hex_beta.py": "def test_b():\n    assert 2 + 2 == 4\n"},
        "pr 102",
    )

    _git(repo, "checkout", "-B", "train/batch-1", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold pr 101")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold pr 102")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    bridge_root = _clean_bridge(tmp_path)

    rc, out = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/batch-1",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps(
                {
                    "pr_number": 101,
                    "branch": "lane-a/pr-101",
                    "task_id": "lane-a/pr-101",
                    "author": "gemini-build-1",
                    "head": c1,
                }
            ),
            "--constituent",
            json.dumps(
                {
                    "pr_number": 102,
                    "branch": "lane-b/pr-102",
                    "task_id": "lane-b/pr-102",
                    "author": "grok-build-1",
                    "head": c2,
                }
            ),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc == 0, out
    assert out["ok"] is True
    assert out["mode"] == "full_merge_evidence"
    assert out["parity_ok"] is True
    assert out["veto_clear"] is True
    assert out["merge_evidence_eligible"] is True
    assert out["problems"] == []
    assert out["live_head_verified"] is True
    assert out["merge_tree_clean"] is True
    assert out["tree_equal"] is True
    assert out["pairwise_overlap"] == []
    assert out["train_class"] == "b"
    assert out["veto_scan_task_ids"] == ["train/batch-1", "lane-a/pr-101", "lane-b/pr-102"]
    assert all(c["patch_id_equal"] and c["blobs_match"] for c in out["constituents"])

    # Also verify --constituents-json tolerates UTF-8 with BOM (PowerShell 5.1 Set-Content -Encoding UTF8)
    bom_json = tmp_path / "constituents_bom.json"
    bom_json.write_text(
        json.dumps(
            [
                {
                    "pr_number": 101,
                    "branch": "lane-a/pr-101",
                    "task_id": "lane-a/pr-101",
                    "author": "gemini-build-1",
                    "head": c1,
                },
                {
                    "pr_number": 102,
                    "branch": "lane-b/pr-102",
                    "task_id": "lane-b/pr-102",
                    "author": "grok-build-1",
                    "head": c2,
                },
            ]
        ),
        encoding="utf-8-sig",
    )
    rc_bom, out_bom = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/batch-1",
            "--train-author",
            "fable-5",
            "--constituents-json",
            str(bom_json),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc_bom == 0, out_bom
    assert out_bom["ok"] is True
    assert out_bom["projected_tree"] == out["projected_tree"]


def test_no_scan_receipt_is_never_ok_and_marks_parity_only(tmp_path: Path) -> None:
    """RCO2 R2: omitting --run-veto-scan emits parity_only with veto_clear=null and ok=False."""
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_p1.py": "a = 0\n",
            "tests/tools/test_hex_p2.py": "b = 0\n",
        },
    )
    c1 = _commit_on_new_branch(repo, base, "lane-a/p1", {"tests/tools/test_hex_p1.py": "a = 1\n"}, "p1")
    c2 = _commit_on_new_branch(repo, base, "lane-b/p2", {"tests/tools/test_hex_p2.py": "b = 1\n"}, "p2")
    _git(repo, "checkout", "-B", "train/noscan", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold p1")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold p2")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    rc, out = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--constituent",
            f"lane-a/p1={c1}",
            "--constituent",
            f"lane-b/p2={c2}",
        ]
    )
    assert rc == 1
    assert out["ok"] is False
    assert out["mode"] == "parity_only"
    assert out["parity_ok"] is True
    assert out["veto_clear"] is None
    assert out["merge_evidence_eligible"] is False
    assert out["veto_scanner_path"] is None
    assert out["veto_scanner_sha256"] is None
    assert any("parity_only" in p for p in out["problems"])


def test_same_file_overlap_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {"tests/tools/test_hex_shared.py": "line1\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n"},
    )
    c1 = _commit_on_new_branch(
        repo,
        base,
        "lane-a/top",
        {"tests/tools/test_hex_shared.py": "LINE1_A\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n"},
        "edit top",
    )
    c2 = _commit_on_new_branch(
        repo,
        base,
        "lane-b/bottom",
        {"tests/tools/test_hex_shared.py": "line1\nline2\nline3\nline4\nline5\nline6\nline7\nLINE8_B\n"},
        "edit bottom",
    )
    _git(repo, "checkout", "-B", "train/overlap", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold c1")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold c2")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    rc, out = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--constituent",
            f"lane-a/top={c1}",
            "--constituent",
            f"lane-b/bottom={c2}",
        ]
    )
    assert rc == 1
    assert out["ok"] is False
    assert len(out["pairwise_overlap"]) == 1
    assert out["pairwise_overlap"][0]["files"] == ["tests/tools/test_hex_shared.py"]
    assert any("pairwise file overlap" in p for p in out["problems"])


def test_patch_id_changed_after_train_merge_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_one.py": "x = 1\n",
            "tests/tools/test_hex_two.py": "y = 1\n",
        },
    )
    c1 = _commit_on_new_branch(repo, base, "lane-a/one", {"tests/tools/test_hex_one.py": "x = 2\n"}, "one")
    c2 = _commit_on_new_branch(repo, base, "lane-b/two", {"tests/tools/test_hex_two.py": "y = 2\n"}, "two")

    _git(repo, "checkout", "-B", "train/tampered", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold c1")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold c2")
    # Silently tweak constituent 1 inside the train branch after merge
    (repo / "tests/tools/test_hex_one.py").write_text("x = 999\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "silent post-merge edit")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    rc, out = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--constituent",
            f"lane-a/one={c1}",
            "--constituent",
            f"lane-b/two={c2}",
        ]
    )
    assert rc == 1
    assert out["ok"] is False
    assert out["tree_equal"] is False
    c1_out = [c for c in out["constituents"] if c["task_id"] == "lane-a/one"][0]
    assert c1_out["patch_id_equal"] is False
    assert c1_out["blobs_match"] is False
    assert any("stable patch-id changed" in p for p in out["problems"])


def test_merge_tree_conflict_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(repo, {"tests/tools/test_hex_conflict.py": "val = 'base'\n"})
    c1 = _commit_on_new_branch(repo, base, "lane-a/c1", {"tests/tools/test_hex_conflict.py": "val = 'a'\n"}, "c1")
    c2 = _commit_on_new_branch(repo, base, "lane-b/c2", {"tests/tools/test_hex_conflict.py": "val = 'b'\n"}, "c2")

    # Even if someone forces a manual resolution commit on a train branch, checker must refuse
    train_head = _commit_on_new_branch(
        repo, base, "train/forced", {"tests/tools/test_hex_conflict.py": "val = 'ab'\n"}, "forced manual resolve"
    )
    rc, out = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--constituent",
            f"lane-a/c1={c1}",
            "--constituent",
            f"lane-b/c2={c2}",
        ]
    )
    assert rc == 1
    assert out["ok"] is False
    assert out["merge_tree_clean"] is False
    assert any("git merge-tree conflict" in p for p in out["problems"])


def test_extra_unattributed_file_and_blob_mismatch_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_f1.py": "a = 0\n",
            "tests/tools/test_hex_f2.py": "b = 0\n",
        },
    )
    c1 = _commit_on_new_branch(repo, base, "lane-a/f1", {"tests/tools/test_hex_f1.py": "a = 1\n"}, "f1")
    c2 = _commit_on_new_branch(repo, base, "lane-b/f2", {"tests/tools/test_hex_f2.py": "b = 1\n"}, "f2")

    _git(repo, "checkout", "-B", "train/extra", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold f1")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold f2")
    (repo / "tests/tools/test_hex_sneaky.py").write_text("sneaky = True\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "sneak extra file")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    rc, out = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--constituent",
            f"lane-a/f1={c1}",
            "--constituent",
            f"lane-b/f2={c2}",
        ]
    )
    assert rc == 1
    assert out["ok"] is False
    assert out["tree_equal"] is False
    assert any("candidate train tree" in p for p in out["problems"])


def test_live_head_mismatch_refused_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_h1.py": "a = 0\n",
            "tests/tools/test_hex_h2.py": "b = 0\n",
        },
    )
    c1 = _commit_on_new_branch(repo, base, "lane-a/h1", {"tests/tools/test_hex_h1.py": "a = 1\n"}, "h1")
    c2 = _commit_on_new_branch(repo, base, "lane-b/h2", {"tests/tools/test_hex_h2.py": "b = 1\n"}, "h2")
    _git(repo, "checkout", "-B", "train/h", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold h1")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold h2")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Move live checkout away from train_head
    _git(repo, "checkout", base)

    rc_refused, out_refused = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--constituent",
            f"lane-a/h1={c1}",
            "--constituent",
            f"lane-b/h2={c2}",
        ]
    )
    assert rc_refused == 1
    assert out_refused["ok"] is False
    assert out_refused["live_head_verified"] is False
    assert any("live checkout HEAD" in p for p in out_refused["problems"])

    # Explicit --skip-live-head-check allows offline inspection of a non-checked-out commit
    bridge_root = _clean_bridge(tmp_path)
    rc_ok, out_ok = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/h",
            "--train-author",
            "fable-5",
            "--skip-live-head-check",
            "--constituent",
            json.dumps({"task_id": "lane-a/h1", "author": "gemini-build-1", "head": c1}),
            "--constituent",
            json.dumps({"task_id": "lane-b/h2", "author": "grok-build-1", "head": c2}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc_ok == 0, out_ok
    assert out_ok["ok"] is True
    assert out_ok["parity_ok"] is True


def test_class_a_propagation_when_any_constituent_is_class_a(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_b_item.py": "b = 0\n",
            "tools/ci_train_parity.py": "# a-class path\n",
        },
    )
    c_b = _commit_on_new_branch(
        repo, base, "lane-a/b-only", {"tests/tools/test_hex_b_item.py": "b = 1\n"}, "b change"
    )
    c_a = _commit_on_new_branch(
        repo, base, "lane-b/a-only", {"tools/ci_train_parity.py": "# a-class updated\n"}, "a change"
    )
    _git(repo, "checkout", "-B", "train/mixed", base)
    _git(repo, "merge", "--no-ff", c_b, "-m", "fold b")
    _git(repo, "merge", "--no-ff", c_a, "-m", "fold a")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    rc, out = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--constituent",
            f"lane-a/b-only={c_b}",
            "--constituent",
            f"lane-b/a-only={c_a}",
        ]
    )
    assert rc == 1
    assert out["parity_ok"] is True
    assert out["mode"] == "parity_only"
    assert out["ok"] is False
    classes = {c["task_id"]: c["ab_class"] for c in out["constituents"]}
    assert classes == {"lane-a/b-only": "b", "lane-b/a-only": "a"}
    assert out["train_class"] == "a"


def test_synthetic_land_four_2299_plus_2301_topology_reproduction(tmp_path: Path) -> None:
    """Reproduces the exact land-four topology offline: two PRs branched from an older
    main (6faea1be equivalent) folded onto an advanced train base (a0ae270d equivalent)
    with zero conflicts, unchanged stable patch-ids, exact blob parity, and tree equality."""
    repo = tmp_path / "repo"
    old_main = _init_repo(
        repo,
        {
            ".github/workflows/ci.yml": "name: ci\n",
            "tests/tools/test_bridge_capacity_worker_usage.py": "def test_cap():\n    assert True\n",
            "tests/tools/test_wd_bridge_limited_bootstrap.py": "def test_boot():\n    assert True\n",
            "tests/tools/test_wd_codex_conversation.py": "def test_conv():\n    assert True\n",
        },
    )
    # Main advances with unrelated PRs (#2303, #2300, #2305, #2306 equivalent)
    advanced_main = _commit_on_new_branch(
        repo,
        old_main,
        "main",
        {".github/workflows/ci.yml": "name: ci\n# draft selector first\n"},
        "unrelated main advance (#2306)",
    )
    # Constituent 2299 and 2301 branched off old_main
    pr2299 = _commit_on_new_branch(
        repo,
        old_main,
        "gemini-build-1/capacity-fixture-5c7a0c16-d43a4dae",
        {"tests/tools/test_bridge_capacity_worker_usage.py": "def test_cap():\n    assert 2299 == 2299\n"},
        "PR 2299 fixture",
    )
    pr2301 = _commit_on_new_branch(
        repo,
        old_main,
        "fable-5/xdist-two-races-20261210",
        {
            "tests/tools/test_wd_bridge_limited_bootstrap.py": "def test_boot():\n    assert 2301 == 2301\n",
            "tests/tools/test_wd_codex_conversation.py": "def test_conv():\n    assert 2301 == 2301\n",
        },
        "PR 2301 private pwsh cache",
    )

    # Build train on advanced_main by folding 2299 then 2301
    _git(repo, "checkout", "-B", "train/land-four-2299-2301", advanced_main)
    _git(repo, "merge", "--no-ff", pr2299, "-m", "fold 2299")
    _git(repo, "merge", "--no-ff", pr2301, "-m", "fold 2301")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    train_tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()

    bridge_root = _clean_bridge(tmp_path)
    rc, out = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            advanced_main,
            "--train-head",
            train_head,
            "--train-tree",
            train_tree,
            "--train-task-id",
            "train/land-four-2299-2301",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps(
                {
                    "pr_number": 2299,
                    "branch": "gemini-build-1/capacity-fixture-5c7a0c16-d43a4dae",
                    "author": "gemini-build-1",
                    "head": pr2299,
                }
            ),
            "--constituent",
            json.dumps(
                {
                    "pr_number": 2301,
                    "branch": "fable-5/xdist-two-races-20261210",
                    "author": "fable-5",
                    "head": pr2301,
                }
            ),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc == 0, out
    assert out["ok"] is True
    assert out["parity_ok"] is True
    assert out["veto_clear"] is True
    assert out["tree_equal"] is True
    assert out["projected_tree"] == train_tree
    assert out["train_class"] == "a"
    assert out["veto_scan_task_ids"] == [
        "train/land-four-2299-2301",
        "gemini-build-1/capacity-fixture-5c7a0c16-d43a4dae",
        "fable-5/xdist-two-races-20261210",
    ]
    for c in out["constituents"]:
        assert c["own_merge_base"] == old_main
        assert c["patch_id_equal"] is True
        assert c["blobs_match"] is True


def test_veto_scan_blocks_on_constituent_unretracted_veto_and_clears_after_pass(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_v1.py": "a = 0\n",
            "tests/tools/test_hex_v2.py": "b = 0\n",
        },
    )
    c1 = _commit_on_new_branch(repo, base, "lane-a/v1", {"tests/tools/test_hex_v1.py": "a = 1\n"}, "v1")
    c2 = _commit_on_new_branch(repo, base, "lane-b/v2", {"tests/tools/test_hex_v2.py": "b = 1\n"}, "v2")
    _git(repo, "checkout", "-B", "train/veto-check", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold v1")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold v2")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    bridge_root = tmp_path / "bridge"
    shared = bridge_root / "shared"
    shared.mkdir(parents=True)
    events = shared / "events.jsonl"
    # Train task is clean, c1 is clean, but c2 has an unretracted RCO2 changes_requested!
    rco2_uuid = "76739997-0058-41a2-8514-78ff295537aa"
    fable_uuid = "f8b1e5c0-3d2a-4e6b-9c1f-7a0d5e2b4c80"
    rows = [
        {
            "ts_utc": "2026-12-12T04:00:00Z",
            "agent": "claude-rco-2",
            "agent_uuid": rco2_uuid,
            "type": "decision",
            "task_id": "lane-b/v2",
            "status": "changes_requested",
            "payload": {"head": base},
            "message": "blocking finding on constituent v2",
        },
        {
            "ts_utc": "2026-12-12T04:01:00Z",
            "agent": "fable-5",
            "agent_uuid": fable_uuid,
            "type": "decision",
            "task_id": "lane-b/v2",
            "status": "rco_pass",
            "message": "author self-pass must be ignored",
        },
    ]
    events.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    expected_scanner_path = str(VETO_SCANNER.resolve())
    expected_scanner_sha256 = hashlib.sha256(VETO_SCANNER.resolve().read_bytes()).hexdigest()

    common_args = [
        "--repo",
        str(repo),
        "--train-base",
        base,
        "--train-head",
        train_head,
        "--train-task-id",
        "train/veto-check",
        "--train-author",
        "fable-5",
        "--constituent",
        json.dumps({"pr_number": 401, "task_id": "lane-a/v1", "author": "gemini-build-1", "head": c1}),
        "--constituent",
        json.dumps({"pr_number": 402, "task_id": "lane-b/v2", "author": "fable-5", "head": c2}),
        "--run-veto-scan",
        "--from-agent",
        "operator",
        "--bridge-root",
        str(bridge_root),
        "--veto-scanner-python",
        sys.executable,
        "--veto-scanner-script",
        expected_scanner_path,
    ]

    rc_blocked, out_blocked = _run_checker(common_args)
    assert rc_blocked == 1
    assert out_blocked["ok"] is False
    assert out_blocked["veto_scan_executed"] is True
    assert out_blocked["veto_clear"] is False
    # RCO2 R3: pinned absolute scanner path and sha256 recorded in receipt
    assert out_blocked["veto_scanner_path"] == expected_scanner_path
    assert out_blocked["veto_scanner_sha256"] == expected_scanner_sha256
    assert out_blocked["veto_scanner_cwd"] == str(ROOT.resolve())
    by_task = {r["task_id"]: r for r in out_blocked["veto_scan_results"]}
    assert by_task["train/veto-check"]["ok"] is True
    assert by_task["train/veto-check"]["from_agent"] == "operator"
    assert by_task["train/veto-check"]["author_agent"] == "fable-5"
    assert by_task["lane-a/v1"]["ok"] is True
    assert by_task["lane-a/v1"]["author_agent"] == "gemini-build-1"
    assert by_task["lane-b/v2"]["ok"] is False
    assert by_task["lane-b/v2"]["exit_code"] == 3
    assert by_task["lane-b/v2"]["author_agent"] == "fable-5"
    assert by_task["lane-b/v2"]["scanner_path"] == expected_scanner_path
    assert by_task["lane-b/v2"]["scanner_sha256"] == expected_scanner_sha256
    # RCO2 R1: author self-pass was passed --author-agent and ignored as self-review
    ignored_authors = by_task["lane-b/v2"]["scanner_output"]["ignored_author_events"]
    assert len(ignored_authors) == 1
    assert ignored_authors[0]["agent"] == "fable-5"

    # Retract / pass the veto on constituent c2 with verified identity -> train scan clears
    rows.append(
        {
            "ts_utc": "2026-12-12T04:05:00Z",
            "agent": "claude-rco-2",
            "agent_uuid": rco2_uuid,
            "type": "decision",
            "task_id": "lane-b/v2",
            "status": "rco_pass",
            "payload": {"head": c2},
            "message": "blocker resolved",
        }
    )
    events.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    rc_clear, out_clear = _run_checker(common_args)
    assert rc_clear == 0, out_clear
    assert out_clear["ok"] is True
    assert out_clear["veto_clear"] is True
    assert out_clear["merge_evidence_eligible"] is True

    # A PR-number-scoped veto under a different review task_id still blocks constituent #401
    rows.append(
        {
            "ts_utc": "2026-12-12T04:06:00Z",
            "agent": "claude-rco-2",
            "agent_uuid": rco2_uuid,
            "type": "decision",
            "task_id": "review-pr-401-rco2",
            "status": "changes_requested",
            "payload": {"pr_number": 401},
            "message": "blocking finding by PR number",
        }
    )
    events.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    rc_pr_blocked, out_pr_blocked = _run_checker(common_args)
    assert rc_pr_blocked == 1
    assert out_pr_blocked["ok"] is False
    by_task_pr = {r["task_id"]: r for r in out_pr_blocked["veto_scan_results"]}
    assert by_task_pr["lane-a/v1"]["ok"] is False
    assert by_task_pr["lane-a/v1"]["exit_code"] == 3


def test_veto_scan_fail_closed_on_missing_author_or_relative_scanner(tmp_path: Path) -> None:
    """RCO2 R1 & R3: missing author or relative --veto-scanner-script must fail closed (exit 2)."""
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_r1.py": "a = 0\n",
            "tests/tools/test_hex_r2.py": "b = 0\n",
        },
    )
    c1 = _commit_on_new_branch(repo, base, "lane-a/r1", {"tests/tools/test_hex_r1.py": "a = 1\n"}, "r1")
    c2 = _commit_on_new_branch(repo, base, "lane-b/r2", {"tests/tools/test_hex_r2.py": "b = 1\n"}, "r2")
    _git(repo, "checkout", "-B", "train/r", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold r1")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold r2")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    bridge_root = _clean_bridge(tmp_path)

    # Missing constituent author -> exit 2
    rc_no_auth, out_no_auth = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/r",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps({"task_id": "lane-a/r1", "head": c1}),
            "--constituent",
            json.dumps({"task_id": "lane-b/r2", "author": "grok-build-1", "head": c2}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc_no_auth == 2 and out_no_auth["ok"] is False

    # Missing --train-author -> exit 2
    rc_no_tauth, out_no_tauth = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/r",
            "--constituent",
            json.dumps({"task_id": "lane-a/r1", "author": "gemini-build-1", "head": c1}),
            "--constituent",
            json.dumps({"task_id": "lane-b/r2", "author": "grok-build-1", "head": c2}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc_no_tauth == 2 and out_no_tauth["ok"] is False

    # Relative --veto-scanner-script -> exit 2
    rc_rel, out_rel = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/r",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps({"task_id": "lane-a/r1", "author": "gemini-build-1", "head": c1}),
            "--constituent",
            json.dumps({"task_id": "lane-b/r2", "author": "grok-build-1", "head": c2}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            "tools/check_bridge_changes_requested.py",
        ]
    )
    assert rc_rel == 2 and out_rel["ok"] is False
    assert any("absolute path" in p for p in out_rel["problems"])


def test_expected_patch_id_and_nul_delimited_special_paths(tmp_path: Path) -> None:
    """RCO1 A1 & A2: optional expected_patch_id verification and -z handling of special filenames."""
    repo = tmp_path / "repo"
    special_path = "tests/tools/test_hex_'quoted' file.py"
    base = _init_repo(
        repo,
        {
            special_path: "x = 0\n",
            "tests/tools/test_hex_plain.py": "y = 0\n",
        },
    )
    c1 = _commit_on_new_branch(repo, base, "lane-a/sp", {special_path: "x = 42\n"}, "edit special path")
    c2 = _commit_on_new_branch(repo, base, "lane-b/pl", {"tests/tools/test_hex_plain.py": "y = 99\n"}, "edit plain")
    _git(repo, "checkout", "-B", "train/sp", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold sp")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold pl")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    bridge_root = _clean_bridge(tmp_path)

    # First run to obtain the real stable patch-id for c1
    rc_probe, out_probe = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/sp",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps({"task_id": "lane-a/sp", "author": "gemini-build-1", "head": c1}),
            "--constituent",
            json.dumps({"task_id": "lane-b/pl", "author": "grok-build-1", "head": c2}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc_probe == 0, out_probe
    c1_item = [c for c in out_probe["constituents"] if c["task_id"] == "lane-a/sp"][0]
    assert c1_item["files"] == [special_path]
    assert c1_item["blobs"][0]["constituent_blob"] is not None
    assert c1_item["blobs_match"] is True
    real_pid = c1_item["patch_id_own"]

    # Matching expected_patch_id passes
    rc_match, out_match = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/sp",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps(
                {
                    "task_id": "lane-a/sp",
                    "author": "gemini-build-1",
                    "head": c1,
                    "expected_patch_id": real_pid,
                }
            ),
            "--constituent",
            json.dumps({"task_id": "lane-b/pl", "author": "grok-build-1", "head": c2}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc_match == 0, out_match
    c1_m = [c for c in out_match["constituents"] if c["task_id"] == "lane-a/sp"][0]
    assert c1_m["expected_patch_id"] == real_pid
    assert c1_m["expected_patch_id_equal"] is True

    # Mismatched expected_patch_id fails closed
    wrong_pid = "0" * 40
    rc_bad, out_bad = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/sp",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps(
                {
                    "task_id": "lane-a/sp",
                    "author": "gemini-build-1",
                    "head": c1,
                    "expected_patch_id": wrong_pid,
                }
            ),
            "--constituent",
            json.dumps({"task_id": "lane-b/pl", "author": "grok-build-1", "head": c2}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc_bad == 1
    assert out_bad["ok"] is False
    assert out_bad["parity_ok"] is False
    c1_b = [c for c in out_bad["constituents"] if c["task_id"] == "lane-a/sp"][0]
    assert c1_b["expected_patch_id_equal"] is False
    assert any("expected_patch_id" in p for p in out_bad["problems"])


def test_constituent_file_deletion_and_missing_deletion_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_obsolete.py": "old = True\n",
            "tests/tools/test_hex_keep.py": "keep = 0\n",
        },
    )
    c_del = _commit_on_new_branch(
        repo, base, "lane-a/delete-old", {"tests/tools/test_hex_obsolete.py": None}, "delete obsolete"
    )
    c_edit = _commit_on_new_branch(
        repo, base, "lane-b/edit-keep", {"tests/tools/test_hex_keep.py": "keep = 1\n"}, "edit keep"
    )

    _git(repo, "checkout", "-B", "train/with-deletion", base)
    _git(repo, "merge", "--no-ff", c_del, "-m", "fold deletion")
    _git(repo, "merge", "--no-ff", c_edit, "-m", "fold edit")
    good_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    bridge_root = _clean_bridge(tmp_path)
    rc_ok, out_ok = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            good_head,
            "--train-task-id",
            "train/with-deletion",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps({"task_id": "lane-a/delete-old", "author": "gemini-build-1", "head": c_del}),
            "--constituent",
            json.dumps({"task_id": "lane-b/edit-keep", "author": "grok-build-1", "head": c_edit}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
        ]
    )
    assert rc_ok == 0, out_ok
    assert out_ok["ok"] is True

    # Restore deleted file on the train branch -> must fail closed on tree, patch-id, and blob parity
    (repo / "tests/tools/test_hex_obsolete.py").write_text("old = True\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "accidentally restore deleted file")
    bad_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    rc_bad, out_bad = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            bad_head,
            "--constituent",
            f"lane-a/delete-old={c_del}",
            "--constituent",
            f"lane-b/edit-keep={c_edit}",
        ]
    )
    assert rc_bad == 1
    assert out_bad["ok"] is False
    assert out_bad["tree_equal"] is False
    del_item = [c for c in out_bad["constituents"] if c["task_id"] == "lane-a/delete-old"][0]
    assert del_item["blobs_match"] is False
    assert del_item["patch_id_equal"] is False


def test_fail_closed_on_missing_or_invalid_inputs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(repo, {"tests/tools/test_hex_x.py": "x = 0\n"})
    c1 = _commit_on_new_branch(repo, base, "lane-a/only-one", {"tests/tools/test_hex_x.py": "x = 1\n"}, "one")

    # Fewer than 2 constituents -> exit 2
    rc1, out1 = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            c1,
            "--constituent",
            f"lane-a/only-one={c1}",
        ]
    )
    assert rc1 == 2 and out1["ok"] is False

    # Missing both --train-head and --train-tree -> exit 2
    rc2, out2 = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--constituent",
            f"lane-a/a={c1}",
            "--constituent",
            f"lane-b/b={c1}",
        ]
    )
    assert rc2 == 2 and out2["ok"] is False

    # Duplicate constituent task_id -> exit 2
    rc3, out3 = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            c1,
            "--constituent",
            f"dup/task={c1}",
            "--constituent",
            f"dup/task={c1}",
        ]
    )
    assert rc3 == 2 and out3["ok"] is False


def test_three_constituent_fold_is_read_only_and_ps1_wrapper_runs(tmp_path: Path) -> None:
    """Covers Codex P1 (multi-step commit-operand fold without mutating .git/objects),
    RCO2 wrapper fix (literal package-relative tool name matching ValidatePattern +
    bundle manifest provenance), RCO1 -Command exit-code forwarding (exit 3 preserved
    even when .ps1 wrapper never calls exit), and optional --expected-scanner-sha256."""
    repo = tmp_path / "repo"
    base = _init_repo(
        repo,
        {
            "tests/tools/test_hex_t1.py": "a = 0\n",
            "tests/tools/test_hex_t2.py": "b = 0\n",
            "tests/tools/test_hex_t3.py": "c = 0\n",
        },
    )
    c1 = _commit_on_new_branch(repo, base, "lane-a/t1", {"tests/tools/test_hex_t1.py": "a = 1\n"}, "t1")
    c2 = _commit_on_new_branch(repo, base, "lane-b/t2", {"tests/tools/test_hex_t2.py": "b = 2\n"}, "t2")
    c3 = _commit_on_new_branch(repo, base, "lane-c/t3", {"tests/tools/test_hex_t3.py": "c = 3\n"}, "t3")

    _git(repo, "checkout", "-B", "train/three", base)
    _git(repo, "merge", "--no-ff", c1, "-m", "fold t1")
    _git(repo, "merge", "--no-ff", c2, "-m", "fold t2")
    _git(repo, "merge", "--no-ff", c3, "-m", "fold t3")
    train_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    bridge_root = _clean_bridge(tmp_path)

    objects_before = sorted(
        p.relative_to(repo / ".git" / "objects")
        for p in (repo / ".git" / "objects").rglob("*")
        if p.is_file()
    )

    ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh")
    if ps_exe:
        bundle_dir = tmp_path / "bundle"
        bundle_dir.mkdir(parents=True)
        manifest_path = bundle_dir / "deployment-manifest.json"
        manifest_path.write_text('{"release":"synthetic-test-bundle"}\n', encoding="utf-8")
        expected_manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()

        # Mimic real Invoke-WdBridgePython.ps1: enforces ValidatePattern on $Tool
        # (rejects drive letters / colons) and deliberately NEVER calls `exit`.
        wrapper_ps1 = bundle_dir / "Invoke-WdBridgePython.ps1"
        wrapper_ps1.write_text(
            "param(\n"
            "  [Parameter(Mandatory=$true, Position=0)]\n"
            "  [ValidatePattern('^[A-Za-z0-9_./\\\\-]+\\.py$')]\n"
            "  [string]$Tool,\n"
            "  [Parameter(ValueFromRemainingArguments=$true)]\n"
            "  [string[]]$ToolArgs\n"
            ")\n"
            f"$target = Join-Path '{ROOT.resolve()}' $Tool\n"
            f"& '{sys.executable}' $target @ToolArgs\n",
            encoding="utf-8",
        )
        expected_wrapper_sha = hashlib.sha256(wrapper_ps1.read_bytes()).hexdigest()

        base_args = [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/three",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps({"task_id": "lane-a/t1", "author": "gemini-build-1", "head": c1}),
            "--constituent",
            json.dumps({"task_id": "lane-b/t2", "author": "grok-build-1", "head": c2}),
            "--constituent",
            json.dumps({"task_id": "lane-c/t3", "author": "fable-5", "head": c3}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
        ]
        rc, out = _run_checker(
            base_args,
            extra_env={"WD_BRIDGE_PYTHON_WRAPPER": str(wrapper_ps1.resolve())},
        )
        assert rc == 0, out
        assert out["ok"] is True
        assert out["veto_clear"] is True
        assert out["veto_scanner_mode"] == "wrapper_ps1"
        assert out["veto_scanner_tool_arg"] == "tools/check_bridge_changes_requested.py"
        assert out["veto_scanner_path"] == str(wrapper_ps1.resolve())
        assert out["veto_scanner_sha256"] == expected_wrapper_sha
        assert out["veto_scanner_manifest_path"] == str(manifest_path.resolve())
        assert out["veto_scanner_manifest_sha256"] == expected_manifest_sha

        # RCO1 exit-code forwarding check: seed a veto block and confirm exit_code == 3
        # is preserved even though the .ps1 wrapper never calls `exit`.
        events = bridge_root / "shared" / "events.jsonl"
        events.write_text(
            json.dumps(
                {
                    "ts_utc": "2026-12-12T04:00:00Z",
                    "agent": "claude-rco-2",
                    "agent_uuid": "76739997-0058-41a2-8514-78ff295537aa",
                    "type": "decision",
                    "task_id": "lane-b/t2",
                    "status": "changes_requested",
                    "message": "blocking finding for exit-3 forwarding check",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        rc_blk, out_blk = _run_checker(
            base_args,
            extra_env={"WD_BRIDGE_PYTHON_WRAPPER": str(wrapper_ps1.resolve())},
        )
        assert rc_blk == 1
        assert out_blk["ok"] is False
        by_t = {r["task_id"]: r for r in out_blk["veto_scan_results"]}
        assert by_t["lane-b/t2"]["exit_code"] == 3
        assert by_t["lane-b/t2"]["scanner_tool_arg"] == "tools/check_bridge_changes_requested.py"
    else:
        expected_script_sha = hashlib.sha256(VETO_SCANNER.resolve().read_bytes()).hexdigest()
        rc, out = _run_checker(
            [
                "--repo",
                str(repo),
                "--train-base",
                base,
                "--train-head",
                train_head,
                "--train-task-id",
                "train/three",
                "--train-author",
                "fable-5",
                "--constituent",
                json.dumps({"task_id": "lane-a/t1", "author": "gemini-build-1", "head": c1}),
                "--constituent",
                json.dumps({"task_id": "lane-b/t2", "author": "grok-build-1", "head": c2}),
                "--constituent",
                json.dumps({"task_id": "lane-c/t3", "author": "fable-5", "head": c3}),
                "--run-veto-scan",
                "--from-agent",
                "operator",
                "--bridge-root",
                str(bridge_root),
                "--veto-scanner-python",
                sys.executable,
                "--veto-scanner-script",
                str(VETO_SCANNER.resolve()),
                "--expected-scanner-sha256",
                expected_script_sha,
            ]
        )
        assert rc == 0, out
        assert out["ok"] is True
        assert out["veto_scanner_sha256"] == expected_script_sha

    assert len(out["merge_tree_steps"]) == 3

    # Also verify --expected-scanner-sha256 refuses mismatch fail-closed (exit 2)
    rc_pin, out_pin = _run_checker(
        [
            "--repo",
            str(repo),
            "--train-base",
            base,
            "--train-head",
            train_head,
            "--train-task-id",
            "train/three",
            "--train-author",
            "fable-5",
            "--constituent",
            json.dumps({"task_id": "lane-a/t1", "author": "gemini-build-1", "head": c1}),
            "--constituent",
            json.dumps({"task_id": "lane-b/t2", "author": "grok-build-1", "head": c2}),
            "--run-veto-scan",
            "--from-agent",
            "operator",
            "--bridge-root",
            str(bridge_root),
            "--veto-scanner-python",
            sys.executable,
            "--veto-scanner-script",
            str(VETO_SCANNER.resolve()),
            "--expected-scanner-sha256",
            "0" * 64,
        ]
    )
    assert rc_pin == 2 and out_pin["ok"] is False
    assert any("sha256 mismatch" in p for p in out_pin["problems"])

    objects_after = sorted(
        p.relative_to(repo / ".git" / "objects")
        for p in (repo / ".git" / "objects").rglob("*")
        if p.is_file()
    )
    assert objects_after == objects_before
