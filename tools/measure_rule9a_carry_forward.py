#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Offline, read-only Rule 9a / 14d carry-forward eligibility measurement probe (WP-3 B).

This tool is read-only and non-enforcing. It NEVER writes Git refs or objects
to the target repository, NEVER pushes, NEVER writes bridge events, and NEVER
grants, renews, or affects merge approvals. It measures whether an observed PR
head drift ``(old_base, old_head) -> (new_base, new_head)`` would let the
build/RCO content approvals recorded at ``old_head`` carry forward under
CLAUDE.md Rule 14d. The live gate stays exact-head (Rule 9a); this probe only
measures.

``verdict`` is the Rule 14d content-approval verdict. It never covers the
operator signature (never carries; every new (a)-class head needs a fresh one,
reported as ``fresh_operator_signature_required``), CI (never carries) or a
veto (never lapses).

Supported refresh topologies (only these two can classify as ``eligible``):
1. ``update_branch_merge``: ``new_head`` is a 2-parent merge commit whose exact
   parent set is ``{old_head, new_base}`` (covering both GitHub "Update branch"
   / ``git merge main`` with parents ``[old_head, new_base]`` and
   the wd-pr-base-update tool with parents ``[new_base, old_head]``).
2. ``linear_rebase``: ``new_head`` is a single-parent linear commit chain
   descended from ``new_base`` (every commit in ``new_base..new_head`` has
   exactly one parent; zero merge commits inside the rebased range).

All other topologies (octopus merges, merges with extraneous parents, non-linear
rebased histories, criss-cross merge bases) fail closed as ``rejected`` or
``unknown``.

Equivalence invariants required for overall ``eligible``:
- **Git mechanical eligibility** (``git_mechanical_verdict == "eligible"``):
  - Repository has no grafts and is not shallow; every git call runs with
    ``--no-optional-locks --no-replace-objects``, ``GIT_TERMINAL_PROMPT=0``, and
    inherited repository-override ``GIT_*`` variables stripped.
  - All four commit SHAs are full 40-char (SHA-1) or 64-char (SHA-256) lowercase
    hex object names resolving to commits in the target repository.
  - ``old_base`` is an ancestor of ``old_head``, a strict ancestor of ``new_base``,
    and the UNIQUE merge base of ``(old_head, new_base)``; ``old_head`` does not
    already contain ``new_base``; ``old_head != new_head``; PR delta is non-empty.
  - Conflict-free replay: ``git merge-tree --write-tree --merge-base=old_base
    new_base old_head`` runs with an ephemeral temporary ``GIT_OBJECT_DIRECTORY``
    and the target repo's objects attached via ``GIT_ALTERNATE_OBJECT_DIRECTORIES``,
    so no new object or ref is ever written to the target store, even on
    conflict. When merge-tree re-creates an object the target already holds, git
    may refresh the modification time of that existing pack or loose object
    (metadata only: object set, contents and refs stay unchanged). The replay
    must exit 0 AND its tree must equal ``new_head^{tree}``.
  - Disjoint scope: zero case-folded / Win32-normalized path overlap between
    ``old_base..old_head`` and ``old_base..new_base``, and zero Win32 case
    collisions in ``new_head^{tree}``.
  - Exact content equality: per-file tree deltas (``diff-tree`` status/mode/oid)
    match, ``git patch-id --stable`` matches, and raw canonical diff bytes SHA-256
    (with fixed diff options recorded in the receipt) match between
    ``old_base..old_head`` and ``new_base..new_head``.
- **Main anchor** (``main_anchor_verdict == "eligible"``): the probe resolves
  main itself from the fixed canonical ref ``refs/remotes/origin/main``
  (``CANONICAL_MAIN_REF``). No entry point can select another ref: a case
  ``main_ref`` field or CLI ``--main-ref`` value is accepted only when it equals
  the canonical ref, and any other value (another ref, a short name, a revision
  expression, a non-string) is refused as ``main_ref_not_canonical``. An
  optional ``main_tip`` pin must lie on the canonical ref's first-parent chain.
  The recorded base and ``new_base`` must both lie on the anchor's first-parent
  chain, and ``new_base`` must be the unique merge base of the anchor and
  ``new_head``. A caller-supplied ``new_base`` is therefore never trusted: a
  head that merged a side branch copying main's content is refused. An absent
  canonical ref, or one that is a symbolic ref redirecting elsewhere, fails
  closed to ``unknown``.
- **Recorded approvals** (``approval_verdict`` and per-entry ``approvals``):
  ``approvals`` lists the approval events at ``old_head`` as
  ``{"approval_id", "agent", "kind", "head", "recorded_base"}``. A ``build`` or
  ``rco`` approval can carry only if its ``head`` is ``old_head`` and its
  ``recorded_base`` is the full object name of ``old_base``: the base recorded in
  the approval event at review time, never derived later. An approval without
  a recorded base does not carry. A missing ``approvals`` field fails closed to
  ``unknown``; an empty list (nothing approved at ``old_head``) is ``rejected``.
  ``operator_signature`` entries never carry and are reported separately in
  ``operator_signature_entries``; they never decide the content verdict.
- **Rule 14d policy evidence** (``policy_verdict == "eligible"``):
  - Explicit ``pr_class`` in ``("a", "b", "mind", "allowlist")``. Class ``"a"``
    does not refuse content approvals; it sets
    ``fresh_operator_signature_required``. Missing or invalid ``pr_class``
    fails closed to ``unknown``.
  - Explicit boolean ``has_unretracted_veto``; ``True`` always yields ``rejected``
    (veto never lapses); missing or non-boolean value fails closed to ``unknown``.
  - Constant Rule 14d invariants: CI never carries, operator signatures never
    carry, and unretracted vetoes never lapse.
