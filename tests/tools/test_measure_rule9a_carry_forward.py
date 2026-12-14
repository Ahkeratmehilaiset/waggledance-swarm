"""Focused positive, policy, read-only ODB, and adverse Git topology tests for tools/measure_rule9a_carry_forward.py."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import measure_rule9a_carry_forward as probe  # noqa: E402

_ELIGIBLE_POLICY = {"pr_class": "b", "has_unretracted_veto": False}


def _approvals(old_base: str, old_head: str, kind: str = "rco") -> list[dict[str, str]]:
    return [{
        "approval_id": f"{kind}-pass-1",
        "agent": "claude-rco-2" if kind == "rco" else "codex-lead-1",
        "kind": kind,
        "head": old_head,
        "recorded_base": old_base,
    }]


def _anchored(old_base: str, old_head: str, **extra: object) -> dict[str, object]:
    """Record one approval at old_head with its reviewed base; the fixture supplies origin/main itself."""
    return {"approvals": _approvals(old_base, old_head), **extra}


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

    def write_bytes(self, rel: str, content: bytes) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def commit(self, msg: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-m", msg)
        if self.git("symbolic-ref", "--short", "HEAD", check=False).stdout.strip() == "main":
            self.sync_origin_main()
        return self.git("rev-parse", "HEAD").stdout.strip()

    def sync_origin_main(self) -> None:
        """Supply the canonical anchor the probe reads: refs/remotes/origin/main mirrors local main."""
        self.git("update-ref", "refs/remotes/origin/main", "refs/heads/main")


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            snap[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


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
        "pr_class": "b", "has_unretracted_veto": False,
        **_anchored(old_base, old_head),
    })
    assert res_a["verdict"] == "eligible", res_a
    assert res_a["main_anchor_verdict"] == "eligible"
    assert res_a["main_tip"] == new_base
    assert res_a["approval_verdict"] == "eligible"
    assert [a["verdict"] for a in res_a["approvals"]] == ["eligible"]
    assert res_a["fresh_operator_signature_required"] is False
    assert res_a["object_store_effect"] == probe.OBJECT_STORE_EFFECT
    assert res_a["git_mechanical_verdict"] == "eligible"
    assert res_a["policy_verdict"] == "eligible"
    assert res_a["topology"] == "update_branch_merge"
    assert res_a["reasons"] == []
    assert res_a["git_mechanical_reasons"] == []
    assert res_a["policy_reasons"] == []
    assert res_a["old_patch_id"] == res_a["new_patch_id"] and res_a["old_patch_id"] is not None
    assert res_a["old_diff_sha256"] == res_a["new_diff_sha256"]
    assert res_a["replay_tree"] == res_a["new_head_tree"]
    assert res_a["diff_options"] == list(probe._PATCH_DIFF)
    assert res_a["offline_read_only"] is True
    assert res_a["merge_tree_odb_isolated"] is True
    assert res_a["enforcement"] is False and res_a["affects_approvals"] is False
    assert res_a["ci_carries"] is False
    assert res_a["operator_signature_carries"] is False
    assert res_a["veto_lapses"] is False

    # 2. The wd-pr-base-update tool's parent order: parents = [new_base, old_head], Mind-class PR.
    replay_tree = repo.git("merge-tree", "--write-tree", f"--merge-base={old_base}", new_base, old_head).stdout.strip()
    merge_head_b = repo.git(
        "commit-tree", replay_tree, "-p", new_base, "-p", old_head, "-m", "pr base update refresh"
    ).stdout.strip()
    res_b = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "wd-pr-base-update",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": merge_head_b,
        "pr_class": "mind", "has_unretracted_veto": False,
        **_anchored(old_base, old_head),
    })
    assert res_b["verdict"] == "eligible", res_b
    assert res_b["topology"] == "update_branch_merge"
    assert res_b["pr_class"] == "mind"

    # 3. Ordinary linear `git rebase main` topology, allowlist PR.
    repo.git("checkout", "-b", "pr-linear-rebase", old_head)
    repo.git("rebase", new_base)
    rebased_head = repo.git("rev-parse", "HEAD").stdout.strip()
    res_r = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "linear-rebase",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": rebased_head,
        "pr_class": "allowlist", "has_unretracted_veto": False,
        **_anchored(old_base, old_head),
    })
    assert res_r["verdict"] == "eligible", res_r
    assert res_r["topology"] == "linear_rebase"
    assert res_r["replay_tree"] == res_r["new_head_tree"]
    assert res_r["old_patch_id"] == res_r["new_patch_id"]
    assert res_r["old_diff_sha256"] == res_r["new_diff_sha256"]


def test_policy_evidence_missing_invalid_reject_and_cli_defaults(tmp_path):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "pr-clean", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "clean update")
    clean_merge = repo.git("rev-parse", "HEAD").stdout.strip()

    base_case = {
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": clean_merge,
        **_anchored(old_base, old_head),
    }

    # 1. Missing BOTH class and veto -> Git mechanically eligible, policy unknown, overall unknown.
    r_both_missing = probe.evaluate_carry_forward_case(repo.path, {**base_case, "case_id": "both-missing"})
    assert r_both_missing["git_mechanical_verdict"] == "eligible"
    assert r_both_missing["git_mechanical_reasons"] == []
    assert r_both_missing["policy_verdict"] == "unknown"
    assert set(r_both_missing["policy_reasons"]) == {
        "missing_policy_evidence:pr_class",
        "missing_policy_evidence:has_unretracted_veto",
    }
    assert r_both_missing["verdict"] == "unknown"

    # 2. Missing ONLY pr_class (including empty/whitespace) -> unknown.
    for bad_cls in (None, "", "   "):
        r_no_cls = probe.evaluate_carry_forward_case(repo.path, {
            **base_case, "pr_class": bad_cls, "has_unretracted_veto": False,
        })
        assert r_no_cls["git_mechanical_verdict"] == "eligible"
        assert r_no_cls["policy_verdict"] == "unknown"
        assert r_no_cls["policy_reasons"] == ["missing_policy_evidence:pr_class"]
        assert r_no_cls["verdict"] == "unknown"

    # 3. Missing ONLY has_unretracted_veto -> unknown.
    r_no_veto = probe.evaluate_carry_forward_case(repo.path, {**base_case, "pr_class": "b"})
    assert r_no_veto["git_mechanical_verdict"] == "eligible"
    assert r_no_veto["policy_verdict"] == "unknown"
    assert r_no_veto["policy_reasons"] == ["missing_policy_evidence:has_unretracted_veto"]
    assert r_no_veto["verdict"] == "unknown"

    # 4. Invalid pr_class (unrecognized string or non-string) -> unknown, never eligible.
    for invalid_cls in ("bogus", "c", "(a)", 123, True):
        r_inv_cls = probe.evaluate_carry_forward_case(repo.path, {
            **base_case, "pr_class": invalid_cls, "has_unretracted_veto": False,
        })
        assert r_inv_cls["git_mechanical_verdict"] == "eligible"
        assert r_inv_cls["policy_verdict"] == "unknown"
        assert r_inv_cls["policy_reasons"] == ["invalid_policy_evidence:pr_class"]
        assert r_inv_cls["verdict"] == "unknown"

    # 5. Invalid has_unretracted_veto (non-bool strings/ints must NOT silently coerce!) -> unknown.
    for invalid_veto in ("false", "true", "no", 0, 1):
        r_inv_veto = probe.evaluate_carry_forward_case(repo.path, {
            **base_case, "pr_class": "b", "has_unretracted_veto": invalid_veto,
        })
        assert r_inv_veto["git_mechanical_verdict"] == "eligible"
        assert r_inv_veto["policy_verdict"] == "unknown"
        assert r_inv_veto["policy_reasons"] == ["invalid_policy_evidence:has_unretracted_veto"]
        assert r_inv_veto["verdict"] == "unknown"

    # 6. Rule 14d: (a)-class does not refuse content approvals, it requires a fresh operator signature;
    #    missing veto evidence still fails closed; explicit veto rejects even if class is missing.
    r_a_only = probe.evaluate_carry_forward_case(repo.path, {**base_case, "pr_class": "A"})
    assert r_a_only["git_mechanical_verdict"] == "eligible"
    assert r_a_only["policy_verdict"] == "unknown"
    assert r_a_only["verdict"] == "unknown"
    assert r_a_only["policy_reasons"] == ["missing_policy_evidence:has_unretracted_veto"]
    assert r_a_only["pr_class"] == "a"
    assert r_a_only["fresh_operator_signature_required"] is True

    r_a_clear = probe.evaluate_carry_forward_case(repo.path, {**base_case, "pr_class": "a", "has_unretracted_veto": False})
    assert r_a_clear["verdict"] == "eligible", r_a_clear
    assert r_a_clear["fresh_operator_signature_required"] is True
    assert r_a_clear["operator_signature_carries"] is False

    r_veto_only = probe.evaluate_carry_forward_case(repo.path, {**base_case, "has_unretracted_veto": True})
    assert r_veto_only["git_mechanical_verdict"] == "eligible"
    assert r_veto_only["policy_verdict"] == "rejected"
    assert r_veto_only["verdict"] == "rejected"
    assert "unretracted_veto_present" in r_veto_only["policy_reasons"]
    assert "missing_policy_evidence:pr_class" in r_veto_only["policy_reasons"]

    # 7. CLI `evaluate` defaults MUST fail closed to unknown (never default veto=False / eligible!).
    base_cli = [
        "evaluate", "--repo", str(repo.path),
        "--old-base", old_base, "--old-head", old_head,
        "--new-base", new_base, "--new-head", clean_merge,
    ]
    out_default = tmp_path / "cli_default.json"
    assert probe.main([*base_cli, "--json-out", str(out_default)]) == 0
    ev_default = json.loads(out_default.read_text(encoding="utf-8"))
    assert ev_default["git_mechanical_verdict"] == "eligible"
    assert ev_default["policy_verdict"] == "unknown"
    assert ev_default["verdict"] == "unknown"
    assert ev_default["has_unretracted_veto"] is None
    assert ev_default["pr_class"] is None

    # 8. CLI explicit eligible forms (`--no-unretracted-veto` and `--has-unretracted-veto false`).
    approvals_file = tmp_path / "approvals.json"
    approvals_file.write_text(json.dumps(_approvals(old_base, old_head)), encoding="utf-8")
    anchored_cli = [*base_cli, "--approvals-file", str(approvals_file)]
    out_elig_1 = tmp_path / "cli_elig_1.json"
    assert probe.main([*anchored_cli, "--pr-class", "b", "--no-unretracted-veto", "--json-out", str(out_elig_1)]) == 0
    assert json.loads(out_elig_1.read_text(encoding="utf-8"))["verdict"] == "eligible"

    out_elig_2 = tmp_path / "cli_elig_2.json"
    assert probe.main([*anchored_cli, "--pr-class", "mind", "--has-unretracted-veto", "false", "--json-out", str(out_elig_2)]) == 0
    assert json.loads(out_elig_2.read_text(encoding="utf-8"))["verdict"] == "eligible"

    # Without approval evidence or a resolvable main ref the CLI stays unknown even with full policy evidence.
    out_no_appr = tmp_path / "cli_no_approvals.json"
    assert probe.main([*base_cli, "--pr-class", "b", "--no-unretracted-veto", "--json-out", str(out_no_appr)]) == 0
    ev_no_appr = json.loads(out_no_appr.read_text(encoding="utf-8"))
    assert ev_no_appr["verdict"] == "unknown"
    assert ev_no_appr["approval_reasons"] == ["missing_approval_evidence"]
    out_no_main = tmp_path / "cli_no_main.json"
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    try:
        assert probe.main([*anchored_cli, "--pr-class", "b", "--no-unretracted-veto", "--json-out", str(out_no_main)]) == 0
    finally:
        repo.sync_origin_main()
    ev_no_main = json.loads(out_no_main.read_text(encoding="utf-8"))
    assert ev_no_main["verdict"] == "unknown"
    assert ev_no_main["main_anchor_reasons"] == ["main_ref_unresolvable"]

    # --main-ref may only restate the canonical anchor; any other ref is refused.
    out_canon = tmp_path / "cli_canonical_main.json"
    assert probe.main([*anchored_cli, "--main-ref", "refs/remotes/origin/main", "--pr-class", "b",
                       "--no-unretracted-veto", "--json-out", str(out_canon)]) == 0
    assert json.loads(out_canon.read_text(encoding="utf-8"))["verdict"] == "eligible"
    out_local = tmp_path / "cli_local_main.json"
    assert probe.main([*anchored_cli, "--main-ref", "refs/heads/main", "--pr-class", "b",
                       "--no-unretracted-veto", "--json-out", str(out_local)]) == 0
    ev_local = json.loads(out_local.read_text(encoding="utf-8"))
    assert ev_local["verdict"] == "rejected"
    assert ev_local["main_anchor_reasons"] == ["main_ref_not_canonical"]

    # 9. CLI explicit rejection (bare `--has-unretracted-veto` before another flag, and `--pr-class a`).
    out_veto_cli = tmp_path / "cli_veto.json"
    assert probe.main([*base_cli, "--has-unretracted-veto", "--json-out", str(out_veto_cli)]) == 0
    ev_veto_cli = json.loads(out_veto_cli.read_text(encoding="utf-8"))
    assert ev_veto_cli["verdict"] == "rejected"
    assert ev_veto_cli["has_unretracted_veto"] is True
    assert "unretracted_veto_present" in ev_veto_cli["policy_reasons"]

    out_a_cli = tmp_path / "cli_a.json"
    assert probe.main([*anchored_cli, "--pr-class", "a", "--no-unretracted-veto", "--json-out", str(out_a_cli)]) == 0
    ev_a_cli = json.loads(out_a_cli.read_text(encoding="utf-8"))
    assert ev_a_cli["verdict"] == "eligible"
    assert ev_a_cli["fresh_operator_signature_required"] is True
    assert ev_a_cli["operator_signature_carries"] is False

    # 10. CLI invalid policy inputs -> unknown with invalid_policy_evidence reasons.
    out_inv_cli = tmp_path / "cli_inv.json"
    assert probe.main([*base_cli, "--pr-class", "bogus", "--has-unretracted-veto", "maybe", "--json-out", str(out_inv_cli)]) == 0
    ev_inv_cli = json.loads(out_inv_cli.read_text(encoding="utf-8"))
    assert ev_inv_cli["verdict"] == "unknown"
    assert set(ev_inv_cli["policy_reasons"]) == {
        "invalid_policy_evidence:pr_class",
        "invalid_policy_evidence:has_unretracted_veto",
    }


def test_readonly_preserves_entire_git_dir_and_object_store_on_conflict_and_novel_replay(tmp_path):
    # 1. Conflict case: unisolated `git merge-tree --write-tree` writes conflict blobs/trees into .git/objects.
    c_repo = _GitRepo(tmp_path / "conflict odb repo")
    cb = c_repo.base
    c_repo.git("checkout", "-b", "pr", cb)
    c_repo.write("base.txt", "line1-pr\nline2\nline3\n")
    ch_old = c_repo.commit("pr edits line1")
    c_repo.git("checkout", "main")
    c_repo.write("base.txt", "line1-main\nline2\nline3\n")
    cb_new = c_repo.commit("main edits line1")
    c_repo.git("checkout", "-b", "pr-resolved", ch_old)
    assert c_repo.git("merge", cb_new, check=False).returncode != 0
    c_repo.write("base.txt", "line1-merged\nline2\nline3\n")
    ch_resolved = c_repo.commit("resolve conflict")

    snap_conflict_before = _snapshot_tree_hashes(c_repo.path / ".git")
    res_conf = probe.evaluate_carry_forward_case(c_repo.path, {
        "case_id": "conflict-odb-readonly",
        "old_base": cb, "old_head": ch_old,
        "new_base": cb_new, "new_head": ch_resolved,
        **_ELIGIBLE_POLICY,
    })
    snap_conflict_after = _snapshot_tree_hashes(c_repo.path / ".git")
    assert res_conf["verdict"] == "rejected"
    assert "merge_conflict" in res_conf["git_mechanical_reasons"]
    assert snap_conflict_after == snap_conflict_before

    # 2. Novel clean replay tree (fresh branch from new_base without ever merging/rebasing old_head,
    #    so the clean merge-tree replay OID does NOT exist in .git/objects beforehand).
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "pr-fresh-branch", new_base)
    repo.write("feature.py", "def answer():\n    return 999\n")
    repo.write("feature_test.py", "from feature import answer\nassert answer() == 42\n")
    fresh_altered = repo.commit("fresh altered without ever creating clean replay tree")

    snap_novel_before = _snapshot_tree_hashes(repo.path / ".git")
    res_novel = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "novel-replay-odb-readonly",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": fresh_altered,
        **_ELIGIBLE_POLICY,
    })
    snap_novel_after = _snapshot_tree_hashes(repo.path / ".git")
    assert res_novel["verdict"] == "rejected"
    assert res_novel["replay_tree"] is not None
    assert "replay_tree_mismatch" in res_novel["git_mechanical_reasons"]
    # Confirm replay_tree really was novel (NOT present in target repo's ODB after the call either!).
    assert repo.git("cat-file", "-e", res_novel["replay_tree"], check=False).returncode != 0
    assert snap_novel_after == snap_novel_before

    # 3. Linked worktree: target shared common .git/objects stays untouched on conflict too.
    wt_path = tmp_path / "linked-wt"
    c_repo.git("worktree", "add", "-b", "wt-check", str(wt_path), cb_new)
    snap_wt_before = _snapshot_tree_hashes(c_repo.path / ".git")
    res_wt = probe.evaluate_carry_forward_case(wt_path, {
        "case_id": "linked-worktree-conflict-odb",
        "old_base": cb, "old_head": ch_old,
        "new_base": cb_new, "new_head": ch_resolved,
        **_ELIGIBLE_POLICY,
    })
    snap_wt_after = _snapshot_tree_hashes(c_repo.path / ".git")
    assert res_wt["verdict"] == "rejected"
    assert "merge_conflict" in res_wt["git_mechanical_reasons"]
    assert snap_wt_after == snap_wt_before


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
        **_ELIGIBLE_POLICY,
    })
    assert r_alt["verdict"] == "rejected"
    assert r_alt["git_mechanical_verdict"] == "rejected"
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
        **_ELIGIBLE_POLICY,
    })
    assert r_evil["verdict"] == "rejected"
    assert r_evil["topology"] == "update_branch_merge"
    assert "replay_tree_mismatch" in r_evil["reasons"]

    # 3. Auto-merged same-file overlap (non-conflicting hunks in shared.txt -> STILL rejected by paths_overlap!).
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
        **_ELIGIBLE_POLICY,
    })
    assert r_ov["verdict"] == "rejected"
    assert "paths_overlap" in r_ov["reasons"]
    assert r_ov["overlap_paths"] == ["shared.txt"]


def test_fable_adversarial_cases_same_patch_id_whitespace_hunk_shift_binary_evil_revert_non_main(tmp_path):
    # 1. Python dedent on disjoint PR file: stable patch-id stays IDENTICAL (whitespace ignored!),
    #    but canonical diff bytes, delta, and replay_tree reject it!
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "pr-dedent", old_head)
    repo.git("rebase", new_base)
    repo.write("feature.py", "def answer():\nreturn 42\n")  # dedented line -> same stable patch-id!
    dedent_head = repo.commit("dedent python line")
    r_dedent = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "fable-dedent-same-patch-id",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": dedent_head,
        **_ELIGIBLE_POLICY,
    })
    assert r_dedent["old_patch_id"] == r_dedent["new_patch_id"]
    assert r_dedent["old_diff_sha256"] != r_dedent["new_diff_sha256"]
    assert r_dedent["overlap_paths"] == []
    assert r_dedent["verdict"] == "rejected"
    assert {"diff_bytes_mismatch", "delta_mismatch", "replay_tree_mismatch"} <= set(r_dedent["git_mechanical_reasons"])

    # 2. Main inserts a line above PR hunk in the same file: stable patch-id matches, hunk header shifts -> rejected!
    h_repo = _GitRepo(tmp_path / "hunk-shift")
    hb = h_repo.base
    h_repo.git("checkout", "-b", "pr", hb)
    h_repo.write("shared.txt", "top-0\nmiddle-1\nmiddle-2\nmiddle-3\nmiddle-4\nbottom-5-pr\n")
    hh_old = h_repo.commit("pr edits bottom")
    h_repo.git("checkout", "main")
    h_repo.write("shared.txt", "inserted-above\ntop-0\nmiddle-1\nmiddle-2\nmiddle-3\nmiddle-4\nbottom-5\n")
    hb_new = h_repo.commit("main inserts above hunk")
    h_repo.git("checkout", "-b", "pr-hunk-merged", hh_old)
    h_repo.git("merge", "--no-ff", hb_new, "-m", "merge shifted hunk")
    hh_new = h_repo.git("rev-parse", "HEAD").stdout.strip()
    r_shift = probe.evaluate_carry_forward_case(h_repo.path, {
        "case_id": "fable-hunk-shift",
        "old_base": hb, "old_head": hh_old,
        "new_base": hb_new, "new_head": hh_new,
        **_ELIGIBLE_POLICY,
    })
    assert r_shift["old_patch_id"] == r_shift["new_patch_id"]
    assert r_shift["old_diff_sha256"] != r_shift["new_diff_sha256"]
    assert r_shift["verdict"] == "rejected"
    assert {"paths_overlap", "diff_bytes_mismatch"} <= set(r_shift["git_mechanical_reasons"])

    # 3. Binary content change during rebase -> rejected.
    b_repo = _GitRepo(tmp_path / "binary-repo")
    bb = b_repo.base
    b_repo.git("checkout", "-b", "pr", bb)
    b_repo.write_bytes("blob.bin", b"\x00\x01\x02\x03\xff")
    bh_old = b_repo.commit("add binary")
    b_repo.git("checkout", "main")
    b_repo.write("main.txt", "advance\n")
    bb_new = b_repo.commit("main advance")
    b_repo.git("checkout", "-b", "pr-bin-altered", bh_old)
    b_repo.git("rebase", bb_new)
    b_repo.write_bytes("blob.bin", b"\x00\x01\x02\x04\xff")
    bh_new = b_repo.commit("alter binary byte")
    r_bin = probe.evaluate_carry_forward_case(b_repo.path, {
        "case_id": "fable-binary-change",
        "old_base": bb, "old_head": bh_old,
        "new_base": bb_new, "new_head": bh_new,
        **_ELIGIBLE_POLICY,
    })
    assert r_bin["verdict"] == "rejected"
    assert {"replay_tree_mismatch", "delta_mismatch", "diff_bytes_mismatch"} <= set(r_bin["git_mechanical_reasons"])

    # 4. Conflict resolved to PR side (-X ours) -> still rejected!
    x_repo = _GitRepo(tmp_path / "conflict-ours")
    xb = x_repo.base
    x_repo.git("checkout", "-b", "pr", xb)
    x_repo.write("base.txt", "line1-pr\nline2\nline3\n")
    xh_old = x_repo.commit("pr edit")
    x_repo.git("checkout", "main")
    x_repo.write("base.txt", "line1-main\nline2\nline3\n")
    xb_new = x_repo.commit("main edit")
    x_repo.git("checkout", "-b", "pr-ours", xh_old)
    x_repo.git("merge", "--no-ff", "-X", "ours", xb_new, "-m", "merge -X ours")
    xh_ours = x_repo.git("rev-parse", "HEAD").stdout.strip()
    r_ours = probe.evaluate_carry_forward_case(x_repo.path, {
        "case_id": "fable-conflict-ours",
        "old_base": xb, "old_head": xh_old,
        "new_base": xb_new, "new_head": xh_ours,
        **_ELIGIBLE_POLICY,
    })
    assert r_ours["verdict"] == "rejected"
    assert {"merge_conflict", "paths_overlap"} <= set(r_ours["git_mechanical_reasons"])

    # 5. Evil merge reverting a main change -> rejected.
    repo.git("checkout", "-b", "pr-evil-revert", old_head)
    repo.git("merge", "--no-commit", "--no-ff", new_base)
    repo.git("rm", "-f", "main_only.txt")
    evil_revert = repo.commit("evil merge reverts main")
    r_erev = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "fable-evil-merge-revert-main",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": evil_revert,
        **_ELIGIBLE_POLICY,
    })
    assert r_erev["verdict"] == "rejected"
    assert {"replay_tree_mismatch", "delta_mismatch"} <= set(r_erev["git_mechanical_reasons"])

    # 6. Non-main parent with main-identical content -> rejected both with main_tip and with merge-base.
    repo.git("checkout", "-b", "fake-main", old_base)
    repo.write("main_only.txt", "main moved forward cleanly\n")
    fake_main = repo.commit("fake main with identical content")
    repo.git("checkout", "-b", "pr-fake-merge", old_head)
    repo.git("merge", "--no-ff", fake_main, "-m", "merge non-main twin")
    fake_merge_head = repo.git("rev-parse", "HEAD").stdout.strip()
    r_fake_1 = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "fable-non-main-twin-as-main-tip",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": fake_merge_head,
        **_ELIGIBLE_POLICY,
    })
    assert r_fake_1["verdict"] == "rejected"
    assert "new_base_not_ancestor_of_new_head" in r_fake_1["git_mechanical_reasons"]

    r_fake_2 = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "fable-non-main-twin-as-merge-base",
        "old_base": old_base, "old_head": old_head,
        "new_base": old_base, "new_head": fake_merge_head,
        **_ELIGIBLE_POLICY,
    })
    assert r_fake_2["verdict"] == "rejected"
    assert "base_did_not_advance" in r_fake_2["git_mechanical_reasons"]

    # 7. Main rewritten after review (old_base not ancestor of new_base) -> rejected.
    repo.git("checkout", "--orphan", "rewritten-main")
    repo.write("base.txt", "rewritten\n")
    rewritten_base = repo.commit("rewritten main")
    r_rew = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "fable-main-rewritten",
        "old_base": old_base, "old_head": old_head,
        "new_base": rewritten_base, "new_head": fake_merge_head,
        **_ELIGIBLE_POLICY,
    })
    assert r_rew["verdict"] == "rejected"
    assert "new_base_not_descendant_of_old_base" in r_rew["git_mechanical_reasons"]

    # 8. Chained update-branch refresh (two hops, old_head -> head_1 -> head_2) -> conservative unsupported topology.
    repo.git("checkout", "-b", "pr-hop1", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "hop 1")
    hop1 = repo.git("rev-parse", "HEAD").stdout.strip()
    repo.git("checkout", "main")
    repo.write("main_only_2.txt", "second main move\n")
    new_base_2 = repo.commit("main advance 2")
    repo.git("checkout", "-b", "pr-hop2", hop1)
    repo.git("merge", "--no-ff", new_base_2, "-m", "hop 2")
    hop2 = repo.git("rev-parse", "HEAD").stdout.strip()
    r_chain = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "chained-two-hop-merge",
        "old_base": old_base, "old_head": old_head,
        "new_base": new_base_2, "new_head": hop2,
        **_ELIGIBLE_POLICY,
    })
    assert r_chain["verdict"] == "rejected"
    assert r_chain["topology"] == "unsupported"
    assert "unsupported_topology:merge_parents_mismatch" in r_chain["git_mechanical_reasons"]


def test_adverse_topologies_and_ambiguous_missing_git_evidence(tmp_path):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "pr-clean", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "clean update")
    clean_merge = repo.git("rev-parse", "HEAD").stdout.strip()

    # 1. Octopus merge (3 parents) -> unsupported_topology.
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
        **_ELIGIBLE_POLICY,
    })
    assert r_octo["verdict"] == "rejected"
    assert r_octo["topology"] == "unsupported"
    assert "unsupported_topology:parents_count_3" in r_octo["reasons"]

    # 2. Missing recorded base -> unknown (Rule 14d: approval without recorded base never carries).
    r_missing = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "missing-base", "old_head": old_head, "new_base": new_base, "new_head": clean_merge,
        **_ELIGIBLE_POLICY,
    })
    assert r_missing["verdict"] == "unknown"
    assert r_missing["git_mechanical_verdict"] == "unknown"
    assert r_missing["policy_verdict"] == "eligible"
    assert "missing_required_field:old_base" in r_missing["reasons"]

    # 3. Abbreviated SHA or ref name -> unknown.
    r_short = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "short-sha", "old_base": old_base[:12], "old_head": old_head,
        "new_base": "main", "new_head": clean_merge,
        **_ELIGIBLE_POLICY,
    })
    assert r_short["verdict"] == "unknown"
    assert "invalid_commit_sha:old_base" in r_short["reasons"]
    assert "invalid_commit_sha:new_base" in r_short["reasons"]

    # 4. Unresolvable full 40-char SHA -> unknown.
    r_unres = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "unresolvable", "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": "f" * 40,
        **_ELIGIBLE_POLICY,
    })
    assert r_unres["verdict"] == "unknown"
    assert "unresolvable_commit:new_head" in r_unres["reasons"]

    # 5. Criss-cross merge producing 2 merge bases -> the Git axis is unknown (ambiguous_merge_base).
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
        "new_base": b2, "new_head": a1,
        **_ELIGIBLE_POLICY,
    })
    assert r_cc["git_mechanical_verdict"] == "unknown"
    assert r_cc["git_mechanical_reasons"] == ["ambiguous_merge_base"]
    # The canonical main anchor (main is still the base commit here) refuses both off-main bases,
    # so the combined verdict is rejected; it can never be eligible.
    assert r_cc["main_anchor_verdict"] == "rejected"
    assert {"recorded_base_not_on_main_first_parent", "new_base_not_on_main_first_parent"} <= set(
        r_cc["main_anchor_reasons"]
    )
    assert r_cc["verdict"] == "rejected"
    assert "ambiguous_merge_base" in r_cc["reasons"]

    # 6. File mode change (100644 -> 100755) on PR file during rebase -> rejected.
    # The mode is set in the index only. With core.fileMode=true (what git init writes on Linux) the
    # work-tree mode would be restaged by `git add -A` (an empty commit) and would block later checkouts,
    # so this repository ignores work-tree modes on every platform, as Windows does by default.
    repo.git("config", "core.fileMode", "false")
    repo.git("checkout", "-b", "pr-chmod", old_head)
    repo.git("rebase", new_base)
    repo.git("update-index", "--chmod=+x", "feature.py")
    chmod_head = repo.commit("change mode on feature.py")
    assert repo.git("ls-tree", chmod_head, "feature.py").stdout.startswith("100755 ")
    r_mode = probe.evaluate_carry_forward_case(repo.path, {
        "case_id": "mode-change", "old_base": old_base, "old_head": old_head,
        "new_base": new_base, "new_head": chmod_head,
        **_ELIGIBLE_POLICY,
    })
    assert r_mode["verdict"] == "rejected"
    assert {"replay_tree_mismatch", "delta_mismatch", "diff_bytes_mismatch"} <= set(r_mode["reasons"])

    # 7. Win32 case-folded path overlap (main adds Notes.txt, PR adds notes.txt).
    w_repo = _GitRepo(tmp_path / "win32-overlap")
    w_repo.git("config", "core.ignorecase", "false")
    wb = w_repo.base
    w_repo.git("checkout", "-b", "pr", wb)
    w_repo.write("notes.txt", "pr notes\n")
    wh_old = w_repo.commit("pr adds notes.txt")
    w_repo.git("checkout", "main")
    w_repo.write("Notes.txt", "main notes\n")
    wb_new = w_repo.commit("main adds Notes.txt")
    # merge-tree works in memory, so the case-differing names merge on every platform; never skip the check.
    mt = w_repo.git("merge-tree", "--write-tree", f"--merge-base={wb}", wb_new, wh_old, check=False)
    assert mt.returncode == 0, mt.stdout + mt.stderr
    w_tree = mt.stdout.strip().splitlines()[0]
    wh_new = w_repo.git("commit-tree", w_tree, "-p", wb_new, "-p", wh_old, "-m", "case merge").stdout.strip()
    r_win = probe.evaluate_carry_forward_case(w_repo.path, {
        "case_id": "win32-case-overlap", "old_base": wb, "old_head": wh_old,
        "new_base": wb_new, "new_head": wh_new,
        **_ELIGIBLE_POLICY,
    })
    assert r_win["verdict"] == "rejected"
    assert "paths_overlap" in r_win["reasons"]

    # 8. Non-linear merge commit buried inside new_base..new_head -> unsupported_topology.
    repo.git("checkout", "-b", "pr-rebased-nl", old_head)
    repo.git("rebase", new_base)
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
        **_ELIGIBLE_POLICY,
    })
    assert r_nl["verdict"] == "rejected"
    assert r_nl["topology"] == "unsupported"
    assert "unsupported_topology:merge_inside_rebased_range" in r_nl["reasons"]


def test_batch_cli_measure_separates_git_mechanical_and_policy_counts_and_preserves_readonly(tmp_path, monkeypatch):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "pr-clean", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "clean update")
    clean_merge = repo.git("rev-parse", "HEAD").stdout.strip()

    repo.git("checkout", "-b", "pr-rebased", old_head)
    repo.git("rebase", new_base)
    rebased_head = repo.git("rev-parse", "HEAD").stdout.strip()

    # Poison GIT_DIR in process environment to prove _git strips repository-override vars.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent-poison-git-dir"))

    snap_before = _snapshot_tree_hashes(repo.path / ".git")

    cases_file = tmp_path / "cases.json"
    cases_file.write_text(json.dumps([
        {
            "case_id": "pr-1-eligible", "old_base": old_base, "old_head": old_head,
            "new_base": new_base, "new_head": clean_merge,
            "pr_class": "b", "has_unretracted_veto": False,
            "re_review_events": 2, "re_review_wait_minutes": 18.5,
            **_anchored(old_base, old_head),
        },
        {
            # Mechanically eligible, but missing policy evidence -> overall unknown, git_mechanical eligible!
            "case_id": "pr-2-missing-policy", "old_base": old_base, "old_head": old_head,
            "new_base": new_base, "new_head": rebased_head,
            "re_review_events": 2, "re_review_wait_minutes": 11.5,
            **_anchored(old_base, old_head),
        },
        {
            # (a)-class: content approvals carry, the operator signature listed here never does.
            "case_id": "pr-3-aclass", "old_base": old_base, "old_head": old_head,
            "new_base": new_base, "new_head": clean_merge,
            "pr_class": "a", "has_unretracted_veto": False,
            "re_review_events": 2, "re_review_wait_minutes": 25.0,
            "approvals": [
                *_approvals(old_base, old_head),
                {"approval_id": "op-sign-1", "agent": "operator", "kind": "operator_signature",
                 "head": old_head, "recorded_base": old_base},
            ],
        },
        {
            "case_id": "pr-4-missing-base", "old_head": old_head,
            "new_base": new_base, "new_head": clean_merge,
            "pr_class": "b", "has_unretracted_veto": False,
            "re_review_events": 1, "re_review_wait_minutes": 5.0,
            **_anchored(old_base, old_head),
        },
        {
            # One approval recorded its base, the other did not: only the recorded one can carry.
            "case_id": "pr-5-one-unrecorded-base", "old_base": old_base, "old_head": old_head,
            "new_base": new_base, "new_head": clean_merge,
            "pr_class": "a", "has_unretracted_veto": False,
            "re_review_events": 2, "re_review_wait_minutes": 10.0,
            "approvals": [
                *_approvals(old_base, old_head),
                {"approval_id": "rco-pass-2", "agent": "claude-rco-1", "kind": "rco",
                 "head": old_head, "recorded_base": None},
            ],
        },
    ]), encoding="utf-8")

    out_file = tmp_path / "report.json"
    rc = probe.main(["measure", "--repo", str(repo.path), "--cases", str(cases_file), "--json-out", str(out_file)])
    assert rc == 0
    report = json.loads(out_file.read_text(encoding="utf-8"))

    assert report["offline_read_only"] is True
    assert report["merge_tree_odb_isolated"] is True
    assert report["enforcement"] is False
    assert report["affects_approvals"] is False
    assert report["ci_carries"] is False
    assert report["operator_signature_carries"] is False
    assert report["veto_lapses"] is False
    assert report["supported_topologies"] == ["update_branch_merge", "linear_rebase"]
    assert report["valid_pr_classes"] == ["a", "b", "mind", "allowlist"]
    assert report["diff_options"] == list(probe._PATCH_DIFF)

    assert report["schema"] == "wd.rule9a-carry-forward-measurement.v2"
    assert report["counts"] == {"total": 5, "eligible": 2, "rejected": 1, "unknown": 2}
    assert report["eligibility_rate"] == 0.4
    assert report["git_mechanical_counts"] == {"total": 5, "eligible": 4, "rejected": 0, "unknown": 1}
    assert report["git_mechanical_eligibility_rate"] == 0.8
    assert report["policy_counts"] == {"total": 5, "eligible": 4, "rejected": 0, "unknown": 1}
    assert report["main_anchor_counts"] == {"total": 5, "eligible": 4, "rejected": 0, "unknown": 1}
    assert report["approval_set_counts"] == {"total": 5, "eligible": 3, "rejected": 1, "unknown": 1}
    # Per-approval denominators: 6 build/RCO approvals; the operator signature is counted apart.
    assert report["approval_counts"] == {"total": 6, "eligible": 3, "rejected": 1, "unknown": 2}
    assert report["approval_counts_by_kind"] == {"rco": {"total": 6, "eligible": 3, "rejected": 1, "unknown": 2}}
    assert report["approval_reason_counts"] == {
        "approval_without_recorded_base": 1,
        "old_base_unresolved": 1,
        "old_head_unresolved": 1,
    }
    assert report["operator_signature_entries"] == 1
    assert report["fresh_operator_signature_required_cases"] == 2
    assert report["reason_counts"] == {
        "approval_without_recorded_base": 1,
        "main_anchor_not_evaluated": 1,
        "missing_policy_evidence:has_unretracted_veto": 1,
        "missing_policy_evidence:pr_class": 1,
        "missing_required_field:old_base": 1,
        "old_base_unresolved": 1,
        "old_head_unresolved": 1,
    }
    by_id = {c["case_id"]: c for c in report["cases"]}
    assert by_id["pr-3-aclass"]["verdict"] == "eligible"
    assert by_id["pr-3-aclass"]["fresh_operator_signature_required"] is True
    assert [e["reasons"] for e in by_id["pr-3-aclass"]["operator_signature_entries"]] == [["operator_signature_never_carries"]]
    assert by_id["pr-5-one-unrecorded-base"]["verdict"] == "rejected"
    assert [a["verdict"] for a in by_id["pr-5-one-unrecorded-base"]["approvals"]] == ["eligible", "rejected"]
    assert report["frozen_churn_metrics"] == {
        "cases_with_re_review_events": 5,
        "total_re_review_events": 9,
        "eligible_avoidable_re_review_events": 4,
        "git_mechanical_eligible_re_review_events": 8,
        "cases_with_re_review_wait_minutes": 5,
        "total_re_review_wait_minutes": 70.0,
        "eligible_avoidable_re_review_wait_minutes": 43.5,
        "git_mechanical_eligible_re_review_wait_minutes": 65.0,
    }

    # Verify zero repo mutation across the entire .git directory (refs, index, objects).
    assert _snapshot_tree_hashes(repo.path / ".git") == snap_before


def test_copied_main_side_parent_is_refused_by_the_independent_main_anchor(tmp_path):
    """Regression: a head merging a side branch that copies main's content was eligible when the caller supplied it as new_base."""
    repo, old_base, old_head, main_tip = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "copy-of-main", old_base)
    repo.write("main_only.txt", "main moved forward cleanly\n")
    side = repo.commit("same content as main, off main")
    assert repo.git("rev-parse", f"{side}^{{tree}}").stdout.strip() == repo.git("rev-parse", f"{main_tip}^{{tree}}").stdout.strip()
    repo.git("checkout", "-b", "pr-side-merge", old_head)
    repo.git("merge", "--no-ff", side, "-m", "merge copied main")
    new_head = repo.git("rev-parse", "HEAD").stdout.strip()
    case = {
        "case_id": "copied-main-side-parent",
        "old_base": old_base, "old_head": old_head, "new_base": side, "new_head": new_head,
        **_ELIGIBLE_POLICY, **_anchored(old_base, old_head),
    }

    res = probe.evaluate_carry_forward_case(repo.path, case)
    # Relative to the caller's new_base the content looks identical; only the anchor can tell.
    assert res["git_mechanical_verdict"] == "eligible"
    assert res["topology"] == "update_branch_merge"
    assert res["main_anchor_verdict"] == "rejected"
    assert res["main_anchor_reasons"] == [
        "new_base_not_on_main_first_parent",
        "new_base_not_main_merge_base_of_new_head",
    ]
    assert res["main_tip"] == main_tip
    assert res["verdict"] == "rejected"
    assert [a["verdict"] for a in res["approvals"]] == ["rejected"]

    # Supplying the real main tip as new_base is refused as well (the head never met main).
    res_main = probe.evaluate_carry_forward_case(repo.path, {**case, "new_base": main_tip})
    assert res_main["verdict"] == "rejected"
    assert "new_base_not_main_merge_base_of_new_head" in res_main["main_anchor_reasons"]

    # Naming the side branch as main (RCO2 review of 2293 at 56ccb3a1) is refused in every entry point:
    # the Python case, the evaluate CLI and the measure CLI, and the anchor stays origin/main.
    redirect = {**case, "main_ref": "refs/heads/copy-of-main"}
    res_redirect = probe.evaluate_carry_forward_case(repo.path, redirect)
    assert res_redirect["main_anchor_reasons"] == ["main_ref_not_canonical"]
    assert res_redirect["main_ref"] == "refs/remotes/origin/main"
    assert res_redirect["verdict"] == "rejected"
    approvals_file = tmp_path / "approvals.json"
    approvals_file.write_text(json.dumps(case["approvals"]), encoding="utf-8")
    cli_out = tmp_path / "redirect_cli.json"
    assert probe.main([
        "evaluate", "--repo", str(repo.path), "--old-base", old_base, "--old-head", old_head,
        "--new-base", side, "--new-head", new_head, "--pr-class", "b", "--no-unretracted-veto",
        "--approvals-file", str(approvals_file), "--main-ref", "refs/heads/copy-of-main",
        "--json-out", str(cli_out),
    ]) == 0
    assert json.loads(cli_out.read_text(encoding="utf-8"))["verdict"] == "rejected"
    cases_file = tmp_path / "redirect_cases.json"
    cases_file.write_text(json.dumps([{**redirect, "case_id": "redirect"}, {**case, "case_id": "plain"}]), encoding="utf-8")
    measure_out = tmp_path / "redirect_measure.json"
    assert probe.main(["measure", "--repo", str(repo.path), "--cases", str(cases_file), "--json-out", str(measure_out)]) == 0
    measured = json.loads(measure_out.read_text(encoding="utf-8"))
    assert measured["counts"] == {"total": 2, "eligible": 0, "rejected": 2, "unknown": 0}
    assert measured["main_anchor_counts"]["eligible"] == 0


