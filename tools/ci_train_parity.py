# SPDX-License-Identifier: BUSL-1.1
"""Read-only mechanical parity checker for coalesced integration train PRs.

Verifies fail-closed before a train head is reviewed or merged that:
  1. The live checkout HEAD matches the recorded candidate train head (unless
     explicitly running in tree-only / detached-check mode).
  2. Every constituent PR has a valid non-empty commit range and changed-file
     set against its own merge base (using ``git diff --no-renames`` and
     ``git log --no-renames`` with ``-c core.quotePath=false``).
  3. Constituent changed-file sets are strictly pairwise disjoint.
  4. Iteratively folding all constituents onto ``train_base`` via
     ``git merge-tree --write-tree`` succeeds with zero conflicts.
  5. The candidate train tree OID equals the projected merge-tree OID.
  6. For every constituent, its stable ``git patch-id --stable`` against its
     own merge base equals its stable patch-id against ``train_base`` inside
     the candidate train tree.
  7. Every constituent file's blob SHA and mode at the candidate train head
     equal those at the constituent head (including deletions).
  8. ``classify_ab`` class is computed for each constituent and propagated to
     the train (``a`` if any constituent is ``a``).
  9. All task IDs requiring a Bridge peer-veto scan (train task + every
     constituent task) are listed deterministically, with optional read-only
     invocation of the installed pinned veto scanner per task.

This tool is strictly read-only and does NOT modify git state, Bridge state,
merge gates, or CI workflows.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.check_standing_consensus_sign_class import classify_ab

SCHEMA_VERSION = "wd.ci-train-parity.v1"
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_PINNED_VETO_TOOL_NAME = "tools/check_bridge_changes_requested.py"
_BRIDGE_ENV_PREFIXES = (
    "AGENT_BRIDGE_",
    "WD_BRIDGE_",
    "WD_AGENT_",
    "WD_RUN_",
    "WD_SESSION_",
    "WD_OWNER_",
    "WD_CLAIM_",
    "WD_REBOOT_",
    "WD_MIND_",
    "WD_LANE_",
)


class TrainParityInputError(ValueError):
    """Raised on missing, malformed, or unresolvable inputs (fail-closed)."""


def _sanitized_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in list(env.keys()):
        if any(k.startswith(p) for p in _BRIDGE_ENV_PREFIXES):
            env.pop(k, None)
    return env


def _run_git(
    repo: Path,
    args: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    check: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    cmd = ["git", "-C", str(repo), "-c", "core.quotePath=false", *args]
    env = _sanitized_git_env()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        cmd,
        input=input_bytes,
        capture_output=True,
        env=env,
        check=False,
    )
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        raise TrainParityInputError(
            f"git {' '.join(args)} failed (exit={proc.returncode}): {err or out}"
        )
    return proc


def _resolve_oid(repo: Path, ref: str, obj_type: str) -> str:
    if not ref or not isinstance(ref, str) or not ref.strip():
        raise TrainParityInputError(f"missing {obj_type} ref")
    proc = _run_git(repo, ["rev-parse", "--verify", f"{ref.strip()}^{{{obj_type}}}"])
    oid = proc.stdout.decode("ascii", errors="replace").strip().lower()
    if not _HEX40_RE.match(oid):
        raise TrainParityInputError(f"resolved invalid {obj_type} OID for {ref!r}: {oid!r}")
    return oid


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    proc = _run_git(repo, ["merge-base", "--is-ancestor", ancestor, descendant], check=False)
    return proc.returncode == 0


def _merge_base(repo: Path, a: str, b: str) -> str:
    proc = _run_git(repo, ["merge-base", a, b])
    oid = proc.stdout.decode("ascii", errors="replace").strip().lower()
    if not _HEX40_RE.match(oid):
        raise TrainParityInputError(f"invalid merge-base for {a} and {b}: {oid!r}")
    return oid


def _diff_name_only(repo: Path, left: str, right: str) -> list[str]:
    proc = _run_git(
        repo, ["diff", "--no-renames", "--no-ext-diff", "--name-only", "-z", left, right]
    )
    entries = [
        part.decode("utf-8", errors="surrogateescape")
        for part in proc.stdout.split(b"\x00")
        if part
    ]
    return sorted(set(entries))


def _stable_patch_id(repo: Path, diff_bytes: bytes) -> str:
    if not diff_bytes:
        return ""
    proc = _run_git(repo, ["patch-id", "--stable"], input_bytes=diff_bytes)
    first = proc.stdout.decode("ascii", errors="replace").strip().splitlines()
    if not first:
        return ""
    tok = first[0].split()[0].lower()
    if not _HEX40_RE.match(tok):
        raise TrainParityInputError(f"unexpected git patch-id output: {first[0]!r}")
    return tok


def _diff_bytes(
    repo: Path,
    left: str,
    right: str,
    paths: Sequence[str] | None = None,
) -> bytes:
    args = [
        "diff",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--binary",
        left,
        right,
    ]
    if paths:
        args.append("--")
        args.extend(paths)
    return _run_git(repo, args).stdout


def _tree_entry(repo: Path, tree_ish: str, path: str) -> tuple[str | None, str | None]:
    """Return (mode, blob_oid) for path in tree_ish, or (None, None) if absent."""
    proc = _run_git(repo, ["ls-tree", "-z", tree_ish, "--", path])
    records = [rec for rec in proc.stdout.split(b"\x00") if rec]
    if not records:
        return None, None
    first = records[0].decode("utf-8", errors="surrogateescape")
    meta, sep, entry_path = first.partition("\t")
    if not sep or entry_path != path:
        return None, None
    parts = meta.split()
    if len(parts) < 3:
        raise TrainParityInputError(f"unexpected git ls-tree line for {path!r}: {first!r}")
    return parts[0], parts[2].lower()


def _log_commits(repo: Path, base: str, head: str) -> list[str]:
    proc = _run_git(repo, ["log", "--no-renames", "--format=%H", f"{base}..{head}"])
    return [
        ln.strip().lower()
        for ln in proc.stdout.decode("ascii", errors="replace").splitlines()
        if ln.strip()
    ]


def _git_objects_dir(repo: Path) -> Path:
    proc = _run_git(repo, ["rev-parse", "--git-common-dir"])
    raw = proc.stdout.decode("utf-8", errors="surrogateescape").strip()
    common_dir = Path(raw)
    if not common_dir.is_absolute():
        common_dir = (repo / common_dir).resolve()
    return (common_dir / "objects").resolve()


def _run_merge_tree(
    repo: Path,
    merge_base_commit: str,
    commit_a: str,
    commit_b: str,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[bool, str | None, str]:
    """Run ``git merge-tree --write-tree --merge-base=<base> <commit_a> <commit_b>``.

    Always passes commit operands (never bare tree OIDs) for compatibility with
    Git 2.38+ including Git 2.43.0 on Ubuntu CI runners.
    """
    proc = _run_git(
        repo,
        ["merge-tree", "--write-tree", f"--merge-base={merge_base_commit}", commit_a, commit_b],
        check=False,
        extra_env=extra_env,
    )
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    first_line = out.splitlines()[0].strip().lower() if out else ""
    if proc.returncode == 0 and _HEX40_RE.match(first_line):
        return True, first_line, ""
    detail = out or err or f"merge-tree exited with code {proc.returncode}"
    return False, None, detail


def _commit_ephemeral_tree(
    repo: Path,
    tree_oid: str,
    parent_commit: str,
    *,
    extra_env: Mapping[str, str],
) -> str:
    """Wrap an intermediate projected tree in an ephemeral commit inside the temp object dir."""
    proc = _run_git(
        repo,
        ["commit-tree", tree_oid, "-p", parent_commit, "-m", "wd ephemeral train fold"],
        extra_env=extra_env,
    )
    commit_oid = proc.stdout.decode("ascii", errors="replace").strip().lower()
    if not _HEX40_RE.match(commit_oid):
        raise TrainParityInputError(f"unexpected git commit-tree output: {commit_oid!r}")
    return commit_oid


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _find_bundle_manifest(wrapper_path: Path) -> tuple[str | None, str | None]:
    """Locate a pinned bundle deployment-manifest.json near the wrapper for provenance."""
    candidates: list[Path] = []
    bundle_env = os.environ.get("WD_REBOOT_BUNDLE", "").strip()
    if bundle_env:
        bp = Path(bundle_env)
        if bp.is_absolute():
            candidates.append(bp / "deployment-manifest.json")
    for parent in (wrapper_path.parent, *wrapper_path.parents[:2]):
        candidates.append(parent / "deployment-manifest.json")
    seen: set[Path] = set()
    for cand in candidates:
        resolved = cand.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file():
            return str(resolved), _sha256_file(resolved)
    return None, None


def _resolve_veto_scanner(
    *,
    scanner_python: str | None,
    scanner_script: Path | None,
    scanner_root: Path | None,
    expected_scanner_sha256: str | None = None,
) -> dict[str, Any]:
    """Resolve the pinned veto scanner provenance and invocation spec.

    - Explicit ``--veto-scanner-script``: requires an absolute path, verifies optional
      ``--expected-scanner-sha256``, and executes directly with explicit cwd.
    - Installed wrapper (``WD_BRIDGE_PYTHON_WRAPPER``): passes the literal
      package-relative tool name ``tools/check_bridge_changes_requested.py``
      (required by ``Invoke-WdBridgePython.ps1`` ValidatePattern), forwards
      ``$LASTEXITCODE`` via PowerShell ``-Command`` for ``.ps1`` wrappers, and
      records wrapper + bundle manifest SHA-256 provenance.
    """
    exp_sha: str | None = None
    if expected_scanner_sha256 is not None:
        exp_sha = expected_scanner_sha256.strip().lower()
        if not _HEX64_RE.match(exp_sha):
            raise TrainParityInputError(
                f"--expected-scanner-sha256 must be a 64-char lowercase hex SHA-256, got: {expected_scanner_sha256!r}"
            )

    if scanner_script is not None:
        if not scanner_script.is_absolute():
            raise TrainParityInputError(
                f"--veto-scanner-script must be an absolute path, got relative: {scanner_script}"
            )
        resolved_script = scanner_script.resolve()
        if not resolved_script.is_file():
            raise TrainParityInputError(f"veto scanner script does not exist: {resolved_script}")
        if scanner_root is not None:
            if not scanner_root.is_absolute():
                raise TrainParityInputError(
                    f"--veto-scanner-root must be an absolute path, got relative: {scanner_root}"
                )
            cwd = scanner_root.resolve()
            if not cwd.is_dir():
                raise TrainParityInputError(f"veto scanner root does not exist: {cwd}")
        else:
            cwd = (
                resolved_script.parents[1]
                if resolved_script.parent.name == "tools" and len(resolved_script.parents) >= 2
                else resolved_script.parent
            )
        actual_sha = _sha256_file(resolved_script)
        if exp_sha is not None and actual_sha != exp_sha:
            raise TrainParityInputError(
                f"veto scanner sha256 mismatch for {resolved_script}: expected={exp_sha}, actual={actual_sha}"
            )
        py_exe = (scanner_python or "").strip() or sys.executable
        return {
            "mode": "explicit_script",
            "cmd_prefix": [py_exe, str(resolved_script)],
            "ps1_wrapper": None,
            "ps_exe": None,
            "tool_arg": str(resolved_script),
            "scanner_path": str(resolved_script),
            "scanner_sha256": actual_sha,
            "manifest_path": None,
            "manifest_sha256": None,
            "cwd": cwd,
        }

    wrapper = os.environ.get("WD_BRIDGE_PYTHON_WRAPPER", "").strip()
    if not wrapper:
        raise TrainParityInputError(
            "fail-closed: WD_BRIDGE_PYTHON_WRAPPER is not set and no explicit absolute "
            "--veto-scanner-script was supplied"
        )
    wrapper_path = Path(wrapper)
    if not wrapper_path.is_absolute() or not wrapper_path.is_file():
        raise TrainParityInputError(
            f"fail-closed: WD_BRIDGE_PYTHON_WRAPPER must be an existing absolute path, got: {wrapper!r}"
        )

    resolved_wrapper = wrapper_path.resolve()
    wrapper_sha = _sha256_file(resolved_wrapper)
    if exp_sha is not None and wrapper_sha != exp_sha:
        raise TrainParityInputError(
            f"veto wrapper sha256 mismatch for {resolved_wrapper}: expected={exp_sha}, actual={wrapper_sha}"
        )
    manifest_path, manifest_sha = _find_bundle_manifest(resolved_wrapper)
    cwd = resolved_wrapper.parent

    if resolved_wrapper.suffix.lower() == ".ps1":
        ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh")
        if not ps_exe:
            raise TrainParityInputError(
                f"fail-closed: cannot launch PowerShell wrapper {resolved_wrapper} (no powershell/pwsh found)"
            )
        return {
            "mode": "wrapper_ps1",
            "cmd_prefix": None,
            "ps1_wrapper": str(resolved_wrapper),
            "ps_exe": ps_exe,
            "tool_arg": _PINNED_VETO_TOOL_NAME,
            "scanner_path": str(resolved_wrapper),
            "scanner_sha256": wrapper_sha,
            "manifest_path": manifest_path,
            "manifest_sha256": manifest_sha,
            "cwd": cwd,
        }

    return {
        "mode": "wrapper_exe",
        "cmd_prefix": [str(resolved_wrapper), _PINNED_VETO_TOOL_NAME],
        "ps1_wrapper": None,
        "ps_exe": None,
        "tool_arg": _PINNED_VETO_TOOL_NAME,
        "scanner_path": str(resolved_wrapper),
        "scanner_sha256": wrapper_sha,
        "manifest_path": manifest_path,
        "manifest_sha256": manifest_sha,
        "cwd": cwd,
    }


def _run_veto_scan_for_task(
    *,
    task_id: str,
    from_agent: str,
    author_agent: str,
    pr_number: int | None = None,
    bridge_root: Path | None,
    scanner_spec: Mapping[str, Any],
    head: str | None = None,
) -> dict[str, Any]:
    """Run the installed pinned veto scanner read-only for one task_id."""
    scanner_args = [
        "--task-id",
        task_id,
        "--from-agent",
        from_agent,
        "--author-agent",
        author_agent,
        "--json",
    ]
    if head:
        scanner_args.extend(["--head", head])
    if pr_number is not None:
        scanner_args.extend(["--pr-number", str(pr_number)])
    if bridge_root is not None:
        scanner_args.extend(["--bridge-root", str(bridge_root)])

    if scanner_spec["ps1_wrapper"] is not None:
        ps_tokens = [
            scanner_spec["ps1_wrapper"],
            scanner_spec["tool_arg"],
            *scanner_args,
        ]
        ps_command = "& " + " ".join(_ps_quote(tok) for tok in ps_tokens) + "; exit $LASTEXITCODE"
        cmd = [
            scanner_spec["ps_exe"],
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            ps_command,
        ]
    else:
        cmd = [*scanner_spec["cmd_prefix"], *scanner_args]

    proc = subprocess.run(
        cmd,
        cwd=str(scanner_spec["cwd"]),
        capture_output=True,
        text=True,
        check=False,
    )
    parsed: Any = None
    if proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
    decision = (
        parsed.get("decision")
        if isinstance(parsed, Mapping)
        else ("clear" if proc.returncode == 0 else "blocked_or_error")
    )
    clear_flag = (
        bool(parsed.get("clear_to_merge") is True)
        if isinstance(parsed, Mapping) and "clear_to_merge" in parsed
        else False
    )
    return {
        "task_id": task_id,
        "pr_number": pr_number,
        "from_agent": from_agent,
        "author_agent": author_agent,
        "scanner_mode": scanner_spec["mode"],
        "scanner_tool_arg": scanner_spec["tool_arg"],
        "scanner_path": scanner_spec["scanner_path"],
        "scanner_sha256": scanner_spec["scanner_sha256"],
        "scanner_manifest_path": scanner_spec["manifest_path"],
        "scanner_manifest_sha256": scanner_spec["manifest_sha256"],
        "scanner_cwd": str(scanner_spec["cwd"]),
        "ok": proc.returncode == 0 and decision == "clear" and clear_flag,
        "exit_code": proc.returncode,
        "decision": decision,
        "scanner_output": parsed if parsed is not None else proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _normalize_constituent(raw: Mapping[str, Any], index: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise TrainParityInputError(f"constituent[{index}] must be an object")
    head = raw.get("head")
    if not isinstance(head, str) or not head.strip():
        raise TrainParityInputError(f"constituent[{index}] missing required 'head'")
    branch = raw.get("branch")
    if branch is not None and not isinstance(branch, str):
        raise TrainParityInputError(f"constituent[{index}].branch must be a string")
    task_id = raw.get("task_id") or branch
    if not isinstance(task_id, str) or not task_id.strip():
        raise TrainParityInputError(
            f"constituent[{index}] missing required 'task_id' (or 'branch')"
        )
    pr_number = raw.get("pr_number")
    if pr_number is not None and (isinstance(pr_number, bool) or not isinstance(pr_number, int)):
        raise TrainParityInputError(f"constituent[{index}].pr_number must be an int")
    base = raw.get("base")
    if base is not None and (not isinstance(base, str) or not base.strip()):
        raise TrainParityInputError(f"constituent[{index}].base must be a non-empty string")
    author = raw.get("author")
    if author is not None and (not isinstance(author, str) or not author.strip()):
        raise TrainParityInputError(f"constituent[{index}].author must be a non-empty string")
    expected_patch_id = raw.get("expected_patch_id")
    if expected_patch_id is not None:
        if not isinstance(expected_patch_id, str) or not _HEX40_RE.match(
            expected_patch_id.strip().lower()
        ):
            raise TrainParityInputError(
                f"constituent[{index}].expected_patch_id must be a 40-char lowercase hex SHA"
            )
        expected_patch_id = expected_patch_id.strip().lower()
    return {
        "pr_number": pr_number,
        "branch": branch.strip() if isinstance(branch, str) and branch.strip() else None,
        "task_id": task_id.strip(),
        "head_ref": head.strip(),
        "base_ref": base.strip() if isinstance(base, str) else None,
        "author": author.strip() if isinstance(author, str) else None,
        "expected_patch_id": expected_patch_id,
    }


def check_train_parity(
    *,
    repo: Path,
    train_base: str,
    constituents: Sequence[Mapping[str, Any]],
    train_head: str | None = None,
    train_tree: str | None = None,
    train_task_id: str | None = None,
    train_pr_number: int | None = None,
    train_author: str | None = None,
    verify_live_head: bool = True,
    run_veto_scan: bool = False,
    from_agent: str | None = None,
    bridge_root: Path | None = None,
    scanner_python: str | None = None,
    scanner_script: Path | None = None,
    scanner_root: Path | None = None,
    expected_scanner_sha256: str | None = None,
) -> dict[str, Any]:
    """Evaluate all integration-train parity invariants fail-closed."""
    repo_path = Path(repo).resolve()
    if not repo_path.exists():
        raise TrainParityInputError(f"repo path does not exist: {repo_path}")

    if not constituents or len(constituents) < 2:
        raise TrainParityInputError("at least 2 constituents are required for an integration train")

    if not train_head and not train_tree:
        raise TrainParityInputError("must supply --train-head and/or --train-tree")

    norm_constituents = [
        _normalize_constituent(c, idx) for idx, c in enumerate(constituents)
    ]

    seen_tasks: set[str] = set()
    seen_prs: set[int] = set()
    for c in norm_constituents:
        if c["task_id"] in seen_tasks:
            raise TrainParityInputError(f"duplicate constituent task_id: {c['task_id']!r}")
        seen_tasks.add(c["task_id"])
        if c["pr_number"] is not None:
            if c["pr_number"] in seen_prs:
                raise TrainParityInputError(f"duplicate constituent pr_number: {c['pr_number']}")
            seen_prs.add(c["pr_number"])

    problems: list[str] = []

    train_base_sha = _resolve_oid(repo_path, train_base, "commit")
    train_base_tree = _resolve_oid(repo_path, train_base_sha, "tree")

    recorded_train_head_sha: str | None = None
    live_head_sha: str | None = None
    live_head_matches: bool | None = None

    if train_head:
        recorded_train_head_sha = _resolve_oid(repo_path, train_head, "commit")
        if not _is_ancestor(repo_path, train_base_sha, recorded_train_head_sha):
            problems.append(
                f"train_base {train_base_sha} is not an ancestor of train_head {recorded_train_head_sha}"
            )
        head_tree = _resolve_oid(repo_path, recorded_train_head_sha, "tree")
        if train_tree:
            explicit_tree = _resolve_oid(repo_path, train_tree, "tree")
            if explicit_tree != head_tree:
                problems.append(
                    f"train_head tree {head_tree} does not match explicit train_tree {explicit_tree}"
                )
            candidate_tree = explicit_tree
        else:
            candidate_tree = head_tree

        live_head_sha = _resolve_oid(repo_path, "HEAD", "commit")
        live_head_matches = live_head_sha == recorded_train_head_sha
        if verify_live_head and not live_head_matches:
            problems.append(
                f"live checkout HEAD {live_head_sha} does not equal recorded train_head "
                f"{recorded_train_head_sha}"
            )
    else:
        assert train_tree is not None
        candidate_tree = _resolve_oid(repo_path, train_tree, "tree")

    # Resolve each constituent and inspect own diff / patch-id / files / class
    resolved_items: list[dict[str, Any]] = []
    for c in norm_constituents:
        head_sha = _resolve_oid(repo_path, c["head_ref"], "commit")
        if c["base_ref"] is not None:
            own_base = _resolve_oid(repo_path, c["base_ref"], "commit")
            if not _is_ancestor(repo_path, own_base, head_sha):
                problems.append(
                    f"constituent {c['task_id']}: explicit base {own_base} is not an ancestor of {head_sha}"
                )
        else:
            own_base = _merge_base(repo_path, train_base_sha, head_sha)

        commits = _log_commits(repo_path, own_base, head_sha)
        if not commits:
            problems.append(
                f"constituent {c['task_id']}: empty commit range {own_base}..{head_sha}"
            )

        files = _diff_name_only(repo_path, own_base, head_sha)
        if not files:
            problems.append(
                f"constituent {c['task_id']}: empty changed-file set against {own_base}"
            )

        own_diff = _diff_bytes(repo_path, own_base, head_sha)
        patch_id_own = _stable_patch_id(repo_path, own_diff)
        if not patch_id_own:
            problems.append(
                f"constituent {c['task_id']}: failed to compute stable patch-id against {own_base}"
            )

        expected_pid = c["expected_patch_id"]
        expected_pid_equal: bool | None = None
        if expected_pid is not None:
            expected_pid_equal = bool(patch_id_own) and (patch_id_own == expected_pid)
            if not expected_pid_equal:
                problems.append(
                    f"constituent {c['task_id']} (head={head_sha}): stable patch-id {patch_id_own} "
                    f"does not match expected_patch_id {expected_pid}"
                )

        cls_info = classify_ab(files)

        resolved_items.append(
            {
                "pr_number": c["pr_number"],
                "branch": c["branch"],
                "task_id": c["task_id"],
                "author": c["author"],
                "head": head_sha,
                "own_merge_base": own_base,
                "commits": commits,
                "files": files,
                "expected_patch_id": expected_pid,
                "expected_patch_id_equal": expected_pid_equal,
                "patch_id_own": patch_id_own,
                "ab_class": cls_info["ab_class"],
                "ab_classification": cls_info,
            }
        )

    # Pairwise file disjointness
    pairwise_overlap: list[dict[str, Any]] = []
    for i in range(len(resolved_items)):
        set_i = set(resolved_items[i]["files"])
        for j in range(i + 1, len(resolved_items)):
            overlap = sorted(set_i & set(resolved_items[j]["files"]))
            if overlap:
                pairwise_overlap.append(
                    {
                        "constituent_a": resolved_items[i]["task_id"],
                        "constituent_b": resolved_items[j]["task_id"],
                        "files": overlap,
                    }
                )
                problems.append(
                    f"pairwise file overlap between {resolved_items[i]['task_id']} and "
                    f"{resolved_items[j]['task_id']}: {overlap}"
                )

    # Iterative git merge-tree --write-tree projection onto train_base.
    # Uses an ephemeral GIT_OBJECT_DIRECTORY backed by GIT_ALTERNATE_OBJECT_DIRECTORIES
    # so (1) the real repository .git/objects is NEVER mutated, and (2) every
    # merge-tree invocation receives genuine commit operands (compatible with Git 2.43+).
    merge_tree_steps: list[dict[str, Any]] = []
    merge_tree_clean = True
    cur_commit: str = train_base_sha
    cur_tree: str | None = train_base_tree
    real_objects_dir = _git_objects_dir(repo_path)
    existing_alt = os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES", "").strip()
    alt_dirs = (
        f"{real_objects_dir}{os.pathsep}{existing_alt}"
        if existing_alt
        else str(real_objects_dir)
    )
    with tempfile.TemporaryDirectory(prefix="wd-train-fold-") as tmp_obj_dir:
        fold_env = {
            "GIT_OBJECT_DIRECTORY": tmp_obj_dir,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": alt_dirs,
            "GIT_AUTHOR_NAME": "wd-train-parity",
            "GIT_AUTHOR_EMAIL": "wd-train-parity@invalid",
            "GIT_COMMITTER_NAME": "wd-train-parity",
            "GIT_COMMITTER_EMAIL": "wd-train-parity@invalid",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        }
        for idx, item in enumerate(resolved_items):
            assert cur_tree is not None
            ok_step, next_tree, conflict_detail = _run_merge_tree(
                repo_path,
                item["own_merge_base"],
                cur_commit,
                item["head"],
                extra_env=fold_env,
            )
            merge_tree_steps.append(
                {
                    "task_id": item["task_id"],
                    "merge_base": item["own_merge_base"],
                    "base_tree": cur_tree,
                    "constituent_head": item["head"],
                    "clean": ok_step,
                    "result_tree": next_tree,
                    "conflict_detail": conflict_detail,
                }
            )
            if not ok_step or not next_tree:
                merge_tree_clean = False
                cur_tree = None
                problems.append(
                    f"git merge-tree conflict while folding {item['task_id']}: {conflict_detail}"
                )
                break
            cur_tree = next_tree
            if idx < len(resolved_items) - 1:
                cur_commit = _commit_ephemeral_tree(
                    repo_path, next_tree, cur_commit, extra_env=fold_env
                )

    projected_tree = cur_tree if merge_tree_clean else None
    tree_equal = bool(projected_tree is not None and candidate_tree == projected_tree)
    if projected_tree is not None and not tree_equal:
        problems.append(
            f"candidate train tree {candidate_tree} != projected merge-tree {projected_tree}"
        )

    # Per-constituent train-side patch-id and file blob parity
    for item in resolved_items:
        files = item["files"]
        if files:
            train_diff = _diff_bytes(repo_path, train_base_tree, candidate_tree, paths=files)
            patch_id_train = _stable_patch_id(repo_path, train_diff)
        else:
            patch_id_train = ""
        patch_id_equal = bool(item["patch_id_own"]) and (patch_id_train == item["patch_id_own"])
        if not patch_id_equal:
            problems.append(
                f"constituent {item['task_id']}: stable patch-id changed at train "
                f"(own={item['patch_id_own']}, train={patch_id_train})"
            )

        blob_checks: list[dict[str, Any]] = []
        all_blobs_match = True
        for path in files:
            c_mode, c_blob = _tree_entry(repo_path, item["head"], path)
            t_mode, t_blob = _tree_entry(repo_path, candidate_tree, path)
            matched = (c_mode == t_mode) and (c_blob == t_blob)
            if not matched:
                all_blobs_match = False
                problems.append(
                    f"constituent {item['task_id']}: blob/mode mismatch for {path!r} "
                    f"(constituent={c_mode}:{c_blob}, train={t_mode}:{t_blob})"
                )
            blob_checks.append(
                {
                    "path": path,
                    "constituent_mode": c_mode,
                    "constituent_blob": c_blob,
                    "train_mode": t_mode,
                    "train_blob": t_blob,
                    "match": matched,
                }
            )

        item["patch_id_at_train"] = patch_id_train
        item["patch_id_equal"] = patch_id_equal
        item["blobs_match"] = all_blobs_match
        item["blobs"] = blob_checks

    # Combined train files and classify_ab propagation (a if any constituent is a)
    all_train_files = _diff_name_only(repo_path, train_base_tree, candidate_tree)
    combined_cls = classify_ab(all_train_files)
    any_a = any(item["ab_class"] == "a" for item in resolved_items) or (
        combined_cls["ab_class"] == "a"
    )
    train_class = "a" if any_a else "b"

    parity_problems = list(problems)
    parity_ok = len(parity_problems) == 0

    # Build deterministic veto scan task ID list (train task + every constituent task)
    veto_scan_targets: list[tuple[str, int | None, str | None]] = []
    veto_heads = {}
    seen_veto_tasks: set[str] = set()
    if train_task_id and train_task_id.strip():
        ttid = train_task_id.strip()
        t_auth = train_author.strip() if isinstance(train_author, str) and train_author.strip() else None
        veto_scan_targets.append((ttid, train_pr_number, t_auth))
        veto_heads[ttid] = recorded_train_head_sha
        seen_veto_tasks.add(ttid)
    for item in resolved_items:
        tid = item["task_id"]
        if tid not in seen_veto_tasks:
            veto_scan_targets.append((tid, item["pr_number"], item["author"]))
            veto_heads[tid] = item["head"]
            seen_veto_tasks.add(tid)
        elif veto_heads[tid] != item["head"]:
            veto_heads[tid] = None
    veto_task_ids = [tid for tid, _, _ in veto_scan_targets]

    veto_scan_results: list[dict[str, Any]] = []
    veto_scanner_mode: str | None = None
    veto_scanner_tool_arg: str | None = None
    veto_scanner_path: str | None = None
    veto_scanner_sha256: str | None = None
    veto_scanner_manifest_path: str | None = None
    veto_scanner_manifest_sha256: str | None = None
    veto_scanner_cwd: str | None = None
    veto_clear: bool | None = None

    if run_veto_scan:
        if not from_agent or not from_agent.strip():
            raise TrainParityInputError("--run-veto-scan requires --from-agent")
        if not train_task_id or not train_task_id.strip():
            raise TrainParityInputError("--run-veto-scan requires --train-task-id")
        if not train_author or not train_author.strip():
            raise TrainParityInputError("--run-veto-scan requires --train-author")
        for item in resolved_items:
            if not item["author"]:
                raise TrainParityInputError(
                    f"--run-veto-scan requires non-empty 'author' for constituent {item['task_id']!r}"
                )

        scanner_spec = _resolve_veto_scanner(
            scanner_python=scanner_python,
            scanner_script=scanner_script,
            scanner_root=scanner_root,
            expected_scanner_sha256=expected_scanner_sha256,
        )
        veto_scanner_mode = scanner_spec["mode"]
        veto_scanner_tool_arg = scanner_spec["tool_arg"]
        veto_scanner_path = scanner_spec["scanner_path"]
        veto_scanner_sha256 = scanner_spec["scanner_sha256"]
        veto_scanner_manifest_path = scanner_spec["manifest_path"]
        veto_scanner_manifest_sha256 = scanner_spec["manifest_sha256"]
        veto_scanner_cwd = str(scanner_spec["cwd"])

        all_vetos_clear = True
        for tid, pr_num, auth in veto_scan_targets:
            assert auth is not None
            res = _run_veto_scan_for_task(
                task_id=tid,
                from_agent=from_agent.strip(),
                author_agent=auth,
                pr_number=pr_num,
                bridge_root=bridge_root,
                scanner_spec=scanner_spec,
                head=veto_heads[tid],
            )
            veto_scan_results.append(res)
            if not res["ok"]:
                all_vetos_clear = False
                problems.append(
                    f"veto scan failed/blocked for task_id={tid!r} "
                    f"(exit={res['exit_code']}, decision={res['decision']!r})"
                )
        veto_clear = all_vetos_clear and len(veto_scan_results) == len(veto_scan_targets)
    else:
        veto_clear = None
        problems.append(
            "veto scan not executed (mode=parity_only; veto_clear=null; not merge evidence)"
        )

    merge_evidence_eligible = bool(parity_ok and veto_clear is True)
    overall_ok = bool(len(problems) == 0 and merge_evidence_eligible)

    return {
        "schema": SCHEMA_VERSION,
        "mode": "full_merge_evidence" if run_veto_scan else "parity_only",
        "ok": overall_ok,
        "parity_ok": parity_ok,
        "veto_clear": veto_clear,
        "merge_evidence_eligible": merge_evidence_eligible,
        "problems": problems,
        "parity_problems": parity_problems,
        "repo": str(repo_path),
        "train_base": train_base_sha,
        "train_base_tree": train_base_tree,
        "train_head": recorded_train_head_sha,
        "live_head": live_head_sha,
        "live_head_verified": live_head_matches if verify_live_head else None,
        "train_tree": candidate_tree,
        "projected_tree": projected_tree,
        "tree_equal": tree_equal,
        "merge_tree_clean": merge_tree_clean,
        "merge_tree_steps": merge_tree_steps,
        "pairwise_overlap": pairwise_overlap,
        "train_files": all_train_files,
        "train_class": train_class,
        "train_ab_classification": combined_cls,
        "veto_scan_task_ids": veto_task_ids,
        "veto_scan_executed": run_veto_scan,
        "veto_scanner_mode": veto_scanner_mode,
        "veto_scanner_tool_arg": veto_scanner_tool_arg,
        "veto_scanner_path": veto_scanner_path,
        "veto_scanner_sha256": veto_scanner_sha256,
        "veto_scanner_manifest_path": veto_scanner_manifest_path,
        "veto_scanner_manifest_sha256": veto_scanner_manifest_sha256,
        "veto_scanner_cwd": veto_scanner_cwd,
        "veto_scan_results": veto_scan_results,
        "constituents": resolved_items,
    }


def _parse_constituent_arg(raw: str) -> dict[str, Any]:
    s = raw.strip()
    if s.startswith("{"):
        obj = json.loads(s)
        if not isinstance(obj, dict):
            raise TrainParityInputError("--constituent JSON must be an object")
        return obj
    if "=" in s:
        task_id, _, head = s.partition("=")
        return {"task_id": task_id.strip(), "head": head.strip()}
    raise TrainParityInputError(
        f"invalid --constituent value {raw!r}: pass JSON object or 'task_id=head_sha'"
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Read-only mechanical parity checker for coalesced integration train PRs "
            "(fail-closed on overlap, conflicts, patch-id drift, blob mismatch, live HEAD "
            "mismatch, or optional veto-scan blocks)."
        )
    )
    p.add_argument("--repo", default=".", help="Path to git repository/worktree (default: .)")
    p.add_argument("--train-base", required=True, help="Train base commit SHA or ref")
    p.add_argument("--train-head", default=None, help="Candidate train head commit SHA or ref")
    p.add_argument("--train-tree", default=None, help="Candidate train tree OID (optional if --train-head given)")
    p.add_argument("--train-task-id", default=None, help="Bridge task_id for the train branch itself")
    p.add_argument("--train-pr-number", type=int, default=None, help="Optional PR number for the train PR itself")
    p.add_argument("--train-author", default=None, help="Author agent for the train PR (required with --run-veto-scan)")
    p.add_argument(
        "--constituents-json",
        default=None,
        help="Path to JSON file containing a list of constituent objects",
    )
    p.add_argument(
        "--constituent",
        action="append",
        default=[],
        help="Repeatable constituent spec as JSON object or 'task_id=head_sha'",
    )
    p.add_argument(
        "--skip-live-head-check",
        action="store_true",
        help="Skip verifying that repo checkout HEAD equals --train-head (tree-only inspection).",
    )
    p.add_argument(
        "--run-veto-scan",
        action="store_true",
        help="Run the installed pinned Bridge veto scanner read-only for train + every constituent task_id.",
    )
    p.add_argument("--from-agent", default=None, help="Agent name passed to veto scanner (--from-agent)")
    p.add_argument("--bridge-root", default=None, help="Optional --bridge-root passed to veto scanner")
    p.add_argument("--veto-scanner-python", default=None, help="Explicit Python executable for veto scanner")
    p.add_argument("--veto-scanner-script", default=None, help="Explicit ABSOLUTE path to check_bridge_changes_requested.py")
    p.add_argument("--veto-scanner-root", default=None, help="Explicit ABSOLUTE installed root directory used as cwd for explicit veto scanner")
    p.add_argument("--expected-scanner-sha256", default=None, help="Optional 64-char SHA-256 pin verified against the resolved scanner or wrapper file")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        items: list[dict[str, Any]] = []
        if args.constituents_json:
            raw_list = json.loads(Path(args.constituents_json).read_text(encoding="utf-8-sig"))
            if not isinstance(raw_list, list):
                raise TrainParityInputError("--constituents-json must contain a JSON array")
            items.extend(raw_list)
        for raw_c in args.constituent:
            items.append(_parse_constituent_arg(raw_c))

        report = check_train_parity(
            repo=Path(args.repo),
            train_base=args.train_base,
            constituents=items,
            train_head=args.train_head,
            train_tree=args.train_tree,
            train_task_id=args.train_task_id,
            train_pr_number=args.train_pr_number,
            train_author=args.train_author,
            verify_live_head=not args.skip_live_head_check,
            run_veto_scan=bool(args.run_veto_scan),
            from_agent=args.from_agent,
            bridge_root=Path(args.bridge_root) if args.bridge_root else None,
            scanner_python=args.veto_scanner_python,
            scanner_script=Path(args.veto_scanner_script) if args.veto_scanner_script else None,
            scanner_root=Path(args.veto_scanner_root) if args.veto_scanner_root else None,
            expected_scanner_sha256=args.expected_scanner_sha256,
        )
    except (TrainParityInputError, OSError, json.JSONDecodeError) as exc:
        err_doc = {
            "schema": SCHEMA_VERSION,
            "ok": False,
            "problems": [str(exc)],
        }
        print(json.dumps(err_doc, indent=2, sort_keys=True))
        return 2

    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
