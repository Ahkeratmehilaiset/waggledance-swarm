# SPDX-License-Identifier: Apache-2.0
"""Adversarial truth table for Rule 14d carry-forward eligibility (WP-3 B, evidence only, not wired).

Builds small synthetic Git histories in a temporary folder and evaluates each case with an
independent reference oracle written from the CLAUDE.md Rule 14d text:

* content approvals carry only when the re-push is content-identical to the approved head:
  ``git patch-id --stable`` equal AND the diff bytes against the respective base equal;
* the reviewed base is the one recorded in the approval event, never derived later; no recorded
  base means no carry;
* CI never carries, an operator signature never carries, a veto never lapses.

Oracle choices that Rule 14d leaves open are named in ``OPEN_CHOICES`` so Gemini's tool and Lead
can compare them explicitly. Run: python carry_forward_truth_table.py --out <dir> [--tmp <dir>]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

DIFF_ARGS = ["diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv",
             "--no-color", "-U3"]
OPEN_CHOICES = {
    "new_base": "merge-base(current main tip, new head), the three-dot base GitHub shows for the PR",
    "diff_options": " ".join(DIFF_ARGS[1:]) + " (object diff, never the worktree, so autocrlf cannot matter)",
    "byte_identity": "literal: hunk headers are part of the bytes, so a main change that only shifts "
                     "line numbers in a PR file makes the re-push ineligible",
    "mechanical_replay": "new head tree must equal a clean git merge-tree --write-tree of the old head "
                         "onto the new base with the recorded base as merge base (no conflict, no extra edit)",
    "chain": "the approved head is compared directly with the newest head, not step by step",
}


class Repo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, check: bool = True, raw: bool = False):
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_AUTHOR_DATE": "2026-12-09T00:00:00Z", "GIT_COMMITTER_DATE": "2026-12-09T00:00:00Z"}
        cmd = ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@invalid", "-c", "core.autocrlf=false",
               "-c", "commit.gpgsign=false", "-C", str(self.path), *args]
        result = subprocess.run(cmd, capture_output=True, env=env)
        if check and result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {result.stderr.decode(errors='replace')}")
        return result if raw else result.stdout.decode("utf-8", errors="replace").strip()

    def write(self, name: str, data: str | bytes, mode_exec: bool = False) -> None:
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data if isinstance(data, bytes) else data.encode())
        self.git("add", name)
        if mode_exec:
            self.git("update-index", "--chmod=+x", name)

    def commit(self, message: str) -> str:
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def checkout(self, ref: str, new: str | None = None) -> None:
        self.git("checkout", "-q", *(["-b", new] if new else []), ref)

    def exists(self, rev: str) -> bool:
        return self.git("cat-file", "-e", f"{rev}^{{commit}}", check=False, raw=True).returncode == 0

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.git("merge-base", "--is-ancestor", a, b, check=False, raw=True).returncode == 0

    def diff(self, base: str, head: str) -> bytes:
        return self.git(*DIFF_ARGS, base, head, raw=True).stdout

    def patch_id(self, diff: bytes) -> str:
        result = subprocess.run(["git", "-C", str(self.path), "patch-id", "--stable"], input=diff,
                                capture_output=True)
        return result.stdout.decode().split(" ")[0] if result.stdout else ""


def evaluate(repo: Repo, *, recorded_base: str | None, old_head: str, new_head: str, main_tip: str) -> dict:
    """Reference oracle. Returns eligible plus the first failing reason (fail closed)."""
    facts: dict = {"ci_carries": False, "operator_signature_carries": False, "veto_lapses": False}

    def verdict(reason: str, eligible: bool = False) -> dict:
        return {"eligible": eligible, "reason": reason, **facts}

    if not recorded_base:
        return verdict("no_recorded_base")
    for name, rev in (("recorded_base", recorded_base), ("old_head", old_head), ("new_head", new_head),
                      ("main_tip", main_tip)):
        if not repo.exists(rev):
            return verdict(f"{name}_missing")
    if not repo.is_ancestor(recorded_base, old_head):
        return verdict("recorded_base_not_ancestor_of_old_head")
    if not repo.is_ancestor(recorded_base, main_tip):
        return verdict("main_rewritten_recorded_base_not_on_main")
    new_base = repo.git("merge-base", main_tip, new_head)
    if not repo.is_ancestor(recorded_base, new_base):
        return verdict("new_base_not_after_recorded_base")
    old_diff, new_diff = repo.diff(recorded_base, old_head), repo.diff(new_base, new_head)
    plain_old = repo.git("diff", "--no-color", recorded_base, old_head, raw=True).stdout
    plain_new = repo.git("diff", "--no-color", new_base, new_head, raw=True).stdout
    facts.update(plain_diff_equal=plain_old == plain_new,
                 plain_patch_id_equal=repo.patch_id(plain_old) == repo.patch_id(plain_new))
    facts.update(old_patch_id=repo.patch_id(old_diff), new_patch_id=repo.patch_id(new_diff),
                 old_diff_sha256=hashlib.sha256(old_diff).hexdigest(),
                 new_diff_sha256=hashlib.sha256(new_diff).hexdigest())
    if facts["old_patch_id"] != facts["new_patch_id"]:
        return verdict("patch_id_differs")
    if old_diff != new_diff:
        return verdict("diff_bytes_differ")
    replay = repo.git("merge-tree", "--write-tree", f"--merge-base={recorded_base}", new_base, old_head,
                      check=False, raw=True)
    if replay.returncode != 0:
        return verdict("mechanical_replay_conflicts")
    if replay.stdout.decode().split()[0] != repo.git("rev-parse", f"{new_head}^{{tree}}"):
        return verdict("new_head_tree_differs_from_mechanical_replay")
    return verdict("content_identical", eligible=True)


def base_repo(tmp: Path, name: str) -> tuple[Repo, str, str]:
    """main with app.py and lib.py; PR branch edits app.py. Returns repo, recorded base, approved head."""
    repo = Repo(tmp / name)
    repo.write("app.py", "".join(f"line {i}\n" for i in range(1, 21)))
    repo.write("lib.py", "def f():\n    return 1\n")
    repo.commit("root")
    repo.write("README", "base\n")
    base = repo.commit("base")
    repo.checkout("main", "pr")
    repo.write("app.py", (repo.path / "app.py").read_text().replace("line 10\n", "line 10\nif ok:\n    run()\n"))
    head = repo.commit("pr change")
    return repo, base, head


def advance_main(repo: Repo, name: str = "other.txt", data: str = "main moved\n") -> str:
    repo.checkout("main")
    repo.write(name, data)
    return repo.commit("main advances")


def merge_into_pr(repo: Repo, main_ref: str, *, extra: tuple[str, str] | None = None) -> str:
    repo.checkout("pr")
    result = repo.git("merge", "-q", "--no-ff", "--no-edit", main_ref, check=False, raw=True)
    if result.returncode != 0:
        raise RuntimeError("unexpected conflict")
    if extra:
        repo.write(*extra)
        repo.git("commit", "-q", "--amend", "--no-edit")
    return repo.git("rev-parse", "HEAD")


def case_main_only_merge(tmp):
    repo, base, head = base_repo(tmp, "c01")
    tip = advance_main(repo)
    return repo, base, head, merge_into_pr(repo, tip), tip


def case_main_only_rebase(tmp):
    repo, base, head = base_repo(tmp, "c02")
    tip = advance_main(repo)
    repo.checkout("pr")
    repo.git("rebase", "-q", tip)
    return repo, base, head, repo.git("rev-parse", "HEAD"), tip


def case_chained_refresh(tmp):
    repo, base, head = base_repo(tmp, "c03")
    merge_into_pr(repo, advance_main(repo, "a.txt"))
    tip = advance_main(repo, "b.txt")
    return repo, base, head, merge_into_pr(repo, tip), tip


def case_main_shifts_lines_in_pr_file(tmp):
    repo, base, head = base_repo(tmp, "c04")
    repo.checkout("main")
    repo.write("app.py", "header\n" + (repo.path / "app.py").read_text())
    tip = repo.commit("main inserts a header line in app.py")
    return repo, base, head, merge_into_pr(repo, tip), tip


def case_whitespace_change_same_patch_id(tmp):
    repo, base, head = base_repo(tmp, "c05")
    tip = advance_main(repo)
    merge_into_pr(repo, tip)
    repo.write("app.py", (repo.path / "app.py").read_text().replace("    run()\n", "run()\n"))
    return repo, base, head, repo.commit("dedent: changes behaviour, patch-id ignores whitespace"), tip


def case_binary_content_change(tmp):
    repo = Repo(tmp / "c06")
    repo.write("app.py", "x = 1\n")
    base = repo.commit("base")
    repo.checkout("main", "pr")
    repo.write("model.bin", bytes(range(256)) * 4)
    head = repo.commit("pr adds binary")
    tip = advance_main(repo)
    merge_into_pr(repo, tip)
    repo.write("model.bin", bytes(reversed(range(256))) * 4)
    return repo, base, head, repo.commit("binary content changed"), tip


def case_mode_change(tmp):
    repo, base, head = base_repo(tmp, "c07")
    tip = advance_main(repo)
    merge_into_pr(repo, tip)
    repo.write("app.py", (repo.path / "app.py").read_text(), mode_exec=True)
    return repo, base, head, repo.commit("chmod +x"), tip


def _conflicting_main(repo: Repo) -> str:
    repo.checkout("main")
    repo.write("app.py", (repo.path / "app.py").read_text().replace("line 10\n", "line ten\n"))
    return repo.commit("main edits the PR line")


def case_conflict_manual_edit(tmp):
    repo, base, head = base_repo(tmp, "c08")
    tip = _conflicting_main(repo)
    repo.checkout("pr")
    repo.git("merge", "-q", "--no-edit", tip, check=False)
    repo.write("app.py", (repo.path / "app.py").read_text().split("<<<<<<<")[0]
               + "line ten\nif ok:\n    run()\n" + "".join(f"line {i}\n" for i in range(11, 21)))
    repo.git("commit", "-q", "--no-edit")
    return repo, base, head, repo.git("rev-parse", "HEAD"), tip


def case_conflict_resolved_to_pr_side(tmp):
    repo, base, head = base_repo(tmp, "c09")
    tip = _conflicting_main(repo)
    repo.checkout("pr")
    repo.git("merge", "-q", "--no-edit", "-X", "ours", tip)
    return repo, base, head, repo.git("rev-parse", "HEAD"), tip


def case_evil_merge(tmp):
    repo, base, head = base_repo(tmp, "c10")
    tip = advance_main(repo)
    return repo, base, head, merge_into_pr(repo, tip, extra=("lib.py", "def f():\n    return 2\n")), tip


def case_evil_merge_reverting_main(tmp):
    repo, base, head = base_repo(tmp, "c11")
    tip = advance_main(repo)
    return repo, base, head, merge_into_pr(repo, tip, extra=("other.txt", "")), tip


def case_non_main_parent(tmp):
    repo, base, head = base_repo(tmp, "c12")
    tip = advance_main(repo)
    repo.checkout(base, "side")
    repo.write("other.txt", "main moved\n")
    side = repo.commit("same content as main, but not main")
    return repo, base, head, merge_into_pr(repo, side), tip


def case_main_rewritten(tmp):
    repo, base, head = base_repo(tmp, "c13")
    repo.checkout("main")
    repo.git("commit", "-q", "--amend", "-m", "rewritten base")
    tip = advance_main(repo)
    return repo, base, head, merge_into_pr(repo, tip), tip


def case_no_recorded_base(tmp):
    repo, _, head, new, tip = case_main_only_merge(tmp / "n")
    return repo, None, head, new, tip


def case_recorded_base_not_ancestor(tmp):
    repo, base, head = base_repo(tmp, "c15")
    tip = advance_main(repo)
    return repo, tip, head, merge_into_pr(repo, tip), tip


def case_old_head_missing(tmp):
    repo, base, head, new, tip = case_main_only_merge(tmp / "m")
    return repo, base, "0" * 39 + "1", new, tip


def case_net_zero_extra_commits(tmp):
    repo, base, head = base_repo(tmp, "c17")
    repo.write("lib.py", "def f():\n    return 3\n")
    repo.commit("temporary change")
    repo.git("revert", "--no-edit", "HEAD")
    tip = advance_main(repo)
    return repo, base, head, merge_into_pr(repo, tip), tip


def case_pr_adds_line_elsewhere(tmp):
    repo, base, head = base_repo(tmp, "c18")
    tip = advance_main(repo)
    merge_into_pr(repo, tip)
    repo.write("lib.py", "def f():\n    return 1\n# note\n")
    return repo, base, head, repo.commit("extra content"), tip


CASES = [
    ("main_only_refresh_by_merge", case_main_only_merge, True, "content_identical"),
    ("main_only_refresh_by_rebase", case_main_only_rebase, True, "content_identical"),
    ("main_only_refresh_twice_chained", case_chained_refresh, True, "content_identical"),
    ("main_shifts_line_numbers_in_pr_file", case_main_shifts_lines_in_pr_file, False, "diff_bytes_differ"),
    ("content_change_same_patch_id_whitespace", case_whitespace_change_same_patch_id, False, "diff_bytes_differ"),
    ("binary_content_change", case_binary_content_change, False, "patch_id_differs"),
    ("mode_change_only", case_mode_change, False, "patch_id_differs"),
    ("manual_conflict_edit", case_conflict_manual_edit, False, "patch_id_differs"),
    ("conflict_resolved_to_pr_side", case_conflict_resolved_to_pr_side, False, "patch_id_differs"),
    ("evil_merge_extra_edit", case_evil_merge, False, "patch_id_differs"),
    ("evil_merge_reverts_main_change", case_evil_merge_reverting_main, False, "patch_id_differs"),
    ("non_main_parent_same_content", case_non_main_parent, False, "patch_id_differs"),
    ("main_rewritten_after_review", case_main_rewritten, False, "main_rewritten_recorded_base_not_on_main"),
    ("missing_recorded_base", case_no_recorded_base, False, "no_recorded_base"),
    ("recorded_base_not_ancestor_of_old_head", case_recorded_base_not_ancestor, False,
     "recorded_base_not_ancestor_of_old_head"),
    ("old_head_object_missing", case_old_head_missing, False, "old_head_missing"),
    ("net_zero_extra_commits_then_refresh", case_net_zero_extra_commits, True, "content_identical"),
    ("added_content_elsewhere", case_pr_adds_line_elsewhere, False, "patch_id_differs"),
]


def run(tmp: Path) -> list[dict]:
    rows = []
    for name, build, expect_eligible, expect_reason in CASES:
        repo, base, old, new, tip = build(tmp)
        got = evaluate(repo, recorded_base=base, old_head=old, new_head=new, main_tip=tip)
        rows.append({"case": name, "expected_eligible": expect_eligible, "expected_reason": expect_reason,
                     "eligible": got["eligible"], "reason": got["reason"],
                     "match": (got["eligible"], got["reason"]) == (expect_eligible, expect_reason),
                     "same_patch_id": got.get("old_patch_id") == got.get("new_patch_id") if "old_patch_id" in got
                     else None,
                     "plain_diff_equal": got.get("plain_diff_equal"),
                     "plain_patch_id_equal": got.get("plain_patch_id_equal"),
                     "ci_carries": got["ci_carries"], "operator_signature_carries": got["operator_signature_carries"],
                     "veto_lapses": got["veto_lapses"]})
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--tmp", type=Path)
    args = parser.parse_args(argv)
    tmp = Path(tempfile.mkdtemp(prefix="wp3-", dir=args.tmp))
    try:
        rows = run(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    git_version = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "truth_table.json").write_text(json.dumps(
        {"schema": "wd.rule14d-carry-forward-truth-table.v1", "git": git_version, "open_choices": OPEN_CHOICES,
         "rows": rows}, indent=1) + "\n", encoding="utf-8")
    for row in rows:
        print(f"{'OK  ' if row['match'] else 'MISS'} {row['case']:<42} eligible={row['eligible']!s:<5} "
              f"{row['reason']:<44} same_patch_id={row['same_patch_id']!s:<5} plain_diff_equal={row['plain_diff_equal']}")
    misses = sum(not r["match"] for r in rows)
    print(f"{len(rows)} cases, {misses} mismatches, {git_version}")
    return 1 if misses else 0


if __name__ == "__main__":
    sys.exit(main())