def test_main_anchor_fails_closed_on_missing_pinned_or_stale_main(tmp_path):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "pr-clean", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "clean update")
    clean_merge = repo.git("rev-parse", "HEAD").stdout.strip()
    case = {
        "old_base": old_base, "old_head": old_head, "new_base": new_base, "new_head": clean_merge,
        **_ELIGIBLE_POLICY, **_anchored(old_base, old_head),
    }
    assert probe.evaluate_carry_forward_case(repo.path, case)["verdict"] == "eligible"

    # The anchor is fixed: restating the canonical ref is accepted, anything else is refused.
    assert probe.CANONICAL_MAIN_REF == "refs/remotes/origin/main"
    r_canon = probe.evaluate_carry_forward_case(repo.path, {**case, "main_ref": "refs/remotes/origin/main"})
    assert r_canon["verdict"] == "eligible"
    assert r_canon["main_ref"] == "refs/remotes/origin/main"
    for bad_ref in ("refs/heads/main", "main", "origin/main", "refs/remotes/origin/main^0",
                    "refs/remotes/origin/main ", "refs/heads/../main", "", 7, True, ["refs/remotes/origin/main"]):
        r_bad = probe.evaluate_carry_forward_case(repo.path, {**case, "main_ref": bad_ref})
        assert r_bad["main_anchor_reasons"] == ["main_ref_not_canonical"], bad_ref
        assert r_bad["main_anchor_verdict"] == "rejected"
        assert r_bad["verdict"] == "rejected"

    # Absent canonical ref -> unknown, never eligible.
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    r_absent = probe.evaluate_carry_forward_case(repo.path, case)
    assert r_absent["main_anchor_reasons"] == ["main_ref_unresolvable"]
    assert r_absent["verdict"] == "unknown"

    # A symbolic canonical ref (here pointing at local main, which holds the same commit) -> unknown.
    repo.git("symbolic-ref", "refs/remotes/origin/main", "refs/heads/main")
    r_symbolic = probe.evaluate_carry_forward_case(repo.path, case)
    assert r_symbolic["main_anchor_reasons"] == ["main_ref_symbolic"]
    assert r_symbolic["verdict"] == "unknown"
    repo.git("symbolic-ref", "--delete", "refs/remotes/origin/main")
    repo.sync_origin_main()
    assert probe.evaluate_carry_forward_case(repo.path, case)["verdict"] == "eligible"

    # A pinned main tip must lie on the main ref's first-parent chain.
    r_pin_ok = probe.evaluate_carry_forward_case(repo.path, {**case, "main_tip": new_base})
    assert r_pin_ok["verdict"] == "eligible"
    r_pin_off = probe.evaluate_carry_forward_case(repo.path, {**case, "main_tip": old_head})
    assert r_pin_off["main_anchor_reasons"] == ["main_tip_not_on_main_first_parent"]
    assert r_pin_off["verdict"] == "rejected"
    r_pin_short = probe.evaluate_carry_forward_case(repo.path, {**case, "main_tip": new_base[:12]})
    assert r_pin_short["main_anchor_reasons"] == ["invalid_commit_sha:main_tip"]
    assert r_pin_short["verdict"] == "unknown"

    # Main moves on after the refresh: the anchor still finds the refresh base.
    repo.git("checkout", "main")
    repo.write("later.txt", "later main\n")
    repo.commit("later main")
    assert probe.evaluate_carry_forward_case(repo.path, case)["verdict"] == "eligible"

    # A pinned anchor older than the refresh base cannot see it on its first-parent chain.
    r_old_pin = probe.evaluate_carry_forward_case(repo.path, {**case, "main_tip": old_base})
    assert r_old_pin["verdict"] == "rejected"
    assert "new_base_not_on_main_first_parent" in r_old_pin["main_anchor_reasons"]


