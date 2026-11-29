"""Rule 15 helper verifier: which repository-held evidence fills a helper seat, and which does not.

No test here reaches GitHub or a provider: the GitHub CLI is replaced by a function, and the rows are made
by the runner itself with a stand-in provider. Every refusal has a twin that passes from the same fixture.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from tools import rule15_helper_runner as runner
from tools import rule15_helper_verify as verify

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "example-owner/example-repo"
BASE = "a" * 40
HEAD = "b" * 40
SIGNER = "c" * 40
MODEL = "test-model-1"
POLICY_SHA = "d" * 64
WORKFLOW = ROOT / ".github" / "workflows" / "rule15-helper.yml"


@pytest.fixture()
def policy() -> dict:
    loaded, _ = runner.load_policy(ROOT / "configs" / "rule15_helper_policy.json")
    loaded = copy.deepcopy(loaded)
    for provider in loaded["providers"].values():
        provider["model"] = MODEL
    return loaded


# The two API answers for the runner's environment, with fields that grant nothing left in on purpose.
ENVIRONMENT = {"id": 1, "name": "rule15-helper", "updated_at": "2026-12-01T00:00:00Z", "can_admins_bypass": False,
               "protection_rules": [{"id": 5, "node_id": "n", "type": "branch_policy"}],
               "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
BRANCH_POLICIES = {"total_count": 1, "branch_policies": [{"id": 9, "name": "main", "type": "branch"}]}
ENV_SHA = verify.environment_settings_sha256(verify.environment_settings(ENVIRONMENT, BRANCH_POLICIES))


@pytest.fixture()
def activation() -> dict:
    loaded = copy.deepcopy(verify.load_activation(ROOT))
    loaded["environment_settings_sha256"] = ENV_SHA     # the file in the repository activates none
    return loaded


def git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d" % len(data) + bytes(1) + data, usedforsecurity=False).hexdigest()  # Git object id


def change_for(body: str = "+x = 1\n") -> dict:
    path = "tools/wd_mind_query.py"
    diff = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n{body}"
    entries = [{"status": "M", "old_mode": "100644", "new_mode": "100644", "old_id": "1" * 40, "new_id": "2" * 40,
                "path": path}]
    return {"entries": entries, "binary_paths": [], "diff": diff.encode()}


CHANGE = change_for()
MANIFEST = runner.sha256_hex(runner.change_manifest(CHANGE["entries"]))


def make_row(policy: dict, verdict: str = "pass", *, provider: str = "xai", base: str = BASE, head: str = HEAD,
             change: dict = CHANGE, prior=(), policy_sha: str = POLICY_SHA) -> dict:
    """A row exactly as the runner writes it; verdict is pass, negative, invalid, transport or refused."""
    row = runner.prepare(policy=policy, policy_sha256=policy_sha, provider_key=provider, base=base, head=head,
                         change=change, prior_rows=list(prior), store_anomalies=[], key_present=verdict != "refused",
                         runner={"github_run_id": "7", "environment_settings_sha256": ENV_SHA},
                         clock=lambda: "2026-11-29T00:00:00Z")
    if verdict == "refused":
        assert row["outcome"] == "refused"
        return row
    lines = runner.expected_verdict_lines(head, row["diff_sha256"])
    text = {"pass": lines["pass"], "negative": "- defect\n" + lines["negative"], "invalid": "fine by me"}.get(verdict, "")
    api = policy["providers"][provider]["api"]
    if api == "openai-chat":
        body = json.dumps({"model": MODEL, "choices": [{"message": {"content": text}, "finish_reason": "stop"}]})
    else:
        body = json.dumps({"modelVersion": MODEL, "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}]})

    def post(url, headers, data, timeout, max_bytes):
        if verdict == "transport":
            raise OSError("reset")
        return 200, body.encode()

    row, _ = runner.send(row, policy=policy, template=runner.load_template(policy, ROOT), change=change,
                         api_key="k" * 30, post=post, clock=lambda: "2026-11-29T00:00:01Z")
    return row


def good_cert(activation: dict) -> dict:
    return {"sourceRepositoryURI": "https://github.com/" + REPOSITORY,
            "sourceRepositoryRef": "refs/heads/main",
            "buildSignerURI": f"https://github.com/{REPOSITORY}/{activation['workflow_path']}@refs/heads/main",
            "buildSignerDigest": SIGNER, "buildTrigger": "pull_request_target", "runnerEnvironment": "github-hosted",
            "runInvocationURI": f"https://github.com/{REPOSITORY}/actions/runs/7/attempts/1"}


def item(row: dict, activation: dict, *, signer_current: bool = True, cert: dict | None = None,
         run_problems: list | None = None) -> dict:
    cert = good_cert(activation) if cert is None else cert
    return {"row": row, "cert": cert, "cert_problems": verify.certificate_problems(cert, REPOSITORY, activation),
            "signer_current": signer_current, "run_problems": run_problems or []}


def attempt_runs(*rows: dict) -> list[dict]:
    return [{"name": "rule15-helper-attempt/" + r["provider"], "external_id": r["request_sha256"], "app": "github-actions"}
            for r in rows if r["sent"]]


def decide(policy: dict, activation: dict, items: list[dict], *, runs: list[dict] | None = None, unverified: int = 0,
           claimed: bool = True, base: str = BASE, manifest: str = MANIFEST, policy_sha: str = POLICY_SHA) -> dict:
    runs = attempt_runs(*[i["row"] for i in items]) if runs is None else runs
    return verify.evaluate(policy=policy, policy_sha256=policy_sha, activation=activation, base=base, head=HEAD,
                           manifest_sha256=manifest, verified=items, unverified=unverified, check_runs=runs,
                           claimed=claimed)


# ---------------------------------------------------------------------------------------------------
# the seat
# ---------------------------------------------------------------------------------------------------


def test_an_attested_pass_at_this_base_and_head_fills_the_seat(policy: dict, activation: dict) -> None:
    row = make_row(policy)
    result = decide(policy, activation, [item(row, activation)])
    assert result["seats"]["xai"]["state"] == "pass" and result["seats"]["google"]["state"] == "open"
    assert (result["counted_platforms"], result["blocked"], result["ok"]) == (["xAI"], False, True)
    # The seat names its source, so a receipt can cite it and a reader can find the row again.
    assert result["seats"]["google"]["evidence"] == []
    assert result["seats"]["xai"]["evidence"] == [{
        "outcome": "pass", "run": good_cert(activation)["runInvocationURI"], "signer_commit": SIGNER,
        "row_sha256": runner.sha256_hex(runner.canonical_json(row)), "request_sha256": row["request_sha256"],
        "response_sha256": row["response_sha256"], "model": MODEL, "diff_sha256": row["diff_sha256"],
        "diff_bytes": len(CHANGE["diff"])}]


def test_without_a_row_the_seat_is_open_and_only_a_claim_makes_that_a_failure(policy: dict, activation: dict) -> None:
    assert decide(policy, activation, [], claimed=False)["ok"] is True
    claimed = decide(policy, activation, [], claimed=True)
    assert (claimed["ok"], claimed["counted_platforms"], claimed["blocked"]) == (False, [], False)


def test_two_helpers_of_two_providers_count_as_two_platforms_and_one_each(policy: dict, activation: dict) -> None:
    rows = [make_row(policy), make_row(policy, provider="google")]
    assert decide(policy, activation, [item(r, activation) for r in rows])["counted_platforms"] == ["Google", "xAI"]


def test_a_negative_blocks_the_head_and_no_pass_erases_it(policy: dict, activation: dict) -> None:
    negative = item(make_row(policy, "negative"), activation)
    later_pass = item(make_row(policy), activation)
    other_provider = item(make_row(policy, provider="google"), activation)
    for items in ([negative], [negative, later_pass], [later_pass, negative], [negative, other_provider]):
        result = decide(policy, activation, items)
        assert result["seats"]["xai"]["state"] == "negative"
        assert (result["blocked"], result["counted_platforms"], result["ok"]) == (True, [], False)
    # The same negative on a pull request that makes no claim is shown and does not fail the check.
    assert decide(policy, activation, [negative], claimed=False)["ok"] is True


def test_a_negative_from_an_older_runner_revision_is_kept(policy: dict, activation: dict) -> None:
    old_negative = item(make_row(policy, "negative"), activation, signer_current=False)
    assert decide(policy, activation, [old_negative])["seats"]["xai"]["state"] == "negative"
    old_pass = item(make_row(policy), activation, signer_current=False)
    seat = decide(policy, activation, [old_pass])["seats"]["xai"]
    assert seat["state"] == "open" and "not the activated ones" in seat["reason"]


@pytest.mark.parametrize("change,expected", [
    ("base", "the pass is for another base"),
    ("manifest", "the pass binds another change manifest"),
    ("policy", "the pass was produced under another policy or template"),
    ("model", "the pass names another provider configuration"),
])
def test_a_pass_for_another_base_change_policy_or_model_does_not_count(policy: dict, activation: dict, change: str,
                                                                       expected: str) -> None:
    passed = item(make_row(policy), activation)
    assert decide(policy, activation, [passed])["ok"] is True
    kwargs, used_policy = {"base": BASE, "manifest": MANIFEST, "policy_sha": POLICY_SHA}, policy
    if change == "base":
        kwargs["base"] = "e" * 40
    elif change == "manifest":
        kwargs["manifest"] = "f" * 64
    elif change == "policy":
        kwargs["policy_sha"] = "0" * 64
    else:
        used_policy = copy.deepcopy(policy)
        used_policy["providers"]["xai"]["model"] = "test-model-2"
    result = decide(used_policy, activation, [passed], **kwargs)
    assert result["seats"]["xai"]["state"] == "open" and result["ok"] is False
    assert result["seats"]["xai"]["reason"].startswith("a pass exists and does not count")

    # Each binding is checked on its own, not only through the request digest that also covers it.
    def problems(checked_policy: dict, **over: str) -> list[str]:
        named = {"base": BASE, "manifest": MANIFEST, "policy_sha": POLICY_SHA, **over}
        return verify.pass_problems(passed, policy=checked_policy, policy_sha256=named["policy_sha"],
                                    activation=activation, base=named["base"], head=HEAD,
                                    manifest_sha256=named["manifest"])

    assert problems(policy) == []
    assert expected in problems(used_policy, **kwargs)


def test_the_repository_manifest_activates_no_environment_so_no_pass_counts(policy: dict) -> None:
    shipped = verify.load_activation(ROOT)
    assert shipped["environment_settings_sha256"] == ""
    result = decide(policy, shipped, [item(make_row(policy), shipped)])
    assert result["seats"]["xai"]["state"] == "open" and result["ok"] is False
    assert "activated environment settings" in result["seats"]["xai"]["reason"]


def test_a_pass_under_other_environment_settings_or_without_its_run_does_not_count(policy: dict, activation: dict) -> None:
    row = make_row(policy)
    assert decide(policy, activation, [item(row, activation)])["ok"] is True
    other = copy.deepcopy(row)
    other["runner"]["environment_settings_sha256"] = "0" * 64
    unnamed = copy.deepcopy(row)
    del unnamed["runner"]["environment_settings_sha256"]
    for changed in (other, unnamed):
        seat = decide(policy, activation, [item(changed, activation)])["seats"]["xai"]
        assert seat["state"] == "open" and "activated environment settings" in seat["reason"]
    # The run that signed the pass was deleted, or is not this workflow's run: the pass is gone with it.
    gone = verify.run_problems(None, HEAD, REPOSITORY, activation)
    seat = decide(policy, activation, [item(row, activation, run_problems=gone)])["seats"]["xai"]
    assert seat["state"] == "open" and "does not hold the workflow run" in seat["reason"]
    unread = item(row, activation)
    del unread["run_problems"]
    assert decide(policy, activation, [unread])["seats"]["xai"]["state"] == "open"
    # A negative stays whatever became of its run.
    negative = item(make_row(policy, "negative"), activation, run_problems=gone)
    assert decide(policy, activation, [negative])["seats"]["xai"]["state"] == "negative"


def test_a_received_answer_that_is_no_verdict_is_final_and_fills_nothing(policy: dict, activation: dict) -> None:
    result = decide(policy, activation, [item(make_row(policy, "invalid"), activation)])
    assert result["seats"]["xai"]["state"] == "open" and "final" in result["seats"]["xai"]["reason"]
    assert (result["blocked"], result["ok"]) == (False, False)
    # The other provider can still fill the helper seat at this head.
    both = [item(make_row(policy, "invalid"), activation), item(make_row(policy, provider="google"), activation)]
    assert decide(policy, activation, both)["counted_platforms"] == ["Google"]


def test_a_transport_failure_and_a_refusal_fill_nothing_and_block_nothing(policy: dict, activation: dict) -> None:
    failed = make_row(policy, "transport")
    retried = make_row(policy, prior=[failed])
    assert retried["attempt"] == 2
    result = decide(policy, activation, [item(failed, activation), item(retried, activation)])
    assert result["seats"]["xai"]["state"] == "pass" and result["blocked"] is False
    refused = decide(policy, activation, [item(make_row(policy, "refused"), activation)])
    assert (refused["seats"]["xai"]["state"], refused["blocked"]) == ("open", False)


def test_two_substantive_answers_of_one_provider_are_an_anomaly(policy: dict, activation: dict) -> None:
    result = decide(policy, activation, [item(make_row(policy), activation), item(make_row(policy), activation)])
    assert result["seats"]["xai"]["state"] == "anomaly" and result["counted_platforms"] == []


# ---------------------------------------------------------------------------------------------------
# evidence that is not the pinned runner's
# ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("field,value", [
    ("sourceRepositoryRef", "refs/heads/fable-5/some-branch"),
    ("buildSignerURI", "https://github.com/example-owner/example-repo/.github/workflows/rule15-helper.yml@refs/heads/lane"),
    ("buildSignerURI", "https://github.com/example-owner/example-repo/.github/workflows/ci.yml@refs/heads/main"),
    ("buildTrigger", "workflow_dispatch"),
    ("buildTrigger", "pull_request"),
    ("runnerEnvironment", "self-hosted"),
    ("sourceRepositoryURI", "https://github.com/someone-else/example-repo"),
    ("runInvocationURI", "https://github.com/someone-else/example-repo/actions/runs/7/attempts/1"),
    ("buildSignerDigest", "main"),
])
def test_a_row_signed_by_anything_but_the_pinned_runner_blocks(policy: dict, activation: dict, field: str, value: str) -> None:
    cert = good_cert(activation)
    assert verify.certificate_problems(cert, REPOSITORY, activation) == []
    cert[field] = value
    assert verify.certificate_problems(cert, REPOSITORY, activation)
    result = decide(policy, activation, [item(make_row(policy), activation, cert=cert)])
    assert (result["blocked"], result["counted_platforms"], result["ok"]) == (True, [], False)


def test_an_attestation_that_does_not_verify_blocks_every_seat(policy: dict, activation: dict) -> None:
    result = decide(policy, activation, [item(make_row(policy), activation)], unverified=1)
    assert (result["blocked"], result["counted_platforms"]) == (True, [])


def test_a_row_with_a_changed_shape_or_another_head_blocks(policy: dict, activation: dict) -> None:
    extra = make_row(policy)
    extra["note"] = "added by hand"
    assert decide(policy, activation, [item(extra, activation)])["blocked"] is True
    # A row for another head under this head's subject, with its announced attempt present: the record
    # itself is wrong, so it blocks; it is not just a pass that does not count.
    other_head = make_row(policy, head="e" * 40)
    stray = decide(policy, activation, [item(other_head, activation)], runs=attempt_runs(other_head))
    assert stray["blocked"] is True and "another head" in stray["anomalies"][0]
    lying = make_row(policy)
    lying["sent"] = False
    assert verify.row_shape_problems(lying) and not verify.row_shape_problems(make_row(policy))


def test_a_pass_whose_verdict_line_or_request_digest_was_edited_does_not_count(policy: dict, activation: dict) -> None:
    for field, value in (("verdict_line", "RULE15-HELPER-VERDICT: PASS"), ("request_sha256", "0" * 64),
                         ("response_sha256", ""), ("response_model", "another-model"), ("diff_bytes", 1)):
        row = make_row(policy)
        runs = attempt_runs(row)
        row[field] = value
        if field == "request_sha256":
            runs = attempt_runs(row)
        seat = decide(policy, activation, [item(row, activation)], runs=runs)["seats"]["xai"]
        assert seat["state"] == "open", field


def test_announced_attempts_and_attested_rows_must_match(policy: dict, activation: dict) -> None:
    row = make_row(policy)
    assert decide(policy, activation, [item(row, activation)])["seats"]["xai"]["state"] == "pass"
    # A sent row without its announced attempt on the head commit.
    assert decide(policy, activation, [item(row, activation)], runs=[])["seats"]["xai"]["state"] == "anomaly"
    # An announced attempt whose row is missing: the answer is unknown, so the seat cannot be filled.
    lost = decide(policy, activation, [], runs=attempt_runs(row))
    assert (lost["seats"]["xai"]["state"], lost["blocked"]) == ("anomaly", True)
    # One more announced attempt than rows: an answer was removed after the fact.
    twice = decide(policy, activation, [item(row, activation)], runs=attempt_runs(row, row))
    assert twice["seats"]["xai"]["state"] == "anomaly"
    # A check run of the same name that is not from the CI app is not an announced attempt.
    foreign = attempt_runs(row) + [{"name": "rule15-helper-attempt/xai", "external_id": "x", "app": "some-other-app"}]
    assert decide(policy, activation, [item(row, activation)], runs=foreign)["seats"]["xai"]["state"] == "pass"


def test_the_runner_sends_nothing_while_the_record_is_inconsistent(policy: dict, activation: dict) -> None:
    row = make_row(policy, "transport")
    clean = verify.prior_from_evidence(policy=policy, activation=activation, head=HEAD, verified=[item(row, activation)],
                                       unverified=0, check_runs=attempt_runs(row))
    assert clean == {"rows": [row], "anomalies": []}
    lost = verify.prior_from_evidence(policy=policy, activation=activation, head=HEAD, verified=[], unverified=0,
                                      check_runs=attempt_runs(row))
    assert lost["rows"] == [] and lost["anomalies"]
    refused = runner.prepare(policy=policy, policy_sha256=POLICY_SHA, provider_key="xai", base=BASE, head=HEAD,
                             change=CHANGE, prior_rows=lost["rows"], store_anomalies=lost["anomalies"],
                             key_present=True, runner={})
    assert (refused["outcome"], refused["refusal_class"], refused["sent"]) == ("refused", "store_anomaly", False)


# ---------------------------------------------------------------------------------------------------
# reading the evidence (the GitHub CLI is a function here)
# ---------------------------------------------------------------------------------------------------


class FakeGh:
    def __init__(self, *, listed: int | None = 1, verify_code: int = 0, entries: list | None = None, runs: str = "",
                 run: object = None, environment: tuple | None = None):
        self.listed, self.verify_code, self.entries, self.runs, self.calls = listed, verify_code, entries or [], runs, []
        self.run, self.environment = run, environment

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        target = args[-1]
        if args[0] == "attestation":
            return self.verify_code, json.dumps(self.entries), ""
        if "/attestations/" in target:
            if self.listed is None:
                return 1, "", "gh: Not Found (HTTP 404)"
            if self.listed < 0:
                return 1, "", "gh: Server Error (HTTP 502)"
            return 0, f"{self.listed}\n", ""
        if "/actions/runs/" in target:
            if self.run is None:
                return 1, "", "gh: Not Found (HTTP 404)"
            if self.run == "error":
                return 1, "", "gh: Server Error (HTTP 502)"
            return 0, json.dumps(self.run), ""
        if "/environments/" in target:
            if self.environment is None:
                return 1, "", "gh: Not Found (HTTP 404)"
            return 0, json.dumps(self.environment[1 if "deployment-branch-policies" in target else 0]), ""
        return 0, self.runs, ""


def entry_for(row: dict, activation: dict, *, predicate_type: str | None = None, subject_head: str = HEAD) -> dict:
    subject = runner.sha256_hex(runner.head_subject(subject_head))
    return {"verificationResult": {
        "signature": {"certificate": good_cert(activation)},
        "statement": {"predicateType": predicate_type or activation["predicate_type"], "predicate": row,
                      "subject": [{"name": "rule15-helper-head-" + subject_head, "digest": {"sha256": subject}}]}}}


def test_verification_pins_repository_workflow_branch_and_runner_kind(policy: dict, activation: dict, tmp_path: Path) -> None:
    row = make_row(policy)
    gh = FakeGh(entries=[entry_for(row, activation)])
    items = verify.verified_attestations(REPOSITORY, activation, HEAD, tmp_path, gh)
    assert [i["row"] for i in items] == [row] and items[0]["cert_problems"] == []
    args = gh.calls[0]
    assert args[:2] == ["attestation", "verify"] and Path(args[2]).read_bytes() == runner.head_subject(HEAD)
    flags = dict(zip(args[3::2], args[4::2]))
    assert flags["--repo"] == REPOSITORY
    assert flags["--signer-workflow"] == REPOSITORY + "/.github/workflows/rule15-helper.yml"
    assert flags["--source-ref"] == "refs/heads/main" and flags["--predicate-type"] == activation["predicate_type"]
    assert "--deny-self-hosted-runners" in args and "--bundle" not in args


def test_a_statement_of_another_kind_or_for_another_head_is_not_usable(policy: dict, activation: dict, tmp_path: Path) -> None:
    row = make_row(policy)
    for bad in (entry_for(row, activation, predicate_type="https://slsa.dev/provenance/v1"),
                entry_for(row, activation, subject_head="e" * 40)):
        items = verify.verified_attestations(REPOSITORY, activation, HEAD, tmp_path, FakeGh(entries=[bad]))
        assert items[0]["cert_problems"]
        assert decide(policy, activation, items)["blocked"] is True


def test_evidence_the_repository_does_not_hold_is_no_evidence(policy: dict, activation: dict, tmp_path: Path) -> None:
    subject = runner.sha256_hex(runner.head_subject(HEAD))
    # A row that a lane shows, relays or posts is never read: only the store's listing is.
    assert verify.count_listed_attestations(REPOSITORY, subject, FakeGh(listed=None)) == 0
    assert verify.count_listed_attestations(REPOSITORY, subject, FakeGh(listed=3)) == 3
    with pytest.raises(verify.VerifyError):
        verify.count_listed_attestations(REPOSITORY, subject, FakeGh(listed=-1))
    # Listed, and nothing verifies for the pinned identity: no row, and the caller counts it as unverified.
    assert verify.verified_attestations(REPOSITORY, activation, HEAD, tmp_path, FakeGh(verify_code=1)) == []


def test_environment_must_serve_the_default_branch_alone_with_the_activated_settings(activation: dict) -> None:
    settings = verify.environment_settings(ENVIRONMENT, BRANCH_POLICIES)
    assert verify.environment_problems(settings, activation) == []
    # A field that grants nothing does not change the digest.
    noisy = dict(ENVIRONMENT, updated_at="2027-01-01T00:00:00Z", html_url="https://example.invalid/e")
    assert verify.environment_settings_sha256(verify.environment_settings(noisy, BRANCH_POLICIES)) == ENV_SHA
    reviewer_rule = {"type": "required_reviewers", "reviewers": [{"type": "User", "reviewer": {"id": 3}}]}
    cases = {
        "a lane branch too": (ENVIRONMENT, {"branch_policies": [{"name": "main", "type": "branch"},
                                                                {"name": "fable-5/*", "type": "branch"}]}),
        "any protected branch": (dict(ENVIRONMENT, deployment_branch_policy={"protected_branches": True,
                                                                             "custom_branch_policies": False}),
                                 {"branch_policies": []}),
        "no branch rule": (dict(ENVIRONMENT, deployment_branch_policy=None), {"branch_policies": []}),
        "a tag named main": (ENVIRONMENT, {"branch_policies": [{"name": "main", "type": "tag"}]}),
        "administrators bypass": (dict(ENVIRONMENT, can_admins_bypass=True), BRANCH_POLICIES),
        "another environment": (dict(ENVIRONMENT, name="production"), BRANCH_POLICIES),
        "a rule added after activation": (dict(ENVIRONMENT, protection_rules=ENVIRONMENT["protection_rules"] + [reviewer_rule]),
                                          BRANCH_POLICIES),
    }
    for name, (environment, policies) in cases.items():
        changed = verify.environment_settings(environment, policies)
        assert verify.environment_problems(changed, activation), name
        if name != "a rule added after activation":
            # Refused by its own check too, also if exactly these settings had been activated by mistake.
            mistaken = dict(activation, environment_settings_sha256=verify.environment_settings_sha256(changed))
            assert verify.environment_problems(changed, mistaken), name
    not_activated = dict(activation, environment_settings_sha256="")
    assert verify.environment_problems(settings, not_activated) == ["no environment settings are activated"]
    with pytest.raises(verify.VerifyError):
        verify.environment_settings([], BRANCH_POLICIES)


def test_environment_settings_are_read_from_the_repository() -> None:
    gh = FakeGh(environment=(ENVIRONMENT, BRANCH_POLICIES))
    settings = verify.read_environment_settings(REPOSITORY, "rule15-helper", gh)
    assert verify.environment_settings_sha256(settings) == ENV_SHA
    assert [call[-1] for call in gh.calls] == [
        f"repos/{REPOSITORY}/environments/rule15-helper",
        f"repos/{REPOSITORY}/environments/rule15-helper/deployment-branch-policies?per_page=100"]
    with pytest.raises(verify.VerifyError):
        verify.read_environment_settings(REPOSITORY, "rule15-helper", FakeGh())


def test_runner_facts_are_written_only_under_the_activated_environment(activation: dict, tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "runner.json"
    monkeypatch.setenv("GITHUB_RUN_ID", "77")
    monkeypatch.setattr(verify, "read_environment_settings",
                        lambda repository, name: verify.environment_settings(ENVIRONMENT, BRANCH_POLICIES))
    argv = ["runner-facts", "--repo-root", str(ROOT), "--repository", REPOSITORY, "--out", str(out)]
    # The file in the repository activates no environment: the job ends before anything is prepared or sent.
    with pytest.raises(verify.VerifyError, match="no environment settings are activated"):
        verify.main(argv)
    assert not out.exists()
    monkeypatch.setattr(verify, "load_activation", lambda repo_root: activation)
    assert verify.main(argv) == 0
    facts = json.loads(out.read_text(encoding="utf-8"))
    assert facts["environment_settings_sha256"] == ENV_SHA and facts["environment"] == "rule15-helper"
    assert facts["github_run_id"] == "77" and set(facts) >= {"github_workflow_sha", "github_event_name", "github_sha"}


def test_environment_mode_prints_the_digest_and_what_would_end_a_run(activation: dict, monkeypatch, capsys) -> None:
    monkeypatch.setattr(verify, "read_environment_settings",
                        lambda repository, name: verify.environment_settings(ENVIRONMENT, BRANCH_POLICIES))
    argv = ["environment", "--repo-root", str(ROOT), "--repository", REPOSITORY]
    assert verify.main(argv) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["environment_settings_sha256"] == ENV_SHA
    assert shown["problems"] == ["no environment settings are activated"]      # the file in the repository
    monkeypatch.setattr(verify, "load_activation", lambda repo_root: activation)
    assert verify.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["problems"] == []


def test_run_record_must_be_this_repositorys_run_of_the_pinned_workflow(activation: dict) -> None:
    cert = good_cert(activation)
    # GitHub's record of a run on this trigger names the head of the pull request (seen on three runs of
    # one public repository), not the default-branch commit that defined the workflow.
    record = {"path": activation["workflow_path"], "event": "pull_request_target", "head_sha": HEAD,
              "repository": REPOSITORY}
    assert cert["buildSignerDigest"] == SIGNER != HEAD
    assert verify.run_problems(record, HEAD, REPOSITORY, activation) == []
    assert verify.run_problems(None, HEAD, REPOSITORY, activation)
    for key, value in (("path", ".github/workflows/ci.yml"), ("event", "workflow_dispatch"), ("head_sha", "9" * 40),
                       ("head_sha", SIGNER), ("repository", "someone-else/example-repo")):
        assert verify.run_problems(dict(record, **{key: value}), HEAD, REPOSITORY, activation), key


def test_run_is_read_from_the_repository_by_the_id_in_the_certificate(activation: dict) -> None:
    cert = good_cert(activation)
    record = {"path": activation["workflow_path"], "event": "pull_request_target", "head_sha": HEAD,
              "repository": REPOSITORY}
    gh = FakeGh(run=record)
    assert verify.read_run(REPOSITORY, cert, gh) == record
    assert gh.calls[0][-1] == f"repos/{REPOSITORY}/actions/runs/7/attempts/1"
    # A run object that the repository does not hold is no evidence, whatever a lane shows of it.
    assert verify.read_run(REPOSITORY, cert, FakeGh(run=None)) is None
    untouched = FakeGh(run=record)
    foreign = dict(cert, runInvocationURI="https://github.com/someone-else/example-repo/actions/runs/7/attempts/1")
    assert verify.read_run(REPOSITORY, foreign, untouched) is None and untouched.calls == []
    assert verify.read_run(REPOSITORY, dict(cert, runInvocationURI="7"), untouched) is None
    with pytest.raises(verify.VerifyError):
        verify.read_run(REPOSITORY, cert, FakeGh(run="error"))


def test_check_runs_are_read_with_their_app(tmp_path: Path) -> None:
    lines = '{"name":"rule15-helper-attempt/xai","external_id":"r","app":"github-actions"}\n{"name":"unified","external_id":"","app":"github-actions"}\n'
    gh = FakeGh(runs=lines)
    assert [r["name"] for r in verify.list_check_runs(REPOSITORY, HEAD, gh)] == ["rule15-helper-attempt/xai", "unified"]
    assert "filter=all" in gh.calls[0][-1] and HEAD in gh.calls[0][-1]


def test_inconsistent_evidence_is_read_again_a_bounded_number_of_times(policy: dict, activation: dict) -> None:
    row = make_row(policy)
    late = decide(policy, activation, [], runs=attempt_runs(row))          # announced, row not listed yet
    listed = decide(policy, activation, [item(row, activation)])
    assert verify.has_anomaly(late) and not verify.has_anomaly(listed)
    reads, waits = [late, late, listed], []
    assert verify.settled(lambda: reads.pop(0), tries=4, wait_seconds=7, sleep=waits.append) is listed
    assert waits == [7, 7] and reads == []
    # An anomaly that stays is returned as it is; waiting never produces a pass.
    count = []
    stuck = verify.settled(lambda: count.append(1) or late, tries=4, wait_seconds=1, sleep=waits.append)
    assert stuck is late and len(count) == 4 and stuck["ok"] is False
    # A consistent first read is not read again, and a negative is not an anomaly to wait for.
    negative = decide(policy, activation, [item(make_row(policy, "negative"), activation)])
    for result in (listed, negative):
        calls = []
        assert verify.settled(lambda: calls.append(1) or result, sleep=lambda s: pytest.fail("no wait")) is result
        assert len(calls) == 1


# ---------------------------------------------------------------------------------------------------
# the pinned files
# ---------------------------------------------------------------------------------------------------


def test_activation_pins_the_files_of_this_checkout(activation: dict) -> None:
    drift = verify.working_tree_problems(ROOT, activation)
    assert drift == [], ("these files changed; update configs/rule15_helper_activation.json in the same change "
                         "(git hash-object -- <path>): " + ", ".join(drift))
    assert set(activation["files"]) == {".github/workflows/rule15-helper.yml", "tools/rule15_helper_runner.py",
                                        "tools/rule15_helper_verify.py", "configs/rule15_helper_policy.json",
                                        "configs/rule15_helper_prompt_template.txt"}


def test_activation_manifest_refuses_loose_shapes(activation: dict) -> None:
    verify.validate_activation(copy.deepcopy(activation))
    for mutate in (lambda a: a.update(extra=1), lambda a: a.update(trigger=""),
                   lambda a: a["files"].pop(a["workflow_path"]), lambda a: a["files"].update({"tools/x.py": "abc"}),
                   lambda a: a.update(schema="other")):
        broken = copy.deepcopy(activation)
        mutate(broken)
        with pytest.raises(verify.VerifyError):
            verify.validate_activation(broken)


def test_signer_commit_must_hold_exactly_the_activated_files(tmp_path: Path) -> None:
    if not shutil.which("git"):
        pytest.skip("git is not available")
    source = tmp_path / "source"
    (source / "tools").mkdir(parents=True)
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(source), "-c", "core.autocrlf=false", *args], capture_output=True,
                              text=True, env=env, check=True).stdout.strip()

    git("init", "--quiet")
    git("config", "uploadpack.allowAnySHA1InWant", "true")
    (source / "tools" / "a.py").write_bytes(b"A = 1\n")
    (source / "wf.yml").write_bytes(b"on: pull_request_target\n")
    git("add", "-A")
    git("commit", "--quiet", "-m", "one")
    first = git("rev-parse", "HEAD")
    pinned = {"workflow_path": "wf.yml",
              "files": {"tools/a.py": git_blob_id(b"A = 1\n"), "wf.yml": git_blob_id(b"on: pull_request_target\n")}}
    (source / "tools" / "a.py").write_bytes(b"A = 2\n")
    git("commit", "--quiet", "-am", "two")
    second = git("rev-parse", "HEAD")
    bare = tmp_path / "evidence.git"
    runner.fetch_commits(bare, source.as_uri(), [second])
    assert verify.signer_is_current(bare, source.as_uri(), first, pinned) is True
    assert verify.signer_is_current(bare, source.as_uri(), second, pinned) is False
    assert verify.signer_is_current(bare, source.as_uri(), "main", pinned) is False
    assert verify.signer_is_current(bare, source.as_uri(), "9" * 40, pinned) is False


# ---------------------------------------------------------------------------------------------------
# the workflow file
# ---------------------------------------------------------------------------------------------------


def test_workflow_takes_its_definition_from_the_default_branch_only(activation: dict) -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"(?m)^  (\w+):", triggers) == ["pull_request_target"]
    assert "\npermissions: {}\n" in text
    # It never checks out the pull request: every checkout names the commit the run is defined by.
    assert re.findall(r"(?m)^\s+ref: (.+)$", text) == ["${{ github.sha }}", "${{ github.sha }}"]
    assert "persist-credentials: true" not in text and "pull_request.head.ref" not in text
    # Only the pinned files and their manifest are on the runner, in both jobs.
    listed = re.findall(r"(?m)^          sparse-checkout: \|\n((?:            /.*\n)+)", text)
    wanted = sorted(["/" + path for path in activation["files"]] + ["/" + verify.ACTIVATION_PATH])
    assert len(listed) == 2 and all(sorted(block.split()) == wanted for block in listed), listed
    assert text.count("sparse-checkout-cone-mode: false") == 2
    # The environment is checked before earlier rows are read, and both before anything is prepared.
    assert text.index("verify.py runner-facts ") < text.index("verify.py prior ") < text.index("runner.py prepare ")
    # Event text reaches a shell only through environment variables.
    for block in re.findall(r"(?ms)^        run: \|\n(.*?)(?=^      - |^  \w|\Z)", text):
        assert "${{" not in block, block[:80]


def test_workflow_uses_each_context_only_where_github_provides_it() -> None:
    """GitHub rejects the whole file when a context is used where it does not exist (seen on the first push:
    the runner context in a job-level env block). Job-level and workflow-level env may use github, needs,
    strategy, matrix, vars, secrets and inputs only; a job-level if may not use secrets, env, steps or runner."""
    text = WORKFLOW.read_text(encoding="utf-8")
    blocks = re.findall(r"(?m)^(?:    )?env:\n((?:(?:    )?  \S.*\n)+)", text)
    assert len(blocks) == 3, len(blocks)                                 # workflow level and the two jobs
    for block in blocks:
        for context in re.findall(r"\$\{\{\s*(?:contains\()?([a-z]+)[.]", block):
            assert context in {"github", "needs", "strategy", "matrix", "vars", "secrets", "inputs"}, (context, block)
    for condition in re.findall(r"(?ms)^    if: >-\n(.*?)^    runs-on:", text):
        assert not re.search(r"\b(secrets|env|steps|runner|job)[.]", condition), condition
    # The work directory comes from the runner's own variable, set in a step.
    assert text.count('run: echo "WORK=${RUNNER_TEMP}/rule15" >> "$GITHUB_ENV"') == 2


def test_workflow_pins_every_action_and_matches_the_activation_manifest(activation: dict) -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    uses = re.findall(r"(?m)^\s+uses: (\S+)", text)
    assert len(uses) == 4 and all(re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", u) for u in uses), uses
    assert f"PREDICATE_TYPE: {activation['predicate_type']}\n" in text
    assert f"name: {activation['seat_check_name']}\n" in text
    assert f"environment: {activation['environment']}\n" in text
    assert f'name="{activation["attempt_check_prefix"]}' in text
    assert f"'{activation['claim_label']}'" in text
    assert f"'{activation['request_label_prefix']}xai'" in text and f"'{activation['request_label_prefix']}google'" in text


def test_workflow_gives_the_provider_keys_to_the_review_job_only(activation: dict) -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    review, seat = text.split("\n  seat:\n", 1)
    assert "secrets." in review and "secrets." not in seat
    assert "id-token: write" in review and "attestations: write" in review
    assert "write" not in seat.split("    steps:", 1)[0]
    # Nothing is sent before the operator's activation setting, and only for pull requests into the default branch.
    review_if = review.split("    if: >-", 1)[1].split("    runs-on:", 1)[0]
    assert "vars.RULE15_HELPER_ENABLED == 'true' &&" in review_if
    assert "github.event.pull_request.head.repo.full_name == github.repository &&" in review_if
    assert "github.event.pull_request.base.ref == github.event.repository.default_branch" in review_if
    assert "||" not in review_if.replace("== 'rule15-helper:xai' || github.event.label.name == 'rule15-helper:google'", "")
    # Each provider key reaches only the two steps that need it, and only for its own provider.
    for provider, name in (("xai", "RULE15_HELPER_XAI_API_KEY"), ("google", "RULE15_HELPER_GOOGLE_API_KEY")):
        assert review.count(f"{name}: ${{{{ steps.facts.outputs.provider == '{provider}' && secrets.{name} || '' }}}}") == 2
    assert review.count("secrets.") == 4
    # The repository token is given to the steps that call the API, never to a whole job.
    for block in re.findall(r"(?m)^    env:\n((?:      \S.*\n)+)", text):
        assert "GH_TOKEN" not in block, block
    for step in ("Runner files are the activated ones", "Prepare (nothing is sent)", "Send the request once"):
        body = text.split(f"      - name: {step}\n", 1)[1].split("      - name: ", 1)[0]
        assert "GH_TOKEN" not in body and "github.token" not in body, step
    # One request at a time for one provider and one head commit, whichever pull request asked.
    assert not re.search(r"(?m)^concurrency:", text)
    assert ("    concurrency:\n      group: rule15-helper-${{ github.event.label.name }}-"
            "${{ github.event.pull_request.head.sha }}\n      cancel-in-progress: false\n") in review
    # The seat job is never skipped (a skipped job counts as a passed check) and never decides the claim or
    # the switch by itself: both go to the verifier, which has no default for either.
    assert "\n    if: always()\n" in seat and "if: >-" not in seat
    assert "LABELLED: ${{ contains(github.event.pull_request.labels.*.name, 'rule15-autonomous') }}" in seat
    assert "SWITCH: ${{ vars.RULE15_HELPER_ENABLED }}" in seat
    assert 'if [ "$LABELLED" = "true" ]; then claimed=true; else claimed=auto; fi' in seat
    assert 'if [ "$SWITCH" = "true" ]; then enabled=true; else enabled=false; fi' in seat
    assert '--claimed "$claimed" --enabled "$enabled"' in seat and "pull-requests: read" in seat
    # The answer is not shown in the run log before the row is attested.
    assert text.index("uses: actions/attest@") < text.index('output[title]=helper attempt: ${outcome}')


# ---------------------------------------------------------------------------------------------------
# fixes after the first defect read (2026-11-29)
# ---------------------------------------------------------------------------------------------------


def test_a_row_with_a_field_of_the_wrong_type_is_unusable_and_never_raises(policy: dict, activation: dict) -> None:
    for key, value in (("provider", ["xai"]), ("request_sha256", ["r"]), ("runner", "github-hosted"),
                       ("http_status", 200.0), ("refusals", "x"), ("attempt", True), ("model", None),
                       ("diff_bytes", "12"), ("sent", 1)):
        row = make_row(policy)
        row[key] = value
        assert verify.row_shape_problems(row) == ["row has a field of the wrong type"], key
        result = decide(policy, activation, [item(row, activation)], runs=[])
        assert result["blocked"] is True and result["counted_platforms"] == [] and result["ok"] is False, key
        prior = verify.prior_from_evidence(policy=policy, activation=activation, head=HEAD,
                                           verified=[item(row, activation)], unverified=0, check_runs=[])
        assert prior["rows"] == [] and prior["anomalies"], key


def test_a_malformed_verification_entry_is_an_unusable_row_not_a_crash(policy: dict, activation: dict, tmp_path: Path) -> None:
    for bad in ({"verificationResult": {"statement": None, "signature": None}},
                {"verificationResult": None}, "text", None,
                {"verificationResult": {"statement": {"subject": "x", "predicate": 3}, "signature": {"certificate": []}}},
                {"verificationResult": {"statement": {"subject": [None, {"digest": None}, {"digest": {"sha256": 7}}]}}}):
        items = verify.verified_attestations(REPOSITORY, activation, HEAD, tmp_path, FakeGh(entries=[bad]))
        assert len(items) == 1 and items[0]["cert_problems"] and items[0]["cert"] == {}, bad
        assert decide(policy, activation, items, runs=[])["blocked"] is True


def test_the_claim_belongs_to_the_commit_not_to_one_pull_request(activation: dict) -> None:
    label = activation["claim_label"]

    def listing(*pulls: dict) -> FakeGh:
        return FakeGh(runs="".join(json.dumps(pull) + "\n" for pull in pulls))

    mine = {"state": "open", "head": HEAD, "labels": ["documentation"]}
    sibling = {"state": "open", "head": HEAD, "labels": ["x", label]}
    gh = listing(mine, sibling)
    # This pull request does not carry the label; another open one at the same commit does.
    assert verify.claimed_by_open_pull_request(REPOSITORY, HEAD, label, gh) is True
    assert gh.calls[0][-1] == f"repos/{REPOSITORY}/commits/{HEAD}/pulls?per_page=100" and "--paginate" in gh.calls[0]
    for others in ((mine,), (dict(sibling, state="closed"),), (dict(sibling, head="e" * 40),), ()):
        assert verify.claimed_by_open_pull_request(REPOSITORY, HEAD, label, listing(*others)) is False, others
    # A listing that cannot be read is never read as "not claimed".
    with pytest.raises(verify.VerifyError):
        verify.claimed_by_open_pull_request(REPOSITORY, HEAD, label, lambda args: (1, "", "gh: Server Error (HTTP 502)"))
    for unreadable in ('{"state": "open"}\n', "not json\n", '{"state": "open", "head": "x", "labels": 5}\n'):
        with pytest.raises(verify.VerifyError):
            verify.claimed_by_open_pull_request(REPOSITORY, HEAD, label, FakeGh(runs=unreadable))


def test_with_the_switch_off_no_seat_is_counted_whatever_rows_exist(policy: dict, activation: dict) -> None:
    row = make_row(policy)

    def decided(*, claimed: bool, enabled: bool) -> dict:
        return verify.evaluate(policy=policy, policy_sha256=POLICY_SHA, activation=activation, base=BASE, head=HEAD,
                               manifest_sha256=MANIFEST, verified=[item(row, activation)], unverified=0,
                               check_runs=attempt_runs(row), claimed=claimed, enabled=enabled)

    on = decided(claimed=True, enabled=True)
    assert (on["ok"], on["enabled"], on["counted_platforms"]) == (True, True, ["xAI"])
    off = decided(claimed=True, enabled=False)
    assert off["seats"]["xai"]["state"] == "pass"            # the row is still shown as what it is
    assert (off["ok"], off["enabled"], off["counted_platforms"]) == (False, False, [])
    assert decided(claimed=False, enabled=False)["ok"] is True
    assert "off (no seat is counted)" in verify.summary_markdown(off)


CHECK = ["check", "--repo-root", str(ROOT), "--repository", REPOSITORY, "--remote-url", "https://host.invalid/r.git",
         "--base", BASE, "--head", HEAD]


def test_check_has_no_default_for_the_claim_or_the_switch(tmp_path: Path) -> None:
    for given in (["--enabled", "true"], ["--claimed", "true"], ["--claimed", "auto"], []):
        with pytest.raises(SystemExit) as stop:
            verify.main(CHECK + ["--work-dir", str(tmp_path)] + given)
        assert stop.value.code == 2, given


def test_check_never_fails_an_unclaimed_head_and_fails_a_claimed_one_closed(activation: dict, tmp_path: Path,
                                                                            monkeypatch) -> None:
    out = tmp_path / "seat.json"
    argv = CHECK + ["--work-dir", str(tmp_path / "work"), "--out", str(out)]
    monkeypatch.setattr(verify, "load_activation", lambda repo_root: activation)
    monkeypatch.setattr(verify, "working_tree_problems", lambda repo_root, activation: [])

    def must_not_read(*args, **kwargs):
        raise AssertionError("the evidence must not be read")

    def unreadable(*args, **kwargs):
        raise runner.RunnerError("git fetch failed with exit 128")

    # Nobody claims and the switch is off: ok, and nothing is fetched or read.
    monkeypatch.setattr(verify, "claimed_by_open_pull_request", lambda repository, head, label: False)
    monkeypatch.setattr(runner, "fetch_commits", must_not_read)
    assert verify.main(argv + ["--claimed", "auto", "--enabled", "false"]) == 0
    seat = json.loads(out.read_text(encoding="utf-8"))
    assert (seat["ok"], seat["claimed"], seat["counted_platforms"], seat["unread"]) == (True, False, [], "the helper switch is off")
    # Nobody claims, the switch is on, the repository cannot be read: reported, not failed.
    monkeypatch.setattr(runner, "fetch_commits", unreadable)
    assert verify.main(argv + ["--claimed", "auto", "--enabled", "true"]) == 0
    seat = json.loads(out.read_text(encoding="utf-8"))
    assert seat["unread"] == "RunnerError" and seat["counted_platforms"] == [] and "not read" in verify.summary_markdown(seat)
    # Another open pull request at this commit claims: the same unreadable repository now fails closed.
    monkeypatch.setattr(verify, "claimed_by_open_pull_request", lambda repository, head, label: True)
    with pytest.raises(runner.RunnerError):
        verify.main(argv + ["--claimed", "auto", "--enabled", "true"])
    # So does the label on this pull request, with the switch on or off.
    monkeypatch.setattr(verify, "claimed_by_open_pull_request", must_not_read)
    for switch in ("true", "false"):
        with pytest.raises(runner.RunnerError):
            verify.main(argv + ["--claimed", "true", "--enabled", switch])
    # A claim that cannot be read is never "not claimed".
    def no_listing(repository, head, label):
        raise verify.VerifyError("the pull requests of the head commit could not be listed")

    monkeypatch.setattr(verify, "claimed_by_open_pull_request", no_listing)
    with pytest.raises(verify.VerifyError):
        verify.main(argv + ["--claimed", "auto", "--enabled", "false"])


def test_check_counts_an_attested_pass_only_while_the_switch_is_on(policy: dict, activation: dict, tmp_path: Path,
                                                                    monkeypatch) -> None:
    row, out = make_row(policy), tmp_path / "seat.json"
    argv = CHECK + ["--work-dir", str(tmp_path / "work"), "--out", str(out), "--claimed", "true"]
    rendered = []
    monkeypatch.setattr(verify, "load_activation", lambda repo_root: activation)
    monkeypatch.setattr(verify, "working_tree_problems", lambda repo_root, activation: [])
    monkeypatch.setattr(runner, "load_policy", lambda path: (policy, POLICY_SHA))
    monkeypatch.setattr(runner, "fetch_commits", lambda repo, url, commits: None)
    monkeypatch.setattr(runner, "read_entries", lambda repo, base, head: CHANGE["entries"])
    monkeypatch.setattr(runner, "read_change", lambda *args: rendered.append(args))
    monkeypatch.setattr(verify, "gather", lambda *args, **kwargs: ([item(row, activation)], 0, attempt_runs(row)))
    assert verify.main(argv + ["--enabled", "true"]) == 0
    seat = json.loads(out.read_text(encoding="utf-8"))
    assert seat["counted_platforms"] == ["xAI"] and seat["change_manifest_sha256"] == MANIFEST
    assert verify.main(argv + ["--enabled", "false"]) == 1
    assert json.loads(out.read_text(encoding="utf-8"))["counted_platforms"] == []
    assert rendered == []            # the seat is decided from the two trees; no diff is rendered for it


def test_the_scripts_run_no_file_beside_them_except_the_pinned_runner(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("rule15_helper_runner.py", "rule15_helper_verify.py"):
        shutil.copyfile(ROOT / "tools" / name, tools / name)
    marker = tmp_path / "ran.txt"
    planted = f"open({str(marker)!r}, 'w').write('x')\nraise SystemExit(9)\n"
    # Names of standard modules that the two scripts import. A file of such a name beside them must not run.
    for name in ("hashlib.py", "base64.py", "json.py", "email.py", "datetime.py", "tempfile.py", "argparse.py"):
        (tools / name).write_text(planted, encoding="utf-8")
    for script in ("rule15_helper_verify.py", "rule15_helper_runner.py"):
        done = subprocess.run([sys.executable, "-I", str(tools / script), "--help"], capture_output=True, text=True,
                              timeout=120, check=False)
        assert done.returncode == 0 and "--repo-root" in done.stdout, (script, done.stderr[-400:])
        assert not marker.exists(), script