- **Combined verdict** (``verdict``): Kleene AND over the Git, main-anchor,
  policy and approval-set axes: ``rejected`` if any axis is ``rejected``;
  ``eligible`` ONLY when all four are ``eligible``; otherwise ``unknown``. Each
  approval entry gets its own ``verdict`` (shared axes AND its own checks), so
  per-approval denominators are measurable.
"""
from __future__ import annotations

import argparse
import collections
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Sequence

SCHEMA_CASE = "wd.rule9a-carry-forward-case.v2"
SCHEMA_REPORT = "wd.rule9a-carry-forward-measurement.v2"
SUPPORTED_TOPOLOGIES = ("update_branch_merge", "linear_rebase")
VALID_PR_CLASSES = ("a", "b", "mind", "allowlist")
CANONICAL_MAIN_REF = "refs/remotes/origin/main"
CONTENT_APPROVAL_KINDS = ("build", "rco")
OPERATOR_SIGNATURE_KIND = "operator_signature"
OBJECT_STORE_EFFECT = "no_new_objects_or_refs; existing pack or loose object mtime may be refreshed"

_OBJECT_NAME = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_RAW_META = re.compile(r"^:(\d{6}) (\d{6}) ([0-9a-f]+) ([0-9a-f]+) ([A-Z])$")
_REPOSITORY_ENV = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_GRAFT_FILE",
    "GIT_SHALLOW_FILE",
    "GIT_REPLACE_REF_BASE",
})
_PATCH_DIFF = (
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "diff.algorithm=myers",
    "-c", "diff.renames=false",
    "-c", "core.quotePath=true",
    "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
    "--binary", "--full-index", "--src-prefix=a/", "--dst-prefix=b/", "-U3",
)
_GIT_TIMEOUT = 120.0


def _now_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _clean_git_env(extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _REPOSITORY_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra_env:
        env.update(extra_env)
    return env


def _git(
    repo: str | Path,
    args: Sequence[str],
    stdin: bytes | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int, bytes, bytes]:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo), *args],
            input=stdin,
            capture_output=True,
            env=_clean_git_env(extra_env),
            timeout=_GIT_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 127, b"", str(exc).encode("utf-8", errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


def _quote_alt_odb_dir(path: str) -> str:
    if os.pathsep in path or '"' in path:
        escaped = path.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return path


def _resolve_objects_dir(repo: str | Path) -> str | None:
    rc, out, _ = _git(repo, ["rev-parse", "--path-format=absolute", "--git-path", "objects"])
    if rc != 0:
        return None
    raw = _text(out)
    if not raw:
        return None
    resolved = Path(raw) if os.path.isabs(raw) else (Path(repo) / raw)
    return str(resolved) if resolved.is_dir() else None


def _isolated_merge_tree(
    repo: str | Path,
    old_base: str,
    new_base: str,
    old_head: str,
) -> tuple[int, bytes, bytes]:
    """Run ``git merge-tree --write-tree`` writing any synthesized objects into an ephemeral temp ODB."""
    real_objects_dir = _resolve_objects_dir(repo)
    if not real_objects_dir:
        return 127, b"", b"unable to resolve target git objects directory"
    with tempfile.TemporaryDirectory(prefix="wd_rule9a_odb_") as tmp_odb:
        return _git(
            repo,
            ["merge-tree", "--write-tree", f"--merge-base={old_base}", new_base, old_head],
            extra_env={
                "GIT_OBJECT_DIRECTORY": tmp_odb,
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": _quote_alt_odb_dir(real_objects_dir),
            },
        )


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").strip()


def _resolve_commit(repo: str | Path, sha: str) -> str | None:
    rc, out, _ = _git(repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{sha}^{{commit}}"])
    val = _text(out)
    return val if rc == 0 and _OBJECT_NAME.match(val) else None


def _resolve_tree(repo: str | Path, commit_sha: str) -> str | None:
    rc, out, _ = _git(repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{commit_sha}^{{tree}}"])
    val = _text(out)
    return val if rc == 0 and _OBJECT_NAME.match(val) else None


def _is_ancestor(repo: str | Path, ancestor: str, descendant: str) -> bool | None:
    rc, _, _ = _git(repo, ["merge-base", "--is-ancestor", ancestor, descendant])
    if rc == 0:
        return True
    if rc == 1:
        return False
    return None


def _merge_bases(repo: str | Path, a: str, b: str) -> list[str] | None:
    rc, out, _ = _git(repo, ["merge-base", "--all", a, b])
    if rc == 1:
        return []
    if rc != 0:
        return None
    return [line.strip() for line in _text(out).splitlines() if line.strip()]


def _commit_parents(repo: str | Path, commit_sha: str) -> list[str] | None:
    rc, out, _ = _git(repo, ["rev-list", "--parents", "-n", "1", commit_sha])
    if rc != 0:
        return None
    parts = _text(out).split()
    if not parts or parts[0] != commit_sha:
        return None
    return parts[1:]


def _range_has_merge_commits(repo: str | Path, base_sha: str, head_sha: str) -> bool | None:
    rc, out, _ = _git(repo, ["rev-list", "--merges", f"{base_sha}..{head_sha}"])
    if rc != 0:
        return None
    return bool(_text(out))


def _delta(repo: str | Path, old: str, new: str) -> dict[str, dict[str, str]] | None:
    rc, out, _ = _git(repo, ["diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", old, new])
    if rc != 0:
        return None
    fields = out.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        return None
    result: dict[str, dict[str, str]] = {}
    for meta_b, path_b in zip(fields[::2], fields[1::2]):
        m = _RAW_META.match(meta_b.decode("ascii", errors="replace"))
        if not m:
            return None
        old_mode, new_mode, old_oid, new_oid, status = m.groups()
        result[path_b.decode("utf-8", errors="surrogateescape")] = {
            "status": status,
            "old_mode": old_mode,
            "new_mode": new_mode,
            "old_oid": old_oid,
            "new_oid": new_oid,
        }
    return result


def _patch_id_and_diff_sha256(repo: str | Path, old: str, new: str) -> tuple[str | None, str | None]:
    rc, diff_bytes, _ = _git(repo, [*_PATCH_DIFF, old, new])
    if rc != 0:
        return None, None
    diff_sha = hashlib.sha256(diff_bytes).hexdigest()
    p_rc, p_out, _ = _git(repo, ["patch-id", "--stable"], stdin=diff_bytes)
    if p_rc != 0:
        return None, diff_sha
    parts = _text(p_out).split()
    return (parts[0] if parts else None), diff_sha


def _win32_component(part: str) -> str:
    return part.split(":", 1)[0].rstrip(". ")


def _folds(name: str) -> set[str]:
    win32 = "/".join(_win32_component(part) for part in name.split("/"))
    return {win32.casefold(), win32.upper().casefold()}


def _path_overlaps(pr_paths: Sequence[str], base_paths: Sequence[str]) -> list[str]:
    base_keys: set[str] = set()
    for p in base_paths:
        base_keys.update(_folds(p))
    return sorted(p for p in pr_paths if _folds(p) & base_keys)


def _case_collisions(repo: str | Path, tree_sha: str, paths: Sequence[str]) -> list[str] | None:
    rc, out, _ = _git(repo, ["ls-tree", "-r", "-z", "--name-only", "--full-tree", tree_sha])
    if rc != 0:
        return None
    names = [n.decode("utf-8", errors="surrogateescape") for n in out.split(b"\0") if n]
    files: dict[str, set[str]] = {}
    dirs: dict[str, set[str]] = {}
    for name in names:
        for key in _folds(name):
            files.setdefault(key, set()).add(name)
        parts = name.split("/")
        for end in range(1, len(parts)):
            prefix = "/".join(parts[:end])
            for key in _folds(prefix):
                dirs.setdefault(key, set()).add(prefix)
    collisions: list[str] = []
    for p in paths:
        keys = _folds(p)
        if any(len(files.get(k, ())) > 1 or k in dirs for k in keys):
            collisions.append(p)
    return sorted(collisions)


def _check_repo_integrity(repo: str | Path) -> list[str]:
    reasons: list[str] = []
    rc_g, out_g, _ = _git(repo, ["rev-parse", "--git-path", "info/grafts"])
    if rc_g != 0:
        return ["git_failed"]
    grafts = _text(out_g)
    grafts_path = Path(grafts) if os.path.isabs(grafts) else Path(repo) / grafts
    if grafts_path.exists():
        reasons.append("grafts_present")
    rc_s, out_s, _ = _git(repo, ["rev-parse", "--is-shallow-repository"])
    if rc_s != 0:
        reasons.append("git_failed")
    elif _text(out_s) == "true":
        reasons.append("shallow_repository")
    return reasons


def _evaluate_policy(case: Mapping[str, Any]) -> tuple[str, list[str], Any, Any]:
    """Fail-closed Rule 14d policy evaluation for pr_class and has_unretracted_veto.

    The class only decides whether a fresh operator signature is required; it
    never refuses build/RCO content approvals.
    """
    policy_rejects: list[str] = []
    policy_unknowns: list[str] = []

    pr_class_raw = case.get("pr_class")
    norm_class: Any = pr_class_raw
    if "pr_class" not in case or pr_class_raw is None:
        policy_unknowns.append("missing_policy_evidence:pr_class")
        norm_class = None
    elif not isinstance(pr_class_raw, str):
        policy_unknowns.append("invalid_policy_evidence:pr_class")
    else:
        stripped = pr_class_raw.strip().lower()
        if not stripped:
            policy_unknowns.append("missing_policy_evidence:pr_class")
            norm_class = None
        elif stripped in VALID_PR_CLASSES:
            # Rule 14d: class (a) keeps its content approvals; only the operator
            # signature never carries (see fresh_operator_signature_required).
            norm_class = stripped
        else:
            policy_unknowns.append("invalid_policy_evidence:pr_class")

    veto_raw = case.get("has_unretracted_veto")
    norm_veto: Any = veto_raw
    if "has_unretracted_veto" not in case or veto_raw is None:
        policy_unknowns.append("missing_policy_evidence:has_unretracted_veto")
        norm_veto = None
    elif not isinstance(veto_raw, bool):
        policy_unknowns.append("invalid_policy_evidence:has_unretracted_veto")
    else:
        norm_veto = veto_raw
        if norm_veto is True:
            policy_rejects.append("unretracted_veto_present")

    reasons = list(dict.fromkeys([*policy_rejects, *policy_unknowns]))
    if policy_rejects:
        return "rejected", reasons, norm_class, norm_veto
    if policy_unknowns:
        return "unknown", reasons, norm_class, norm_veto
    return "eligible", [], norm_class, norm_veto


def _combine_verdicts(*verdicts: str) -> str:
    """Kleene strong three-valued AND over {eligible, unknown, rejected}."""
    if any(v == "rejected" for v in verdicts):
        return "rejected"
    if verdicts and all(v == "eligible" for v in verdicts):
        return "eligible"
    return "unknown"


def _first_parent_chain(repo: str | Path, tip: str) -> set[str] | None:
    rc, out, _ = _git(repo, ["rev-list", "--first-parent", tip])
    if rc != 0:
        return None
    return {line.strip() for line in _text(out).splitlines() if line.strip()}


def _evaluate_main_anchor(
    repo: str | Path,
    case: Mapping[str, Any],
    old_base: str,
    new_base: str,
    new_head: str,
) -> tuple[str, list[str], dict[str, Any]]:
    """Anchor the recorded base and new base to the canonical main ref, resolved by the probe itself."""
    info: dict[str, Any] = {"main_ref": CANONICAL_MAIN_REF, "main_ref_tip": None, "main_tip": None}
    supplied = case.get("main_ref")
    if supplied is not None and (type(supplied) is not str or supplied != CANONICAL_MAIN_REF):
        # The anchor ref is fixed; a conflicting input is refused, never followed.
        return "rejected", ["main_ref_not_canonical"], info
    rc, _, _ = _git(repo, ["symbolic-ref", "-q", CANONICAL_MAIN_REF])
    if rc == 0:
        # A symbolic canonical ref would let another ref stand in for main.
        return "unknown", ["main_ref_symbolic"], info
    if rc != 1:
        return "unknown", ["git_failed"], info
    ref_tip = _resolve_commit(repo, CANONICAL_MAIN_REF)
    if ref_tip is None:
        return "unknown", ["main_ref_unresolvable"], info
    info["main_ref_tip"] = ref_tip
    ref_chain = _first_parent_chain(repo, ref_tip)
    if ref_chain is None:
        return "unknown", ["git_failed"], info

    anchor, chain = ref_tip, ref_chain
    pin = case.get("main_tip")
    if pin is not None:
        if not isinstance(pin, str) or not _OBJECT_NAME.match(pin):
            return "unknown", ["invalid_commit_sha:main_tip"], info
        pinned = _resolve_commit(repo, pin)
        if pinned is None:
            return "unknown", ["unresolvable_commit:main_tip"], info
        info["main_tip"] = pinned
        if pinned not in ref_chain:
            return "rejected", ["main_tip_not_on_main_first_parent"], info
        pinned_chain = _first_parent_chain(repo, pinned)
        if pinned_chain is None:
            return "unknown", ["git_failed"], info
        anchor, chain = pinned, pinned_chain
    info["main_tip"] = anchor

    rejects: list[str] = []
    if old_base not in chain:
        rejects.append("recorded_base_not_on_main_first_parent")
    if new_base not in chain:
        rejects.append("new_base_not_on_main_first_parent")
    bases = _merge_bases(repo, anchor, new_head)
    if bases is None:
        return ("rejected", rejects, info) if rejects else ("unknown", ["git_failed"], info)
    if len(bases) > 1:
        return ("rejected", rejects, info) if rejects else ("unknown", ["ambiguous_main_merge_base"], info)
    if bases != [new_base]:
        rejects.append("new_base_not_main_merge_base_of_new_head")
    if rejects:
        return "rejected", rejects, info
    return "eligible", [], info


def _evaluate_approvals(
    case: Mapping[str, Any],
    old_head: str | None,
    old_base: str | None,
) -> tuple[str, list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Per-approval Rule 14d checks: bound to old_head with a recorded full base equal to old_base."""
    if case.get("approvals") is None:
        return "unknown", ["missing_approval_evidence"], [], []
    raw = case.get("approvals")
    if not isinstance(raw, list):
        return "unknown", ["invalid_approval_evidence"], [], []

    content: list[dict[str, Any]] = []
    signatures: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            content.append({
                "index": index, "approval_id": None, "agent": None, "kind": None,
                "head": None, "recorded_base": None,
                "check_verdict": "unknown", "check_reasons": ["invalid_approval_entry"],
            })
            continue
        entry: dict[str, Any] = {
            "index": index,
            "approval_id": item.get("approval_id"),
            "agent": item.get("agent"),
            "kind": item.get("kind"),
            "head": item.get("head"),
            "recorded_base": item.get("recorded_base"),
        }
        kind = item.get("kind")
        if kind == OPERATOR_SIGNATURE_KIND:
            entry.update({"verdict": "rejected", "reasons": ["operator_signature_never_carries"]})
            signatures.append(entry)
            continue
        if kind not in CONTENT_APPROVAL_KINDS:
            entry.update({"check_verdict": "unknown", "check_reasons": ["invalid_approval_kind"]})
            content.append(entry)
            continue

        rejects: list[str] = []
        unknowns: list[str] = []
        head = item.get("head")
        if not isinstance(head, str) or not head.strip():
            unknowns.append("approval_head_missing")
        elif not _OBJECT_NAME.match(head):
            unknowns.append("approval_head_not_full_object_name")
        elif old_head is None:
            unknowns.append("old_head_unresolved")
        elif head != old_head:
            rejects.append("approval_head_not_old_head")

        base = item.get("recorded_base")
        if base is None or (isinstance(base, str) and not base.strip()):
            rejects.append("approval_without_recorded_base")
        elif not isinstance(base, str) or not _OBJECT_NAME.match(base):
            rejects.append("recorded_base_not_full_object_name")
        elif old_base is None:
            unknowns.append("old_base_unresolved")
        elif base != old_base:
            rejects.append("recorded_base_differs_from_old_base")

        verdict = "rejected" if rejects else ("unknown" if unknowns else "eligible")
        entry.update({"check_verdict": verdict, "check_reasons": [*rejects, *unknowns]})
        content.append(entry)

    if not content:
        return "rejected", ["no_content_approval_at_old_head"], content, signatures
    reasons = list(dict.fromkeys(r for e in content for r in e["check_reasons"]))
    return _combine_verdicts(*(e["check_verdict"] for e in content)), reasons, content, signatures