def test_recorded_base_per_approval_and_operator_signature_are_kept_apart(tmp_path):
    repo, old_base, old_head, new_base = _make_base_and_pr_with_advanced_main(tmp_path)
    repo.git("checkout", "-b", "pr-clean", old_head)
    repo.git("merge", "--no-ff", new_base, "-m", "clean update")
    clean_merge = repo.git("rev-parse", "HEAD").stdout.strip()
    case = {
        "old_base": old_base, "old_head": old_head, "new_base": new_base, "new_head": clean_merge,
        "pr_class": "a", "has_unretracted_veto": False,
    }

    def run(approvals):
        return probe.evaluate_carry_forward_case(repo.path, {**case, "approvals": approvals})

    good = _approvals(old_base, old_head)[0]
    assert run(None)["approval_reasons"] == ["missing_approval_evidence"]
    assert run(None)["verdict"] == "unknown"
    assert run("rco")["approval_reasons"] == ["invalid_approval_evidence"]
    assert run([])["approval_reasons"] == ["no_content_approval_at_old_head"]
    assert run([])["verdict"] == "rejected"

    cases = {
        "approval_without_recorded_base": ({**good, "recorded_base": None}, "rejected"),
        "recorded_base_not_full_object_name": ({**good, "recorded_base": old_base[:8]}, "rejected"),
        "recorded_base_differs_from_old_base": ({**good, "recorded_base": new_base}, "rejected"),
        "approval_head_not_old_head": ({**good, "head": clean_merge}, "rejected"),
        "approval_head_missing": ({**good, "head": None}, "unknown"),
        "approval_head_not_full_object_name": ({**good, "head": old_head.upper()}, "unknown"),
        "invalid_approval_kind": ({**good, "kind": "operator"}, "unknown"),
    }
    for reason, (entry, expected) in cases.items():
        res = run([entry])
        assert res["approvals"][0]["reasons"] == [reason], (reason, res["approvals"])
        assert res["approvals"][0]["verdict"] == expected, reason
        assert res["verdict"] == expected, reason
    assert run(["not-a-mapping"])["approvals"][0]["reasons"] == ["invalid_approval_entry"]

    # Build and RCO approvals at the old head with the recorded base carry for an (a)-class PR,
    # while the operator signature never carries and does not decide the content verdict.
    signature = {"approval_id": "op-1", "agent": "operator", "kind": "operator_signature",
                 "head": old_head, "recorded_base": old_base}
    res = run([good, {**good, "approval_id": "build-1", "kind": "build", "agent": "codex-lead-1"}, signature])
    assert res["verdict"] == "eligible", res
    assert [a["kind"] for a in res["approvals"]] == ["rco", "build"]
    assert [a["verdict"] for a in res["approvals"]] == ["eligible", "eligible"]
    assert res["operator_signature_entries"][0]["reasons"] == ["operator_signature_never_carries"]
    assert res["fresh_operator_signature_required"] is True
    assert res["operator_signature_carries"] is False
    assert run([signature])["approval_reasons"] == ["no_content_approval_at_old_head"]

    # A veto still refuses every approval.
    vetoed = probe.evaluate_carry_forward_case(repo.path, {**case, "has_unretracted_veto": True, "approvals": [good]})
    assert vetoed["verdict"] == "rejected"
    assert [a["verdict"] for a in vetoed["approvals"]] == ["rejected"]
