"""Superseded PR runs share a workflow-scoped group; required checks stay intact.

Names below are mutation controls, not simulated GitHub cancellation receipts.
Actual cancellation is GitHub's workflow-level concurrency behavior.
"""
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ["ci.yml", "tests.yml"]
GROUP = (
    "${{ github.workflow }}-"
    "${{ github.event_name == 'pull_request' && 'pr' || 'run' }}-"
    "${{ github.event.pull_request.number || github.run_id }}"
)
CANCEL = "${{ github.event_name == 'pull_request' }}"
EXPECTED_REQUIRED_CHECKS = {
    "unified",
    "test (3.11)",
    "test (3.12)",
    "test (3.13)",
    "security-scan",
    "lock-resolver-check",
}
EXPECTED_SHARDS = [0, 1, 2, 3]
# Shard jobs may skip only for draft pull requests (draft fast path); push,
# workflow_dispatch and every non-draft pull request head run the full shards.
DRAFT_ONLY_SKIP = "${{ github.event_name != 'pull_request' || !github.event.pull_request.draft }}"
PR_TYPES = ["opened", "synchronize", "reopened", "ready_for_review"]


def _workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def _assert_policy(workflow):
    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict), "MUTANT_REMOVE_PR_CONCURRENCY"
    assert set(concurrency) == {"group", "cancel-in-progress"}
    assert concurrency["group"] == GROUP, "MUTANT_HEAD_OR_GLOBAL_GROUP"
    assert concurrency["cancel-in-progress"] == CANCEL, "MUTANT_CANCEL_MAIN_RUNS"


def _emitted_check_names(workflow):
    return {job.get("name", job_id) for job_id, job in workflow["jobs"].items()}


def _assert_sharded_checks(ci, unified):
    assert set(ci["jobs"]) == {
        "test-shard-311",
        "test-py311",
        "test-shard-312",
        "test-py312",
        "draft-fast-path",
        "security-scan",
    }, "MUTANT_DUPLICATE_PY313_OR_MISSING_CI_JOB"
    assert set(unified["jobs"]) == {
        "unified-shard",
        "unified",
        "test-py313",
        "lock-resolver-check",
    }, "MUTANT_MISSING_UNIFIED_JOB"

    emitted = _emitted_check_names(ci) | _emitted_check_names(unified)
    assert EXPECTED_REQUIRED_CHECKS <= emitted, f"MUTANT_RENAME_REQUIRED_CHECK: missing {EXPECTED_REQUIRED_CHECKS - emitted}"

    # Exactly three isolated 4-shard test matrices across both workflows: 3.11, 3.12, and one 3.13.
    shard_specs = [
        (ci, "test-shard-311", "Run sharded tests", "3.11"),
        (ci, "test-shard-312", "Run sharded tests", "3.12"),
        (unified, "unified-shard", "Run sharded pytest", "3.13"),
    ]
    for workflow, job_id, step_name, py_ver in shard_specs:
        job = workflow["jobs"][job_id]
        assert job["strategy"] == {"fail-fast": False, "matrix": {"shard": EXPECTED_SHARDS}}
        assert job.get("if") == DRAFT_ONLY_SKIP, "MUTANT_SKIP_SHARDS_BEYOND_DRAFTS"
        assert "continue-on-error" not in job
        steps = [s for s in job["steps"] if s.get("name") == step_name]
        assert len(steps) == 1
        assert "if" not in steps[0] and "continue-on-error" not in steps[0]
        assert f'"{py_ver}"' in steps[0]["run"]

    # Every required check backed by shards uses if: always() at job level AND an
    # always()-guarded first step so cancelled, timed-out, failed, or skipped
    # upstream shards force a RED failure instead of a neutral skipped check.
    agg_specs = [
        (ci, "test-py311", "test (3.11)", "test-shard-311"),
        (ci, "test-py312", "test (3.12)", "test-shard-312"),
        (unified, "unified", "unified", "unified-shard"),
        (unified, "test-py313", "test (3.13)", "unified-shard"),
    ]
    for workflow in (ci, unified):
        perms = workflow.get("permissions")
        if perms is not None:
            assert isinstance(perms, dict) and all(v == "read" for v in perms.values()), "MUTANT_WRITE_PERMISSION"
        for job in workflow["jobs"].values():
            jperms = job.get("permissions")
            if jperms is not None:
                assert isinstance(jperms, dict) and all(v == "read" for v in jperms.values()), "MUTANT_WRITE_PERMISSION"

    for workflow, job_id, expected_name, shard_job in agg_specs:
        job = workflow["jobs"][job_id]
        assert job.get("name", job_id) == expected_name
        assert job.get("needs") == [shard_job]
        assert job.get("if") == "${{ always() }}", "MUTANT_SKIP_AGGREGATOR_ON_CANCEL"
        assert "continue-on-error" not in job
        first_step = job["steps"][0]
        assert first_step.get("name") == "Require upstream shards succeeded", "MUTANT_DROP_UPSTREAM_GATE_STEP"
        assert first_step.get("if") == "${{ always() }}", "MUTANT_DROP_STEP_ALWAYS_GUARD"
        assert "continue-on-error" not in first_step
        assert f'RESULT="${{{{ needs.{shard_job}.result }}}}"' in first_step["run"]
        assert 'if [ "$RESULT" != "success" ]; then' in first_step["run"]
        verify_steps = [s for s in job["steps"] if s.get("name") == "Verify sharded pytest parity and results"]
        assert len(verify_steps) == 1
        assert "if" not in verify_steps[0] and "continue-on-error" not in verify_steps[0]
        assert f"${{{{ needs.{shard_job}.result }}}}" in verify_steps[0]["run"]
        assert " 4200 <<'EOF'" in verify_steps[0]["run"]