def evaluate_carry_forward_case(
    repo: str | Path,
    case: Mapping[str, Any],
) -> dict[str, Any]:
    """Evaluate one head-drift case offline (read-only, zero enforcement).

    Separates Git mechanical eligibility (``git_mechanical_verdict``), the main
    anchor (``main_anchor_verdict``), Rule 14d policy evidence (``policy_verdict``)
    and the recorded approvals (``approval_verdict``), and combines them into the
    content-approval ``verdict`` in ``{"eligible", "rejected", "unknown"}``.
    Missing or invalid evidence fails closed to ``unknown`` or ``rejected``,
    never ``eligible``.
    """
    case_id = str(case.get("case_id") or case.get("pr") or "unnamed")
    old_head_in = case.get("old_head")
    old_base_in = case.get("old_base")
    new_head_in = case.get("new_head")
    new_base_in = case.get("new_base")

    policy_verdict, policy_reasons, pr_class_out, veto_out = _evaluate_policy(case)

    churn = {
        "re_review_events": case.get("re_review_events"),
        "re_review_wait_minutes": case.get("re_review_wait_minutes"),
    }

    receipt: dict[str, Any] = {
        "schema": SCHEMA_CASE,
        "case_id": case_id,
        "offline_read_only": True,
        "merge_tree_odb_isolated": True,
        "object_store_effect": OBJECT_STORE_EFFECT,
        "enforcement": False,
        "affects_approvals": False,
        "ci_carries": False,
        "operator_signature_carries": False,
        "fresh_operator_signature_required": (
            True if pr_class_out == "a" else (False if pr_class_out in VALID_PR_CLASSES else None)
        ),
        "veto_lapses": False,
        "verdict": "unknown",
        "reasons": [],
        "git_mechanical_verdict": "unknown",
        "git_mechanical_reasons": [],
        "main_anchor_verdict": "unknown",
        "main_anchor_reasons": ["main_anchor_not_evaluated"],
        "main_ref": None,
        "main_ref_tip": None,
        "main_tip": None,
        "policy_verdict": policy_verdict,
        "policy_reasons": list(policy_reasons),
        "approval_verdict": "unknown",
        "approval_reasons": [],
        "approvals": [],
        "operator_signature_entries": [],
        "topology": "unknown",
        "old_head": old_head_in,
        "old_base": old_base_in,
        "new_head": new_head_in,
        "new_base": new_base_in,
        "pr_class": pr_class_out,
        "has_unretracted_veto": veto_out,
        "diff_options": list(_PATCH_DIFF),
        "old_patch_id": None,
        "new_patch_id": None,
        "old_diff_sha256": None,
        "new_diff_sha256": None,
        "replay_tree": None,
        "new_head_tree": None,
        "pr_paths_count": None,
        "base_paths_count": None,
        "overlap_paths": [],
        "case_collisions": [],
        "churn": churn,
    }

    resolved_bases: dict[str, str | None] = {"old_head": None, "old_base": None}

    def finish(git_verdict: str, git_reasons: Sequence[str]) -> dict[str, Any]:
        dedup_git = list(dict.fromkeys(git_reasons))
        receipt["git_mechanical_verdict"] = git_verdict
        receipt["git_mechanical_reasons"] = dedup_git
        anchor_verdict = receipt["main_anchor_verdict"]
        anchor_reasons = list(receipt["main_anchor_reasons"])
        approval_verdict, approval_reasons, content, signatures = _evaluate_approvals(
            case, resolved_bases["old_head"], resolved_bases["old_base"]
        )
        shared = _combine_verdicts(git_verdict, anchor_verdict, policy_verdict)
        for entry in content:
            entry["verdict"] = _combine_verdicts(shared, entry["check_verdict"])
            entry["reasons"] = list(entry["check_reasons"])
        receipt["approval_verdict"] = approval_verdict
        receipt["approval_reasons"] = approval_reasons
        receipt["approvals"] = content
        receipt["operator_signature_entries"] = signatures
        receipt["verdict"] = _combine_verdicts(shared, approval_verdict)
        receipt["reasons"] = list(dict.fromkeys([*policy_reasons, *dedup_git, *anchor_reasons, *approval_reasons]))
        return receipt

    # 1. Input completeness & strict full-SHA validation -> unknown if missing/ambiguous.
    missing = [
        name
        for name, val in (
            ("old_head", old_head_in),
            ("old_base", old_base_in),
            ("new_head", new_head_in),
            ("new_base", new_base_in),
        )
        if not isinstance(val, str) or not val.strip()
    ]
    if missing:
        return finish("unknown", [f"missing_required_field:{m}" for m in missing])

    invalid = [
        name
        for name, val in (
            ("old_head", old_head_in),
            ("old_base", old_base_in),
            ("new_head", new_head_in),
            ("new_base", new_base_in),
        )
        if not _OBJECT_NAME.match(val)
    ]
    if invalid:
        return finish("unknown", [f"invalid_commit_sha:{m}" for m in invalid])

    # 2. Repository integrity checks.
    repo_probs = _check_repo_integrity(repo)
    if repo_probs:
        return finish("unknown", repo_probs)

    # 3. Resolve all four commits strictly.
    resolved = {
        name: _resolve_commit(repo, val)
        for name, val in (
            ("old_head", old_head_in),
            ("old_base", old_base_in),
            ("new_head", new_head_in),
            ("new_base", new_base_in),
        )
    }
    unresolvable = [name for name, r in resolved.items() if r is None]
    if unresolvable:
        return finish("unknown", [f"unresolvable_commit:{m}" for m in unresolvable])

    old_head = resolved["old_head"]
    old_base = resolved["old_base"]
    new_head = resolved["new_head"]
    new_base = resolved["new_base"]
    assert old_head and old_base and new_head and new_base
    resolved_bases["old_head"] = old_head
    resolved_bases["old_base"] = old_base

    # 3b. Anchor the recorded base and the new base to main (never trust a caller new_base).
    anchor_verdict, anchor_reasons, anchor_info = _evaluate_main_anchor(repo, case, old_base, new_base, new_head)
    receipt.update(anchor_info)
    receipt["main_anchor_verdict"] = anchor_verdict
    receipt["main_anchor_reasons"] = anchor_reasons

    # 4. Base/head ancestry and drift checks.
    if old_head == new_head:
        return finish("rejected", ["same_head_not_drift"])
    if old_base == new_base:
        return finish("rejected", ["base_did_not_advance"])

    anc_old = _is_ancestor(repo, old_base, old_head)
    anc_base = _is_ancestor(repo, old_base, new_base)
    contains_new = _is_ancestor(repo, new_base, old_head)
    if anc_old is None or anc_base is None or contains_new is None:
        return finish("unknown", ["git_failed"])

    anc_rejects: list[str] = []
    if not anc_old:
        anc_rejects.append("old_base_not_ancestor_of_old_head")
    if not anc_base:
        anc_rejects.append("new_base_not_descendant_of_old_base")
    if contains_new:
        anc_rejects.append("old_head_already_contains_new_base")
    if anc_rejects:
        return finish("rejected", anc_rejects)

    mb_old_new = _merge_bases(repo, old_head, new_base)
    if mb_old_new is None:
        return finish("unknown", ["git_failed"])
    if len(mb_old_new) > 1:
        return finish("unknown", ["ambiguous_merge_base"])
    if mb_old_new != [old_base]:
        return finish("rejected", ["old_base_not_merge_base"])

    # 5. Classify refresh topology strictly (update_branch_merge vs linear_rebase).
    parents = _commit_parents(repo, new_head)
    anc_new_base_head = _is_ancestor(repo, new_base, new_head)
    if parents is None or anc_new_base_head is None:
        return finish("unknown", ["git_failed"])

    topology_rejects: list[str] = []
    if not anc_new_base_head:
        receipt["topology"] = "unsupported"
        topology_rejects.append("new_base_not_ancestor_of_new_head")
    elif len(parents) == 2 and set(parents) == {old_head, new_base}:
        receipt["topology"] = "update_branch_merge"
    elif len(parents) == 2:
        receipt["topology"] = "unsupported"
        topology_rejects.append("unsupported_topology:merge_parents_mismatch")
    elif len(parents) == 1:
        has_merges = _range_has_merge_commits(repo, new_base, new_head)
        mb_new = _merge_bases(repo, new_base, new_head)
        if has_merges is None or mb_new is None:
            return finish("unknown", ["git_failed"])
        if has_merges:
            receipt["topology"] = "unsupported"
            topology_rejects.append("unsupported_topology:merge_inside_rebased_range")
        elif mb_new != [new_base]:
            receipt["topology"] = "unsupported"
            topology_rejects.append("unsupported_topology:new_base_not_unique_merge_base")
        else:
            receipt["topology"] = "linear_rebase"
    else:
        receipt["topology"] = "unsupported"
        topology_rejects.append(f"unsupported_topology:parents_count_{len(parents)}")

    # 6. Compute deltas, path overlap, isolated conflict-free replay tree, patch-id, and diff digest.
    pr_old_delta = _delta(repo, old_base, old_head)
    pr_new_delta = _delta(repo, new_base, new_head)
    base_delta = _delta(repo, old_base, new_base)
    new_head_tree = _resolve_tree(repo, new_head)
    if pr_old_delta is None or pr_new_delta is None or base_delta is None or new_head_tree is None:
        return finish("unknown", ["git_failed"])

    receipt["pr_paths_count"] = len(pr_old_delta)
    receipt["base_paths_count"] = len(base_delta)
    receipt["new_head_tree"] = new_head_tree

    content_rejects: list[str] = []
    if not pr_old_delta:
        content_rejects.append("empty_pr_delta")

    overlaps = _path_overlaps(sorted(pr_old_delta), sorted(base_delta))
    receipt["overlap_paths"] = overlaps
    if overlaps:
        content_rejects.append("paths_overlap")

    collisions = _case_collisions(repo, new_head_tree, sorted(pr_new_delta))
    if collisions is None:
        return finish("unknown", ["git_failed"])
    receipt["case_collisions"] = collisions
    if collisions:
        content_rejects.append("case_collision_in_new_tree")

    mt_rc, mt_out, _ = _isolated_merge_tree(repo, old_base, new_base, old_head)
    if mt_rc == 0:
        first_line = _text(mt_out).splitlines()[0] if _text(mt_out) else ""
        if _OBJECT_NAME.match(first_line):
            receipt["replay_tree"] = first_line
            if first_line != new_head_tree:
                content_rejects.append("replay_tree_mismatch")
        else:
            return finish("unknown", ["merge_tree_unexpected_output"])
    elif mt_rc == 1:
        content_rejects.append("merge_conflict")
    else:
        return finish("unknown", ["merge_tree_failed"])

    if pr_old_delta != pr_new_delta:
        content_rejects.append("delta_mismatch")

    old_pid, old_diff_sha = _patch_id_and_diff_sha256(repo, old_base, old_head)
    new_pid, new_diff_sha = _patch_id_and_diff_sha256(repo, new_base, new_head)
    receipt["old_patch_id"] = old_pid
    receipt["new_patch_id"] = new_pid
    receipt["old_diff_sha256"] = old_diff_sha
    receipt["new_diff_sha256"] = new_diff_sha

    if old_diff_sha is None or new_diff_sha is None:
        return finish("unknown", ["git_failed"])
    if old_pid is None or new_pid is None:
        if pr_old_delta:
            content_rejects.append("patch_id_unavailable")
    elif old_pid != new_pid:
        content_rejects.append("patch_id_mismatch")
    if old_diff_sha != new_diff_sha:
        content_rejects.append("diff_bytes_mismatch")

    git_rejects = [*topology_rejects, *content_rejects]
    if git_rejects:
        return finish("rejected", git_rejects)
    return finish("eligible", [])


