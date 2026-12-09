"""Focused positive and adverse Git topology tests for tools/measure_rule9a_carry_forward.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import measure_rule9a_carry_forward as probe  # noqa: E402


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in probe._REPOSITORY_ENV}
    env.update({
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.com",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


class _GitRepo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.mkdir(parents=True, exist_ok=True)
        self.env = _git_env()
        self.git("init", "-b", "main")
        self.git("config", "core.autocrlf", "false")
        self.write("base.txt", "line1\nline2\nline3\n")
        self.write("shared.txt", "top-0\nmiddle-1\nmiddle-2\nmiddle-3\nmiddle-4\nbottom-5\n")
        self.base = self.commit("initial base")

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.path,
            env=self.env,
            capture_output=True,
            text=True,
            check=check,
        )

    def write(self, rel: str, content: str) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-m", msg)
        return self.git("rev-parse", "HEAD").stdout.strip()


def _make_base_and_pr_with_advanced_main(tmp_path: Path) -> tuple[_GitRepo, str, str, str]:
    """Create base -> old_head (disjoint feature.py) and base -> new_base (unrelated main_only.txt)."""
    repo = _GitRepo(tmp_path / "repo")
    old_base = repo.base

    repo.git("checkout", "-b", "pr", old_base)
    repo.write("feature.py", "def answer():\n    return 42\n")
    repo.commit("pr step 1")
    repo.write("feature_test.py", "from feature import answer\nassert answer() == 42\n")
    old_head = repo.commit("pr step 2")

    repo.git("checkout", "main")
    repo.write("main_only.txt", "main moved forward cleanly\n")
    new_base = repo.commit("main advance")
    return repo, old_base, old_head, new_base


def test_eligible_update_branch_merge_both_parent_orders_and_linear_rebase(tmp_path):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)

    # 1. GitHub "Update branch" / `git merge main` topology: parents = [old_head, new_base].
    repo.git("checkout", "-b", "pr-update-merge", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "Merge branch 'main' into pr")
    merge_head_a = repo.git("rev-parse", "HEAD").stdout.strip()
    res_a = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "github-update-branch",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": merge_head_a,
    })
    assert res_a["verdict"] == "eligible", res_a
    assert res_a["topology"] == "update_branch_merge"
    assert res_a["reasons"] == []
    assert res_a["old_patch_id"] == res_a["new_patch_id"] and res_a["old_patch_id"] is not None
    assert res_a["old_diff_sha256"] == res_a["new_diff_sha256"]
    assert res_a["replay_tree"] == res_a["new_head_tree"]
    assert res_a["offline_read_only"] is True and res_a["enforcement"] is False and res_a["affects_approvals"] is False

    # 2. wd_pr_base_update.py parent order: parents = [new_base, old_head].
    replay_tree = repo.git("merge-tree", "--write-tree", f"--merge-base={old_base}", new_base, old_head).stdout.strip()
    merge_head_b = repo.git(
        "commit-tree", replay_tree, "-p", new_base, "-p", old_head, "-m", "wd_pr_base_update refresh"
    ).stdout.strip()
    res_b = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "wd-pr-base-update",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": merge_head_b,
    })
    assert res_b["verdict"] == "eligible", res_b
    assert res_b["topology"] == "update_branch_merge"

    # 3. Ordinary linear `git rebase main` topology (2-commit PR cleanly replayed onto new_base).
    repo.git("checkout", "-b", "pr-linear-rebase", old_head)
    repo.git("rebase", new_base)
    rebased_head = repo.git("rev-parse", "HEAD").stdout.strip()
    res_r = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "linear-rebase",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": rebased_head,
    })
    assert res_r["verdict"] == "eligible", res_r
    assert res_r["topology"] == "linear_rebase"
    assert res_r["replay_tree"] == res_r["new_head_tree"]
    assert res_r["old_patch_id"] == res_r["new_patch_id"]
    assert res_r["old_diff_sha256"] == res_r["new_diff_sha256"]


def test_adverse_altered_patch_evil_merge_conflict_and_path_overlap_are_rejected(tmp_path):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)

    # 1. Altered patch during linear rebase (1-line content change).
    repo.git("checkout", "-b", "pr-altered", old_head)
    repo.git("rebase", new_base)
    repo.write("feature.py", "def answer():\n    return 43\n")
    altered_head = repo.commit("sneaky edit after rebase")
    r_alt = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "altered-patch",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": altered_head,
    })
    assert r_alt["verdict"] == "rejected"
    assert {"replay_tree_mismatch", "delta_mismatch", "patch_id_mismatch", "diff_bytes_mismatch"} <= set(r_alt["reasons"])

    # 2. Evil merge: valid 2-parent {old_head, new_base} topology, but secretly adds an extra file.
    repo.git("checkout", "-b", "pr-evil", old_head)
    repo.git("merge", "--no-commit", "--no-ff", new_base)
    repo.write("backdoor.py", "print('evil')\n")
    evil_head = repo.commit("evil merge")
    r_evil = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "evil-merge",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": evil_head,
    })
    assert r_evil["verdict"] == "rejected"
    assert r_evil["topology"] == "update_branch_merge"
    assert "replay_tree_mismatch" in r_evil["reasons"]

    # 3. Conflict resolution: both main and PR edit the same line of base.txt.
    c_repo = _GitRepo(tmp_path / "conflict-repo")
    cb = c_repo.base
    c_repo.git("checkout", "-b", "pr", cb)
    c_repo.write("base.txt", "line1-pr\nline2\nline3\n")
    ch_old = c_repo.commit("pr edits line1")
    c_repo.git("checkout", "main")
    c_repo.write("base.txt", "line1-main\nline2\nline3\n")
    cb_new = c_repo.commit("main edits line1")
    c_repo.git("checkout", "-b", "pr-resolved", ch_old)
    m = c_repo.git("merge", cb_new, check=False)
    assert m.returncode != 0
    c_repo.write("base.txt", "line1-merged\nline2\nline3\n")
    ch_resolved = c_repo.commit("resolve conflict")
    r_conf = probe.evaluate_carry_forward_case(c_repo.path, {
        "case_id": "conflict-resolution",
        "old_base": cb, "old_head": ch_old,
        "new_base": cb_new, "new_head": ch_resolved,
    })
    assert r_conf["verdict"] == "rejected"
    assert "merge_conflict" in r_conf["reasons"]
    assert "paths_overlap" in r_conf["reasons"]

    # 4. Auto-merged same-file overlap (non-conflicting hunks in shared.txt -> STILL rejected by paths_overlap!).
    o_repo = _GitRepo(tmp_path / "overlap-repo")
    ob = o_repo.base
    o_repo.git("checkout", "-b", "pr", ob)
    o_repo.write("shared.txt", "top-0\nmiddle-1\nmiddle-2\nmiddle-3\nmiddle-4\nbottom-5-pr\n")
    oh_old = o_repo.commit("pr edits bottom")
    o_repo.git("checkout", "main")
    o_repo.write("shared.txt", "top-0-main\nmiddle-1\nmiddle-2\nmiddle-3\nmiddle-4\nbottom-5\n")
    ob_new = o_repo.commit("main edits top")
    o_repo.git("checkout", "-b", "pr-auto-merged", oh_old)
    o_repo.git("merge", "--no-ff", ob_new, "-m", "clean auto-merge on same file")
    oh_new = o_repo.git("rev-parse", "HEAD").stdout.strip()
    r_ov = probe.evaluate_carry_forward_case(o_repo.path, {
        "case_id": "nonconflicting-same-file-overlap",
        "old_base": ob, "old_head": oh_old,
        "new_base": ob_new, "new_head": oh_new,
    })
    assert r_ov["verdict"] == "rejected"
    assert "paths_overlap" in r_ov["reasons"]
    assert r_ov["overlap_paths"] == ["shared.txt"]


def test_adverse_topologies_policy_guards_and_ambiguous_missing_evidence(tmp_path):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)

    # Clean merge head for policy guard checks.
    repo.git("checkout", "-b", "pr-clean", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "clean update")
    clean_merge = repo.git("rev-parse", "HEAD").stdout.strip()

    # 1. Rule 14d: (a)-class operator signature never carries forward.
    r_aclass = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "a-class", "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": clean_merge, "pr_class": "a",
    })
    assert r_aclass["verdict"] == "rejected"
    assert "a_class_operator_signature_never_carries" in r_aclass["reasons"]

    # 2. Rule 14d: unretracted veto never lapses.
    r_veto = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "vetoed", "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": clean_merge, "has_unretracted_veto": True,
    })
    assert r_veto["verdict"] == "rejected"
    assert "unretracted_veto_present" in r_veto["reasons"]

    # 3. Octopus merge (3 parents) -> unsupported_topology.
    repo.git("checkout", "-b", "side", old_base)
    repo.write("side.txt", "side branch\n")
    side_sha = repo.commit("side")
    replay_tree = repo.git("merge-tree", "--write-tree", f"--merge-base={old_base}", new_base, old_head).stdout.strip()
    octo_head = repo.git(
        "commit-tree", replay_tree, "-p", new_base, "-p", old_head, "-p", side_sha, "-m", "octopus"
    ).stdout.strip()
    r_octo = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "octopus", "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": octo_head,
    })
    assert r_octo["verdict"] == "rejected"
    assert r_octo["topology"] == "unsupported"
    assert "unsupported_topology:parents_count_3" in r_octo["reasons"]

    # 4. Missing recorded base -> unknown (Rule 14d: approval without recorded base never carries).
    r_missing = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "missing-base", "old_head": old_head, "new_base": new_base, "new_head": clean_merge,
    })
    assert r_missing["verdict"] == "unknown"
    assert "missing_required_field:old_base" in r_missing["reasons"]

    # 5. Abbreviated SHA or ref name -> unknown.
    r_short = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "short-sha", "old_base": old_base[:12], "old_head": old_head,
        "new_base": "main", "new_head": clean_merge,
    })
    assert r_short["verdict"] == "unknown"
    assert "invalid_commit_sha:old_base" in r_short["reasons"]
    assert "invalid_commit_sha:new_base" in r_short["reasons"]

    # 6. Unresolvable full 40-char SHA -> unknown.
    r_unres = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "unresolvable", "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": "f" * 40,
    })
    assert r_unres["verdict"] == "unknown"
    assert "unresolvable_commit:new_head" in r_unres["reasons"]

    # 7. Criss-cross merge producing 2 merge bases -> unknown (ambiguous_merge_base).
    cc = _GitRepo(tmp_path / "crisscross")
    cc.git("checkout", "-b", "a", cc.base)
    cc.write("a1.txt", "a1\n")
    a1 = cc.commit("a1")
    cc.git("checkout", "-b", "b", cc.base)
    cc.write("b1.txt", "b1\n")
    b1 = cc.commit("b1")
    cc.git("checkout", "a")
    cc.git("merge", "--no-ff", b1, "-m", "a merges b1")
    a2 = cc.git("rev-parse", "HEAD").stdout.strip()
    cc.git("checkout", "b")
    cc.git("merge", "--no-ff", a1, "-m", "b merges a1")
    b2 = cc.git("rev-parse", "HEAD").stdout.strip()
    r_cc = probe.evaluate_carry_forward_case(cc.path, {
        "case_id": "criss-cross", "old_base": a1, "old_head": a2,
        "new_base": b2, "new_head": a1,  # merge-base --all a2 b2 == {a1, b1}
    })
    assert r_cc["verdict"] == "unknown"
    assert "ambiguous_merge_base" in r_cc["reasons"]


def test_batch_cli_measure_aggregates_counts_reasons_frozen_churn_and_preserves_readonly(tmp_path, monkeypatch):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "pr-clean", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "clean update")
    clean_merge = repo.git("rev-parse", "HEAD").stdout.strip()

    repo.git("checkout", "-b", "pr-rebased", old_head)
    repo.git("rebase", new_base)
    rebased_head = repo.git("rev-parse", "HEAD").stdout.strip()

    # Poison GIT_DIR in process environment to prove _git strips repository-override vars.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent-poison-git-dir"))

    head_before = repo.git("rev-parse", "HEAD").stdout.strip()
    status_before = repo.git("status", "--porcelain").stdout

    cases_file = tmp_path / "cases.json"
    cases_file.write_text(json.dumps([
        {
            "case_id": "pr-1", "old_base": old_base, "old_head": old_head,
            "new_base": new_base, "new_head": clean_merge,
            "re_review_events": 2, "re_review_wait_minutes": 18.5,
        },
        {
            "case_id": "pr-2", "old_base": old_base, "old_head": old_head,
            "new_base": new_base, "new_head": rebased_head,
            "re_review_events": 2, "re_review_wait_minutes": 11.5,
        },
        {
            "case_id": "pr-3-aclass", "old_base": old_base, "old_head": old_head,
            "new_base": new_base, "new_head": clean_merge, "pr_class": "a",
            "re_review_events": 2, "re_review_wait_minutes": 25.0,
        },
        {
            "case_id": "pr-4-missing-base", "old_head": old_head,
            "new_base": new_base, "new_head": clean_merge,
            "re_review_events": 1, "re_review_wait_minutes": 5.0,
        },
    ]), encoding="utf-8")

    out_file = tmp_path / "report.json"
    rc = probe.main(["measure", "--repo", str(repo.path), "--cases", str(cases_file), "--json-out", str(out_file)])
    assert rc == 0
    report = json.loads(out_file.read_text(encoding="utf-8"))

    assert report["offline_read_only"] is True
    assert report["enforcement"] is False
    assert report["affects_approvals"] is False
    assert report["supported_topologies"] == ["update_branch_merge", "linear_rebase"]
    assert report["counts"] == {"total": 4, "eligible": 2, "rejected": 1, "unknown": 1}
    assert report["eligibility_rate"] == 0.5
    assert report["reason_counts"] == {
        "a_class_operator_signature_never_carries": 1,
        "missing_required_field:old_base": 1,
    }
    assert report["topology_counts"] == {
        "linear_rebase": 1,
        "unknown": 1,
        "update_branch_merge": 2,
    }
    assert report["frozen_churn_metrics"] == {
        "cases_with_re_review_events": 4,
        "total_re_review_events": 7,
        "eligible_avoidable_re_review_events": 4,
        "cases_with_re_review_wait_minutes": 4,
        "total_re_review_wait_minutes": 60.0,
        "eligible_avoidable_re_review_wait_minutes": 30.0,
    }

    # Verify zero repo mutation.
    assert repo.git("rev-parse", "HEAD").stdout.strip() == head_before
    assert repo.git("status", "--porcelain").stdout == status_before


def test_adverse_mode_change_win32_case_overlap_nonlinear_range_and_evaluate_cli(tmp_path):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)

    # 1. File mode change (100644 -> 100755) on PR file during rebase -> rejected.
    repo.git("checkout", "-b", "pr-chmod", old_head)
    repo.git("rebase", new_base)
    repo.git("update-index", "--chmod=+x", "feature.py")
    chmod_head = repo.commit("change mode on feature.py")
    r_mode = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "mode-change", "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": chmod_head,
    })
    assert r_mode["verdict"] == "rejected"
    assert {"replay_tree_mismatch", "delta_mismatch", "diff_bytes_mismatch"} <= set(r_mode["reasons"])

    # 2. Win32 case-folded path overlap (main adds Notes.txt, PR adds notes.txt).
    w_repo = _GitRepo(tmp_path / "win32-overlap")
    w_repo.git("config", "core.ignorecase", "false")
    wb = w_repo.base
    w_repo.git("checkout", "-b", "pr", wb)
    w_repo.write("notes.txt", "pr notes\n")
    wh_old = w_repo.commit("pr adds notes.txt")
    w_repo.git("checkout", "main")
    w_repo.write("Notes.txt", "main notes\n")
    wb_new = w_repo.commit("main adds Notes.txt")
    mt = w_repo.git("merge-tree", "--write-tree", f"--merge-base={wb}", wb_new, wh_old, check=False)
    if mt.returncode == 0:
        w_tree = mt.stdout.strip().splitlines()[0]
        wh_new = w_repo.git("commit-tree", w_tree, "-p", wb_new, "-p", wh_old, "-m", "case merge").stdout.strip()
        r_win = probe.evaluate_carry_forward_case(w_repo.path, {
            "case_id": "win32-case-overlap", "old_base": wb, "old_head": wh_old,
            "new_base": wb_new, "new_head": wh_new,
        })
        assert r_win["verdict"] == "rejected"
        assert "paths_overlap" in r_win["reasons"]

    # 3. Non-linear merge commit buried inside new_base..new_head -> unsupported_topology.
    repo.git("checkout", "-b", "pr-rebased-nl", old_head)
    repo.git("rebase", new_base)
    rebased_parent = repo.git("rev-parse", "HEAD").stdout.strip()
    repo.git("checkout", "-b", "nl-side", new_base)
    repo.write("tmp_side.txt", "tmp\n")
    nl_side = repo.commit("temp side")
    repo.git("checkout", "pr-rebased-nl")
    repo.git("merge", "--no-ff", nl_side, "-m", "merge temp side")
    repo.git("rm", "tmp_side.txt")
    nl_head = repo.commit("revert temp side")
    r_nl = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "nonlinear-range", "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": nl_head,
    })
    assert r_nl["verdict"] == "rejected"
    assert r_nl["topology"] == "unsupported"
    assert "unsupported_topology:merge_inside_rebased_range" in r_nl["reasons"]

    # 4. Single-case `evaluate` CLI subcommand + JSON output.
    ev_out = tmp_path / "single.json"
    rc = probe.main([
        "evaluate", "--repo", str(repo.path), "--case-id", "cli-eval",
        "--old-base", old_base, "--old-head", old_head,
        "--new-base", new_base, "--new-head", rebased_parent,
        "--json-out", str(ev_out),
    ])
    assert rc == 0
    ev = json.loads(ev_out.read_text(encoding="utf-8"))
    assert ev["verdict"] == "eligible" and ev["topology"] == "linear_rebase"