@pytest.mark.parametrize("name", WORKFLOWS)
def test_superseded_pr_heads_share_workflow_scoped_group(name):
    """MUTANT_REMOVE_PR_CONCURRENCY / MUTANT_HEAD_OR_GLOBAL_GROUP."""
    _assert_policy(_workflow(name))


@pytest.mark.parametrize("name", WORKFLOWS)
def test_non_pr_runs_have_unique_group_and_never_cancel_running_main(name):
    """MUTANT_CANCEL_MAIN_RUNS / MUTANT_COLLIDE_PR_AND_PUSH_GROUPS."""
    policy = _workflow(name)["concurrency"]
    assert policy["cancel-in-progress"] == CANCEL
    assert "github.event_name == 'pull_request' && 'pr' || 'run'" in policy["group"]
    assert "github.event.pull_request.number || github.run_id" in policy["group"]
    assert "github.sha" not in policy["group"] and "github.run_attempt" not in policy["group"]


def test_six_required_check_names_and_full_test_commands_are_unchanged():
    """MUTANT_RENAME_REQUIRED_CHECK / MUTANT_NARROW_TEST_COMMAND / MUTANT_DUPLICATE_PY313."""
    ci, unified = (_workflow(name) for name in WORKFLOWS)
    _assert_sharded_checks(ci, unified)


@pytest.mark.parametrize("mutant", [
    "MUTANT_RENAME_REQUIRED_CHECK",
    "MUTANT_DUPLICATE_PY313_SHARD",
    "MUTANT_SKIP_AGGREGATOR_ON_SHARD_FAILURE",
    "MUTANT_SKIP_AGGREGATOR_ON_CANCEL",
    "MUTANT_DROP_STEP_ALWAYS_GUARD",
    "MUTANT_WRITE_PERMISSION",
    "MUTANT_SKIP_SHARDS_BEYOND_DRAFTS",
])
def test_sharded_required_check_mutants_are_rejected(mutant):
    ci, unified = (deepcopy(_workflow(name)) for name in WORKFLOWS)
    _assert_sharded_checks(ci, unified)
    if mutant == "MUTANT_RENAME_REQUIRED_CHECK":
        unified["jobs"]["test-py313"]["name"] = "test (3.13-sharded)"
    elif mutant == "MUTANT_DUPLICATE_PY313_SHARD":
        ci["jobs"]["test-shard-313"] = deepcopy(ci["jobs"]["test-shard-312"])
    elif mutant == "MUTANT_SKIP_AGGREGATOR_ON_SHARD_FAILURE":
        del unified["jobs"]["unified"]["if"]
    elif mutant == "MUTANT_SKIP_AGGREGATOR_ON_CANCEL":
        unified["jobs"]["unified"]["if"] = "${{ !cancelled() }}"
    elif mutant == "MUTANT_DROP_STEP_ALWAYS_GUARD":
        del ci["jobs"]["test-py311"]["steps"][0]["if"]
    elif mutant == "MUTANT_SKIP_SHARDS_BEYOND_DRAFTS":
        unified["jobs"]["unified-shard"]["if"] = "${{ github.event_name != 'pull_request' }}"
    else:
        unified["permissions"] = {"contents": "write"}
    with pytest.raises(AssertionError):
        _assert_sharded_checks(ci, unified)


@pytest.mark.parametrize("name", WORKFLOWS)
def test_workflow_triggers_are_not_narrowed(name):
    """MUTANT_SKIP_PR_TRIGGER / MUTANT_ADD_WORKFLOW_PATH_FILTER."""
    triggers = _workflow(name)[True]  # PyYAML YAML1.1 maps `on` to True.
    assert set(triggers) == {"push", "pull_request", "workflow_dispatch"}
    for event in ("push", "pull_request"):
        assert set(triggers[event]["branches"]) == {"main", "master"}
    assert set(triggers["push"]) == {"branches"}
    # ready_for_review must stay so a draft marked ready runs the full gate
    # without a new push; no paths filter or narrower type list is allowed.
    assert set(triggers["pull_request"]) == {"branches", "types"}
    assert triggers["pull_request"]["types"] == PR_TYPES
    assert triggers["workflow_dispatch"] is None


@pytest.mark.parametrize("name", WORKFLOWS)
@pytest.mark.parametrize("mutant", [
    "MUTANT_REMOVE_PR_CONCURRENCY",
    "MUTANT_HEAD_OR_GLOBAL_GROUP",
    "MUTANT_DROP_WORKFLOW_NAMESPACE",
    "MUTANT_CANCEL_MAIN_RUNS",
    "MUTANT_NEVER_CANCEL_SUPERSEDED_HEAD",
])
def test_named_mutants_are_rejected_without_editing_source(name, mutant):
    changed = deepcopy(_workflow(name))
    changed["concurrency"] = {"group": GROUP, "cancel-in-progress": CANCEL}
    if mutant == "MUTANT_REMOVE_PR_CONCURRENCY":
        del changed["concurrency"]
    elif mutant == "MUTANT_HEAD_OR_GLOBAL_GROUP":
        changed["concurrency"]["group"] += "-${{ github.sha }}"
    elif mutant == "MUTANT_DROP_WORKFLOW_NAMESPACE":
        changed["concurrency"]["group"] = GROUP.replace("${{ github.workflow }}-", "")
    elif mutant == "MUTANT_CANCEL_MAIN_RUNS":
        changed["concurrency"]["cancel-in-progress"] = True
    else:
        changed["concurrency"]["cancel-in-progress"] = False
    with pytest.raises(AssertionError):
        _assert_policy(changed)