def measure_carry_forward_cases(
    repo: str | Path,
    cases: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Evaluate a batch of cases and aggregate verdicts, reasons, topologies, and frozen churn metrics."""
    results = [evaluate_carry_forward_case(repo, c) for c in cases]
    verdict_counts = collections.Counter(r["verdict"] for r in results)
    git_counts = collections.Counter(r["git_mechanical_verdict"] for r in results)
    policy_counts = collections.Counter(r["policy_verdict"] for r in results)
    reason_counts = collections.Counter(reason for r in results for reason in r["reasons"])
    topology_counts = collections.Counter(r["topology"] for r in results)

    total_events = 0
    avoidable_events = 0
    git_mech_events = 0
    total_wait = 0.0
    avoidable_wait = 0.0
    git_mech_wait = 0.0
    cases_with_events = 0
    cases_with_wait = 0

    for r in results:
        ev = r["churn"].get("re_review_events")
        if isinstance(ev, int) and not isinstance(ev, bool) and ev >= 0:
            cases_with_events += 1
            total_events += ev
            if r["verdict"] == "eligible":
                avoidable_events += ev
            if r["git_mechanical_verdict"] == "eligible":
                git_mech_events += ev
        wt = r["churn"].get("re_review_wait_minutes")
        if isinstance(wt, (int, float)) and not isinstance(wt, bool) and wt >= 0:
            cases_with_wait += 1
            total_wait += float(wt)
            if r["verdict"] == "eligible":
                avoidable_wait += float(wt)
            if r["git_mechanical_verdict"] == "eligible":
                git_mech_wait += float(wt)

    approval_rows = [a for r in results for a in r["approvals"]]
    approval_counts = collections.Counter(a["verdict"] for a in approval_rows)
    approval_reason_counts = collections.Counter(reason for a in approval_rows for reason in a["reasons"])
    approvals_by_kind: dict[str, dict[str, int]] = {}
    for a in approval_rows:
        bucket = approvals_by_kind.setdefault(str(a.get("kind")), {"total": 0, "eligible": 0, "rejected": 0, "unknown": 0})
        bucket["total"] += 1
        bucket[a["verdict"]] += 1
    anchor_counts = collections.Counter(r["main_anchor_verdict"] for r in results)
    approval_set_counts = collections.Counter(r["approval_verdict"] for r in results)

    total = len(results)
    eligible = verdict_counts.get("eligible", 0)
    rejected = verdict_counts.get("rejected", 0)
    unknown = verdict_counts.get("unknown", 0)
    git_eligible = git_counts.get("eligible", 0)

    return {
        "schema": SCHEMA_REPORT,
        "generated_at_utc": _now_utc(),
        "offline_read_only": True,
        "merge_tree_odb_isolated": True,
        "object_store_effect": OBJECT_STORE_EFFECT,
        "enforcement": False,
        "affects_approvals": False,
        "ci_carries": False,
        "operator_signature_carries": False,
        "veto_lapses": False,
        "supported_topologies": list(SUPPORTED_TOPOLOGIES),
        "valid_pr_classes": list(VALID_PR_CLASSES),
        "diff_options": list(_PATCH_DIFF),
        "counts": {
            "total": total,
            "eligible": eligible,
            "rejected": rejected,
            "unknown": unknown,
        },
        "eligibility_rate": round(eligible / total, 4) if total else None,
        "git_mechanical_counts": {
            "total": total,
            "eligible": git_eligible,
            "rejected": git_counts.get("rejected", 0),
            "unknown": git_counts.get("unknown", 0),
        },
        "git_mechanical_eligibility_rate": round(git_eligible / total, 4) if total else None,
        "policy_counts": {
            "total": total,
            "eligible": policy_counts.get("eligible", 0),
            "rejected": policy_counts.get("rejected", 0),
            "unknown": policy_counts.get("unknown", 0),
        },
        "main_anchor_counts": {
            "total": total,
            "eligible": anchor_counts.get("eligible", 0),
            "rejected": anchor_counts.get("rejected", 0),
            "unknown": anchor_counts.get("unknown", 0),
        },
        "approval_set_counts": {
            "total": total,
            "eligible": approval_set_counts.get("eligible", 0),
            "rejected": approval_set_counts.get("rejected", 0),
            "unknown": approval_set_counts.get("unknown", 0),
        },
        "approval_counts": {
            "total": len(approval_rows),
            "eligible": approval_counts.get("eligible", 0),
            "rejected": approval_counts.get("rejected", 0),
            "unknown": approval_counts.get("unknown", 0),
        },
        "approval_counts_by_kind": dict(sorted(approvals_by_kind.items())),
        "approval_reason_counts": dict(sorted(approval_reason_counts.items())),
        "operator_signature_entries": sum(len(r["operator_signature_entries"]) for r in results),
        "fresh_operator_signature_required_cases": sum(1 for r in results if r["fresh_operator_signature_required"] is True),
        "reason_counts": dict(sorted(reason_counts.items())),
        "topology_counts": dict(sorted(topology_counts.items())),
        "frozen_churn_metrics": {
            "cases_with_re_review_events": cases_with_events,
            "total_re_review_events": total_events if cases_with_events else None,
            "eligible_avoidable_re_review_events": avoidable_events if cases_with_events else None,
            "git_mechanical_eligible_re_review_events": git_mech_events if cases_with_events else None,
            "cases_with_re_review_wait_minutes": cases_with_wait,
            "total_re_review_wait_minutes": round(total_wait, 3) if cases_with_wait else None,
            "eligible_avoidable_re_review_wait_minutes": round(avoidable_wait, 3) if cases_with_wait else None,
            "git_mechanical_eligible_re_review_wait_minutes": round(git_mech_wait, 3) if cases_with_wait else None,
        },
        "cases": results,
    }


def _parse_cli_veto_arg(raw: Any) -> Any:
    if raw is None or isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return raw


def _load_cases_file(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".jsonl":
        items = [json.loads(line) for line in raw.splitlines() if line.strip()]
    else:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("cases"), list):
            items = parsed["cases"]
        elif isinstance(parsed, list):
            items = parsed
        else:
            raise ValueError("cases file must be a JSON list, {'cases': [...]}, or JSONL")
    if not all(isinstance(item, dict) for item in items):
        raise ValueError("every case entry must be a JSON object")
    return items


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline read-only Rule 9a / 14d carry-forward eligibility measurement (no enforcement)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ev = sub.add_parser("evaluate", help="Evaluate one head-drift case.")
    ev.add_argument("--repo", required=True, type=Path)
    ev.add_argument("--case-id", default="single")
    ev.add_argument("--old-head", default=None)
    ev.add_argument("--old-base", default=None)
    ev.add_argument("--new-head", default=None)
    ev.add_argument("--new-base", default=None)
    ev.add_argument(
        "--pr-class",
        default=None,
        help=f"Explicit PR class ({', '.join(VALID_PR_CLASSES)}); omit when unknown.",
    )
    veto_group = ev.add_mutually_exclusive_group()
    veto_group.add_argument(
        "--has-unretracted-veto",
        dest="has_unretracted_veto",
        nargs="?",
        const="true",
        default=None,
        help="Explicit veto evidence (true/false, or bare flag for true); omit when unknown.",
    )
    veto_group.add_argument(
        "--no-unretracted-veto",
        dest="has_unretracted_veto",
        action="store_const",
        const=False,
        help="Explicitly assert no unretracted RCO veto exists.",
    )
    ev.add_argument(
        "--main-ref",
        default=None,
        help=(
            f"Optional; the main anchor is always {CANONICAL_MAIN_REF}. "
            "Any other value is refused (main_ref_not_canonical)."
        ),
    )
    ev.add_argument("--main-tip", default=None, help="Optional full SHA pin that must lie on the main ref's first-parent chain.")
    ev.add_argument(
        "--approvals-file",
        type=Path,
        default=None,
        help="JSON list of approval events at old_head; omit when unknown (fails closed to unknown).",
    )
    ev.add_argument("--re-review-events", type=int, default=None)
    ev.add_argument("--re-review-wait-minutes", type=float, default=None)
    ev.add_argument("--json-out", type=Path, default=None)

    ms = sub.add_parser("measure", help="Measure a batch of head-drift cases from JSON/JSONL.")
    ms.add_argument("--repo", required=True, type=Path)
    ms.add_argument("--cases", required=True, type=Path)
    ms.add_argument("--json-out", type=Path, default=None)

    args = parser.parse_args(argv)
    if args.command == "evaluate":
        approvals = (
            json.loads(args.approvals_file.read_text(encoding="utf-8")) if args.approvals_file is not None else None
        )
        payload = evaluate_carry_forward_case(
            args.repo,
            {
                "case_id": args.case_id,
                "main_ref": args.main_ref,
                "main_tip": args.main_tip,
                "approvals": approvals,
                "old_head": args.old_head,
                "old_base": args.old_base,
                "new_head": args.new_head,
                "new_base": args.new_base,
                "pr_class": args.pr_class,
                "has_unretracted_veto": _parse_cli_veto_arg(args.has_unretracted_veto),
                "re_review_events": args.re_review_events,
                "re_review_wait_minutes": args.re_review_wait_minutes,
            },
        )
    else:
        cases = _load_cases_file(args.cases)
        payload = measure_carry_forward_cases(args.repo, cases)

    rendered = json.dumps(payload, indent=2) + "\n"
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
