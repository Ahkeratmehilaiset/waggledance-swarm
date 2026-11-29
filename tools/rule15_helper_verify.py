"""Rule 15 helper verifier: decides from repository-held evidence whether a helper seat is filled.

Status: BUILD PART, INACTIVE. Rule 15 is not in force. Contract: docs/architecture/RULE15_HELPER_RUNNER_V1.md.

It runs in the job `rule15-helper-seat` of `.github/workflows/rule15-helper.yml` (a required check once the
rule is active) and in the review job before a request is sent. As evidence of a helper answer it never
trusts a file, a comment, a label, a commit status or anything a lane host shows. (The claim label is read
for one purpose only: to decide whether a pass is required at this head. It can demand a pass and can never
stand in for one.) A helper row counts only when all of this holds:

1. GitHub's attestation store lists it under the head's subject digest, and `gh attestation verify`
   accepts its signature for this repository, for the pinned workflow path, signed from the default branch
   on a GitHub-hosted runner.
2. The signing certificate (issued from the run's own identity token, not writable by the workflow) shows
   the default branch, the trigger and a run of this repository.
3. For a pass: at the signing commit every pinned runner file is byte for byte the activated one; the
   repository still holds the run that signed it, and that run's record names this head; the row binds
   this base, this head and the change manifest that the verifier computed itself; the policy and the
   template are the current ones; and the verdict line is exact.
4. The second record agrees: every attempt that the runner announced as a check run on the head commit has
   its attested row, and every sent row has its check run. A missing counterpart is an anomaly.

A negative from the pinned workflow path on the default branch is kept whatever the runner revision was.
One negative, or one anomaly, leaves every helper seat at that head unfilled.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

if __package__:  # imported as a module of the package (the tests)
    from . import rule15_helper_runner as runner
else:
    # Run as a script. The runner is loaded from the one file beside this one and the import path is left
    # as it is: adding this directory to it would let any file here with the name of a standard module
    # (hashlib.py, json.py) run in its place, and only the two scripts are pinned.
    _spec = importlib.util.spec_from_file_location("rule15_helper_runner",
                                                   Path(__file__).resolve().parent / "rule15_helper_runner.py")
    runner = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = runner
    _spec.loader.exec_module(runner)

ACTIVATION_SCHEMA = "wd.rule15.helper-activation.v1"
SEAT_SCHEMA = "wd.rule15.helper-seat.v1"
ACTIVATION_PATH = "configs/rule15_helper_activation.json"
_ACTIVATION_KEYS = {"schema", "default_branch", "workflow_path", "trigger", "predicate_type", "claim_label",
                    "request_label_prefix", "attempt_check_prefix", "seat_check_name", "environment",
                    "environment_settings_sha256", "files"}
_ROW_KEYS = {"schema", "provider", "platform", "api", "endpoint", "model", "base", "head",
             "change_manifest_sha256", "changed_paths", "diff_sha256", "diff_bytes", "policy_sha256",
             "template_sha256", "request_sha256", "attempt", "outcome", "refusal_class", "reason", "refusals",
             "sent", "http_status", "response_sha256", "response_bytes", "response_model", "verdict_line",
             "started_utc", "finished_utc", "runner"}
RUN_URI = re.compile(r"https://github[.]com/([^/]+/[^/]+)/actions/runs/([0-9]+)/attempts/([0-9]+)")
RUNNER_FACT_KEYS = ("GITHUB_REPOSITORY", "GITHUB_WORKFLOW_REF", "GITHUB_WORKFLOW_SHA", "GITHUB_RUN_ID",
                    "GITHUB_RUN_ATTEMPT", "GITHUB_EVENT_NAME", "GITHUB_REF", "GITHUB_SHA", "GITHUB_ACTOR")
MAX_ATTESTATIONS = 100
SETTLE_TRIES = 4
SETTLE_WAIT_SECONDS = 15.0


class VerifyError(RuntimeError):
    """The evidence could not be read; the caller fails closed."""


def validate_activation(activation: object) -> dict:
    if not isinstance(activation, dict) or set(activation) != _ACTIVATION_KEYS:
        raise VerifyError("activation manifest does not have exactly the expected keys")
    if activation["schema"] != ACTIVATION_SCHEMA:
        raise VerifyError("activation manifest has another schema")
    for key in sorted(_ACTIVATION_KEYS - {"schema", "files", "environment_settings_sha256"}):
        if not isinstance(activation[key], str) or not activation[key]:
            raise VerifyError(f"activation manifest: {key} must be a non-empty string")
    settings_digest = activation["environment_settings_sha256"]
    if not isinstance(settings_digest, str) or (settings_digest and not runner.SHA256_HEX.fullmatch(settings_digest)):
        raise VerifyError("activation manifest: environment_settings_sha256 must be empty (not activated) or a sha256")
    files = activation["files"]
    if not isinstance(files, dict) or not files:
        raise VerifyError("activation manifest: files must be a non-empty object")
    for path, blob in files.items():
        if runner.path_shape_problem(path) or not isinstance(blob, str) or not runner.COMMIT_ID.fullmatch(blob):
            raise VerifyError("activation manifest: files must map plain paths to full Git blob ids")
    if activation["workflow_path"] not in files:
        raise VerifyError("activation manifest: the workflow file itself must be pinned")
    return activation


def load_activation(repo_root: Path) -> dict:
    raw = (Path(repo_root) / ACTIVATION_PATH).read_bytes()
    try:
        return validate_activation(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, VerifyError):
            raise
        raise VerifyError("activation manifest is not UTF-8 JSON") from exc


# --------------------------------------------------------------------------------------------------
# pure checks
# --------------------------------------------------------------------------------------------------


def certificate_problems(cert: object, repository: str, activation: dict) -> list[str]:
    """Problems of a signing certificate summary (as `gh attestation verify --format json` prints it)."""
    if not isinstance(cert, dict):
        return ["no certificate"]
    branch_ref = "refs/heads/" + activation["default_branch"]
    want = {"sourceRepositoryURI": "https://github.com/" + repository,
            "sourceRepositoryRef": branch_ref,
            "buildSignerURI": f"https://github.com/{repository}/{activation['workflow_path']}@{branch_ref}",
            "buildTrigger": activation["trigger"],
            "runnerEnvironment": "github-hosted"}
    problems = [f"certificate {key} is not the expected value" for key, value in want.items() if cert.get(key) != value]
    if not runner.COMMIT_ID.fullmatch(str(cert.get("buildSignerDigest", ""))):
        problems.append("certificate has no signer commit")
    if not str(cert.get("runInvocationURI", "")).startswith(f"https://github.com/{repository}/actions/runs/"):
        problems.append("certificate does not name a run of this repository")
    return problems


def environment_settings(environment: object, branch_policies: object) -> dict:
    """The settings of the runner's environment that decide which runs reach its secrets. Pure.

    Takes the two API answers (the environment, and its deployment branch policies) and keeps only the
    fields that grant or limit access, so that an unrelated field such as a timestamp never changes the digest.
    """
    if not isinstance(environment, dict) or not isinstance(branch_policies, dict):
        raise VerifyError("the environment settings are not readable")
    rules = []
    for rule in environment.get("protection_rules") or []:
        if not isinstance(rule, dict):
            raise VerifyError("the environment settings are not readable")
        kept = {key: rule[key] for key in ("type", "wait_timer", "prevent_self_review") if key in rule}
        if "reviewers" in rule:
            kept["reviewers"] = sorted(f"{r.get('type')}:{(r.get('reviewer') or {}).get('id')}" for r in rule["reviewers"])
        rules.append(kept)
    branch_policy = environment.get("deployment_branch_policy") or {}
    return {"name": environment.get("name"),
            "can_admins_bypass": environment.get("can_admins_bypass"),
            "protected_branches": branch_policy.get("protected_branches"),
            "custom_branch_policies": branch_policy.get("custom_branch_policies"),
            "protection_rules": sorted(rules, key=lambda rule: json.dumps(rule, sort_keys=True)),
            "branch_policies": sorted(f"{p.get('type', 'branch')}:{p.get('name')}"
                                      for p in branch_policies.get("branch_policies") or [])}


def environment_settings_sha256(settings: dict) -> str:
    return runner.sha256_hex(runner.canonical_json(settings))


def environment_problems(settings: dict, activation: dict) -> list[str]:
    """Why a request may not be sent with these environment settings. Pure."""
    problems = []
    if settings["name"] != activation["environment"]:
        problems.append("the settings are those of another environment")
    if (settings["custom_branch_policies"] is not True or settings["protected_branches"] is not False
            or settings["branch_policies"] != ["branch:" + activation["default_branch"]]):
        problems.append("the environment does not limit its secrets to the default branch alone")
    if settings["can_admins_bypass"] is not False:
        problems.append("administrators can bypass the protection of the environment")
    if not activation["environment_settings_sha256"]:
        problems.append("no environment settings are activated")
    elif environment_settings_sha256(settings) != activation["environment_settings_sha256"]:
        problems.append("the environment settings are not the activated ones")
    return problems


def run_problems(run: object, head: str, repository: str, activation: dict) -> list[str]:
    """Why the repository's own record of a workflow run does not back a row that the run signed. Pure.

    The record of a run on this trigger names the head commit of the pull request as its `head_sha` (seen
    on three runs of one public repository), not the default-branch commit that defined the workflow; that
    commit is in the signing certificate. So the record must name the head that the row is about.
    """
    if not isinstance(run, dict):
        return ["the repository does not hold the workflow run that signed the row"]
    want = {"path": activation["workflow_path"], "event": activation["trigger"],
            "head_sha": head, "repository": repository}
    return [f"the workflow run's {key} is not the expected value" for key, value in want.items() if run.get(key) != value]


_ROW_TEXT_KEYS = ("schema", "provider", "platform", "api", "endpoint", "model", "base", "head",
                  "change_manifest_sha256", "diff_sha256", "policy_sha256", "template_sha256", "request_sha256",
                  "outcome", "refusal_class", "reason", "response_sha256", "response_model", "verdict_line",
                  "started_utc", "finished_utc")
_ROW_NUMBER_KEYS = ("changed_paths", "diff_bytes", "attempt", "http_status", "response_bytes")


def row_shape_problems(row: object) -> list[str]:
    if not isinstance(row, dict) or set(row) != _ROW_KEYS:
        return ["row does not have exactly the expected keys"]
    if (not all(isinstance(row[key], str) for key in _ROW_TEXT_KEYS)
            or not all(isinstance(row[key], int) and not isinstance(row[key], bool) for key in _ROW_NUMBER_KEYS)
            or not isinstance(row["sent"], bool) or not isinstance(row["refusals"], list)
            or not isinstance(row["runner"], dict)):
        return ["row has a field of the wrong type"]
    problems = []
    if row["schema"] != runner.ROW_SCHEMA:
        problems.append("row has another schema")
    if row["outcome"] not in runner.OUTCOMES:
        problems.append("row has an unknown outcome")
    for key in ("base", "head"):
        if not runner.COMMIT_ID.fullmatch(str(row[key])):
            problems.append(f"row {key} is not a full commit id")
    for key in ("change_manifest_sha256", "diff_sha256", "policy_sha256", "template_sha256"):
        if not runner.SHA256_HEX.fullmatch(str(row[key])):
            problems.append(f"row {key} is not a sha256")
    if row["sent"] != (row["outcome"] != "refused") or row["sent"] != (row["attempt"] >= 1):
        problems.append("row sent, attempt and outcome disagree")
    return problems


def pass_problems(item: dict, *, policy: dict, policy_sha256: str, activation: dict, base: str, head: str,
                  manifest_sha256: str) -> list[str]:
    """Why a verified row with outcome "pass" does not fill the seat for this base and head."""
    row, problems = item["row"], []
    provider = policy["providers"][row["provider"]]
    if not item["signer_current"]:
        problems.append("the runner files at the signing commit are not the activated ones")
    problems += item.get("run_problems", ["the workflow run that signed the pass was not read"])
    facts = row["runner"]
    if (not activation["environment_settings_sha256"]
            or facts.get("environment_settings_sha256") != activation["environment_settings_sha256"]):
        problems.append("the pass was not produced under the activated environment settings")
    if row["base"] != base:
        problems.append("the pass is for another base")
    if row["head"] != head:
        problems.append("the pass is for another head")
    if row["change_manifest_sha256"] != manifest_sha256:
        problems.append("the pass binds another change manifest")
    if row["policy_sha256"] != policy_sha256 or row["template_sha256"] != policy["template_sha256"]:
        problems.append("the pass was produced under another policy or template")
    if (row["platform"], row["api"], row["endpoint"], row["model"]) != (
            provider["platform"], provider["api"], provider["endpoint"], provider["model"]) or not provider["model"]:
        problems.append("the pass names another provider configuration")
    if row["response_model"] != provider["model"]:
        problems.append("the answering model is not the configured one")
    if row["verdict_line"] != runner.expected_verdict_lines(head, row["diff_sha256"])["pass"]:
        problems.append("the verdict line does not quote this head and the sent diff")
    if not runner.SHA256_HEX.fullmatch(str(row["response_sha256"])) or row["http_status"] != 200:
        problems.append("the pass has no recorded response")
    expected_request = runner.sha256_hex(runner.canonical_json({
        "provider": row["provider"], "platform": provider["platform"], "api": provider["api"],
        "endpoint": provider["endpoint"], "model": provider["model"], "policy_sha256": policy_sha256,
        "template_sha256": policy["template_sha256"], "generation": policy["generation"], "base": base,
        "head": head, "change_manifest_sha256": manifest_sha256, "diff_sha256": row["diff_sha256"],
        "diff_bytes": row["diff_bytes"]}))
    if row["request_sha256"] != expected_request:
        problems.append("the request digest does not match the recorded request")
    return problems


def evidence_of(item: dict) -> dict:
    """What a receipt can cite for one substantive row: where it came from and what it binds."""
    row, cert = item["row"], item.get("cert") or {}
    return {"outcome": row["outcome"], "run": cert.get("runInvocationURI", ""),
            "signer_commit": cert.get("buildSignerDigest", ""),
            "row_sha256": runner.sha256_hex(runner.canonical_json(row)), "request_sha256": row["request_sha256"],
            "response_sha256": row["response_sha256"], "model": row["response_model"],
            "diff_sha256": row["diff_sha256"], "diff_bytes": row["diff_bytes"]}


def evaluate(*, policy: dict, policy_sha256: str, activation: dict, base: str, head: str, manifest_sha256: str,
             verified: list[dict], unverified: int, check_runs: list[dict], claimed: bool,
             enabled: bool = True) -> dict:
    """Decide the helper seats at one base and head. Pure.

    verified: rows that `gh attestation verify` accepted, each {"row", "cert_problems", "signer_current"}.
    unverified: how many attestations the store lists for the head subject beyond the verified ones.
    check_runs: check runs on the head commit, each {"name", "external_id", "app"}.
    claimed: some open pull request at this head claims an autonomous release.
    enabled: the operator's switch for the helper route is on. With the switch off no seat is counted,
             whatever rows exist: the one switch stops requests and the use of earlier answers alike.
    """
    anomalies: list[str] = []
    if unverified:
        anomalies.append(f"{unverified} attestation(s) under the head subject do not verify for the pinned runner")
    rows = []
    for item in verified:
        problems = list(item.get("cert_problems", [])) + row_shape_problems(item.get("row"))
        if problems:
            anomalies.append("a listed row is not usable: " + problems[0])
        elif item["row"]["head"] != head:
            anomalies.append("a row under this head's subject names another head")
        else:
            rows.append(item)
    prefix = activation["attempt_check_prefix"]
    seats: dict[str, dict] = {}
    for key, provider in policy["providers"].items():
        mine = [item for item in rows if item["row"]["provider"] == key]
        substantive = [item for item in mine if item["row"]["outcome"] in runner.SUBSTANTIVE]
        seat = {"platform": provider["platform"], "state": "open", "reason": "no substantive answer at this head",
                "rows": len(mine), "evidence": [evidence_of(item) for item in substantive]}
        announced: dict[str, int] = {}
        for run in check_runs:
            if run.get("app") == "github-actions" and run.get("name") == prefix + key:
                request = str(run.get("external_id", ""))
                announced[request] = announced.get(request, 0) + 1
        recorded: dict[str, int] = {}
        for item in mine:
            if item["row"]["sent"]:
                request = item["row"]["request_sha256"]
                recorded[request] = recorded.get(request, 0) + 1
        if announced != recorded:
            seat.update(state="anomaly", reason="announced attempts and attested rows do not match")
        elif any(item["row"]["outcome"] == "negative" for item in substantive):
            seat.update(state="negative", reason="the helper answered negative at this head")
        elif len(substantive) > 1:
            seat.update(state="anomaly", reason="more than one substantive answer at this head")
        elif substantive and substantive[0]["row"]["outcome"] == "invalid":
            seat.update(state="open", reason="the answer at this head was not a valid verdict; it is final")
        elif substantive:
            problems = pass_problems(substantive[0], policy=policy, policy_sha256=policy_sha256,
                                     activation=activation, base=base,
                                     head=head, manifest_sha256=manifest_sha256)
            if problems:
                seat.update(state="open", reason="a pass exists and does not count: " + problems[0])
            else:
                seat.update(state="pass", reason="explicit pass at this base and head")
        seats[key] = seat
    unknown = sorted({item["row"]["provider"] for item in rows} - set(policy["providers"]))
    if unknown:
        anomalies.append("rows name a provider that the policy does not have")
    blocked = bool(anomalies) or any(seat["state"] in ("negative", "anomaly") for seat in seats.values())
    counted = ([] if blocked or not enabled
               else sorted(seat["platform"] for seat in seats.values() if seat["state"] == "pass"))
    return {"schema": SEAT_SCHEMA, "base": base, "head": head, "change_manifest_sha256": manifest_sha256,
            "claimed": claimed, "enabled": enabled, "seats": seats, "anomalies": anomalies, "blocked": blocked,
            "counted_platforms": counted, "ok": (not claimed) or bool(counted)}


def prior_from_evidence(*, policy: dict, activation: dict, head: str, verified: list[dict], unverified: int,
                        check_runs: list[dict]) -> dict:
    """What the runner needs before it sends: earlier rows at this head and every inconsistency. Pure."""
    result = evaluate(policy=policy, policy_sha256="0" * 64, activation=activation, base="0" * 40, head=head,
                      manifest_sha256="0" * 64, verified=verified, unverified=unverified, check_runs=check_runs,
                      claimed=False)
    anomalies = list(result["anomalies"])
    anomalies += [f"{key}: {seat['reason']}" for key, seat in sorted(result["seats"].items()) if seat["state"] == "anomaly"]
    rows = [item["row"] for item in verified
            if not item.get("cert_problems") and not row_shape_problems(item.get("row")) and item["row"]["head"] == head]
    return {"rows": rows, "anomalies": anomalies}


# --------------------------------------------------------------------------------------------------
# evidence from the repository (GitHub CLI and Git; nothing from the lane host)
# --------------------------------------------------------------------------------------------------


def run_gh(args: list[str]) -> tuple[int, str, str]:
    done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", timeout=300, check=False)
    return done.returncode, done.stdout, done.stderr


def count_listed_attestations(repository: str, subject_sha256: str, gh=run_gh) -> int:
    code, out, err = gh(["api", "--paginate", "--jq", ".attestations | length",
                         f"repos/{repository}/attestations/sha256:{subject_sha256}?per_page=100"])
    if code != 0:
        if "(HTTP 404)" in err:
            return 0
        raise VerifyError("the attestation store could not be listed")
    try:
        return sum(int(line) for line in out.split())
    except ValueError as exc:
        raise VerifyError("the attestation listing is not readable") from exc


def verified_attestations(repository: str, activation: dict, head: str, work_dir: Path, gh=run_gh) -> list[dict]:
    """Rows under the head subject that `gh attestation verify` accepts for the pinned runner identity."""
    subject = Path(work_dir) / "head-subject.txt"
    subject.write_bytes(runner.head_subject(head))
    code, out, _ = gh(["attestation", "verify", str(subject), "--repo", repository,
                       "--signer-workflow", f"{repository}/{activation['workflow_path']}",
                       "--source-ref", "refs/heads/" + activation["default_branch"],
                       "--predicate-type", activation["predicate_type"], "--deny-self-hosted-runners",
                       "--limit", str(MAX_ATTESTATIONS), "--format", "json"])
    if code != 0:
        return []
    try:
        entries = json.loads(out)
    except ValueError as exc:
        raise VerifyError("the verification output is not JSON") from exc
    if not isinstance(entries, list):
        raise VerifyError("the verification output is not a list")
    def part(value: object, key: str, kind: type) -> object:
        """value[key] when value is an object and the entry has the wanted type; an empty one otherwise."""
        found = value.get(key) if isinstance(value, dict) else None
        return found if isinstance(found, kind) else kind()

    items = []
    for entry in entries:
        result = part(entry, "verificationResult", dict)
        statement = part(result, "statement", dict)
        cert = part(result, "signature", dict).get("certificate")
        digests = {part(subject, "digest", dict).get("sha256") for subject in part(statement, "subject", list)}
        digests = {digest for digest in digests if isinstance(digest, str)}
        problems = certificate_problems(cert, repository, activation)
        if statement.get("predicateType") != activation["predicate_type"]:
            problems.append("statement has another predicate type")
        if runner.sha256_hex(runner.head_subject(head)) not in digests:
            problems.append("statement does not name the head subject")
        items.append({"row": statement.get("predicate"), "cert": cert if isinstance(cert, dict) else {},
                      "cert_problems": problems, "signer_current": False,
                      "run_problems": ["the workflow run that signed the row was not read"]})
    return items


def read_environment_settings(repository: str, name: str, gh=run_gh) -> dict:
    first = gh(["api", f"repos/{repository}/environments/{name}"])
    second = gh(["api", f"repos/{repository}/environments/{name}/deployment-branch-policies?per_page=100"])
    if first[0] != 0 or second[0] != 0:
        raise VerifyError("the environment settings could not be read")
    try:
        return environment_settings(json.loads(first[1]), json.loads(second[1]))
    except ValueError as exc:
        raise VerifyError("the environment settings are not JSON") from exc


def read_run(repository: str, cert: dict, gh=run_gh) -> dict | None:
    """The repository's record of the run attempt that the certificate names, or None when it holds none."""
    match = RUN_URI.fullmatch(str(cert.get("runInvocationURI", "")))
    if not match or match.group(1) != repository:
        return None
    code, out, err = gh(["api", "--jq",
                         "{path: .path, event: .event, head_sha: .head_sha, repository: .repository.full_name}",
                         f"repos/{repository}/actions/runs/{match.group(2)}/attempts/{match.group(3)}"])
    if code != 0:
        if "(HTTP 404)" in err:
            return None
        raise VerifyError("the workflow run could not be read")
    try:
        return json.loads(out)
    except ValueError as exc:
        raise VerifyError("the workflow run record is not JSON") from exc


def list_check_runs(repository: str, head: str, gh=run_gh) -> list[dict]:
    code, out, _ = gh(["api", "--paginate", "--jq",
                       ".check_runs[] | {name: .name, external_id: .external_id, app: .app.slug}",
                       f"repos/{repository}/commits/{head}/check-runs?filter=all&per_page=100"])
    if code != 0:
        raise VerifyError("the check runs of the head commit could not be listed")
    runs = []
    for line in out.splitlines():
        if line.strip():
            try:
                runs.append(json.loads(line))
            except ValueError as exc:
                raise VerifyError("the check run listing is not readable") from exc
    return runs


def signer_is_current(bare_repo: Path, remote_url: str, signer_commit: str, activation: dict) -> bool:
    """True when every pinned runner file at the signing commit is the activated blob."""
    if not runner.COMMIT_ID.fullmatch(signer_commit):
        return False
    try:
        runner._git(bare_repo, "fetch", "--quiet", "--no-tags", "--depth=1", remote_url, signer_commit, timeout=900)
        listing = runner._git(bare_repo, "ls-tree", "-r", "-z", "--full-tree", signer_commit, "--", *sorted(activation["files"]))
    except (runner.RunnerError, OSError, subprocess.SubprocessError):
        return False
    found = {}
    for record in listing.split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            parts = meta.split()
            if len(parts) == 3 and parts[1] == b"blob":
                found[path.decode("utf-8", "replace")] = parts[2].decode("ascii")
    return found == activation["files"]


def gather(repository: str, activation: dict, head: str, remote_url: str, bare_repo: Path, work_dir: Path,
           gh=run_gh) -> tuple[list[dict], int, list[dict]]:
    listed = count_listed_attestations(repository, runner.sha256_hex(runner.head_subject(head)), gh)
    if listed > MAX_ATTESTATIONS:
        raise VerifyError("more attestations under the head subject than the verifier reads")
    verified = verified_attestations(repository, activation, head, work_dir, gh) if listed else []
    for item in verified:
        if not item["cert_problems"]:
            item["signer_current"] = signer_is_current(bare_repo, remote_url, item["cert"].get("buildSignerDigest", ""), activation)
            if isinstance(item["row"], dict) and item["row"].get("outcome") == "pass":
                item["run_problems"] = run_problems(read_run(repository, item["cert"], gh), head, repository, activation)
    return verified, max(0, listed - len(verified)), list_check_runs(repository, head, gh)


def claimed_by_open_pull_request(repository: str, head: str, label: str, gh=run_gh) -> bool:
    """True when any open pull request of this repository whose head is this commit carries the claim label.

    The seat belongs to the commit, not to the pull request whose event started the run: a second pull
    request at the same commit without the label would otherwise report success on that commit. A listing
    that cannot be read raises, so that an unreadable claim is never read as "not claimed".
    """
    code, out, _ = gh(["api", "--paginate", "--jq",
                       ".[] | {state: .state, head: .head.sha, labels: [.labels[].name]}",
                       f"repos/{repository}/commits/{head}/pulls?per_page=100"])
    if code != 0:
        raise VerifyError("the pull requests of the head commit could not be listed")
    claimed = False
    for line in out.splitlines():
        if line.strip():
            try:
                pull = json.loads(line)
                state, pull_head, labels = pull["state"], pull["head"], pull["labels"]
                if not isinstance(state, str) or not isinstance(pull_head, str) or not isinstance(labels, list):
                    raise TypeError("a field of the listing has the wrong type")
            except (ValueError, KeyError, TypeError) as exc:
                raise VerifyError("the pull request listing is not readable") from exc
            if state == "open" and pull_head == head and label in labels:
                claimed = True
    return claimed


def has_anomaly(result: dict) -> bool:
    return bool(result.get("anomalies")) or any(seat["state"] == "anomaly" for seat in result.get("seats", {}).values())


def settled(read_and_decide, tries: int = SETTLE_TRIES, wait_seconds: float = SETTLE_WAIT_SECONDS, sleep=time.sleep) -> dict:
    """Read the evidence again while it is inconsistent, a bounded number of times.

    A row is listed by the attestation store a moment after the run that wrote it has ended, so the first
    read after a run can show an announced attempt without its row. Waiting never turns an anomaly into a
    pass by itself: the last read decides, and an anomaly that stays is returned as it is.
    """
    result = read_and_decide()
    for _ in range(tries - 1):
        if not has_anomaly(result):
            break
        sleep(wait_seconds)
        result = read_and_decide()
    return result


def working_tree_problems(repo_root: Path, activation: dict) -> list[str]:
    """Pinned files whose committed form in this checkout is not the activated blob."""
    problems = []
    for path, blob in sorted(activation["files"].items()):
        done = subprocess.run(["git", "-C", str(repo_root), "hash-object", "--", path],
                              capture_output=True, text=True, timeout=60, check=False)
        if done.returncode != 0 or done.stdout.strip() != blob:
            problems.append(path)
    return problems


def summary_markdown(result: dict) -> str:
    lines = ["### Rule 15 helper seat", "",
             f"- base `{result['base']}`", f"- head `{result['head']}`",
             f"- change manifest sha256 `{result['change_manifest_sha256']}`",
             f"- claimed by an open pull request at this head: {'yes' if result['claimed'] else 'no'}",
             f"- helper switch: {'on' if result['enabled'] else 'off (no seat is counted)'}",
             f"- counted platforms: {', '.join(result['counted_platforms']) or 'none'}",
             f"- result: {'ok' if result['ok'] else 'NOT ok'}", "", "| provider | platform | state | reason |",
             "|---|---|---|---|"]
    for key, seat in sorted(result["seats"].items()):
        lines.append(f"| {key} | {seat['platform']} | {seat['state']} | {seat['reason']} |")
    lines += [""] + [f"- anomaly: {text}" for text in result["anomalies"]]
    if result.get("unread"):
        lines.append(f"- the evidence was not read ({result['unread']}); no open pull request at this head claims")
    return "\n".join(lines) + "\n"


def unread_result(*, base: str, head: str, enabled: bool, reason: str) -> dict:
    """The seat result of a head that nobody claims, when the evidence was not read. Counts nothing."""
    return {"schema": SEAT_SCHEMA, "base": base, "head": head, "change_manifest_sha256": "", "claimed": False,
            "enabled": enabled, "seats": {}, "anomalies": [], "blocked": False, "counted_platforms": [],
            "ok": True, "unread": reason}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("mode", choices=("selftest", "environment", "runner-facts", "prior", "check"))
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--policy", default="configs/rule15_helper_policy.json")
    parser.add_argument("--repository", default="", help="owner/name")
    parser.add_argument("--remote-url", default="")
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="")
    parser.add_argument("--claimed", choices=("true", "false", "auto"), default=None,
                        help="check: required. true = claimed; auto = claimed when any open pull request at "
                             "this head carries the claim label; false = this caller decides it is not claimed")
    parser.add_argument("--enabled", choices=("true", "false"), default=None,
                        help="check: required. The operator's switch for the helper route, as the caller read it")
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    if args.mode == "check" and (args.claimed is None or args.enabled is None):
        # No default: a caller that leaves the claim out would get "ok" for a head with no helper pass.
        parser.error("check needs --claimed and --enabled")
    repo_root = Path(args.repo_root)
    activation = load_activation(repo_root)
    policy, policy_sha256 = runner.load_policy(repo_root / args.policy)
    runner.load_template(policy, repo_root)
    if args.mode == "environment":
        # Read-only. Prints the settings and their digest, so that the digest can be put into the manifest
        # of the head that is signed, and what would stop a run today.
        if not args.repository:
            raise VerifyError("repository is required")
        settings = read_environment_settings(args.repository, activation["environment"])
        print(json.dumps({"settings": settings, "environment_settings_sha256": environment_settings_sha256(settings),
                          "problems": environment_problems(settings, activation)}, sort_keys=True, indent=2))
        return 0
    drift = working_tree_problems(repo_root, activation)
    if args.mode == "selftest":
        print(json.dumps({"activation_ok": not drift, "not_activated": drift}, sort_keys=True))
        return 0 if not drift else 1
    if drift:
        raise VerifyError("this checkout does not hold the activated runner files")
    if args.mode == "runner-facts":
        # The facts of this run for its row. It ends here, before anything is sent, unless the environment
        # that holds the provider key has exactly the activated settings.
        if not args.repository or not args.out:
            raise VerifyError("repository and out are required")
        settings = read_environment_settings(args.repository, activation["environment"])
        problems = environment_problems(settings, activation)
        if problems:
            raise VerifyError("the runner environment may not be used: " + problems[0])
        facts = {key.lower(): os.environ.get(key, "") for key in RUNNER_FACT_KEYS}
        facts.update(environment=activation["environment"], environment_settings_sha256=environment_settings_sha256(settings))
        Path(args.out).write_bytes(runner.canonical_json(facts) + b"\n")
        print(json.dumps(facts, sort_keys=True))
        return 0
    if not args.repository or not args.remote_url or not runner.COMMIT_ID.fullmatch(args.head) or not args.work_dir:
        raise VerifyError("repository, remote url, head and work dir are required")
    enabled = args.enabled == "true"
    claimed = args.claimed == "true"
    if args.mode == "check" and args.claimed == "auto":
        # Raises when the listing cannot be read: an unreadable claim is never "not claimed".
        claimed = claimed_by_open_pull_request(args.repository, args.head, activation["claim_label"])

    def read_and_decide() -> dict:
        with tempfile.TemporaryDirectory() as scratch:
            bare = Path(scratch) / "evidence.git"
            commits = [args.head] if args.mode == "prior" else [args.base, args.head]
            runner.fetch_commits(bare, args.remote_url, commits)
            work_dir = Path(args.work_dir)
            work_dir.mkdir(parents=True, exist_ok=True)
            if args.mode == "prior":
                def decide(evidence: tuple) -> dict:
                    return prior_from_evidence(policy=policy, activation=activation, head=args.head,
                                               verified=evidence[0], unverified=evidence[1], check_runs=evidence[2])
            else:
                # The manifest needs the two trees only; nothing is rendered here.
                manifest_sha256 = runner.sha256_hex(runner.change_manifest(runner.read_entries(bare, args.base, args.head)))

                def decide(evidence: tuple) -> dict:
                    return evaluate(policy=policy, policy_sha256=policy_sha256, activation=activation,
                                    base=args.base, head=args.head, manifest_sha256=manifest_sha256,
                                    verified=evidence[0], unverified=evidence[1], check_runs=evidence[2],
                                    claimed=claimed, enabled=enabled)
            return settled(lambda: decide(gather(args.repository, activation, args.head, args.remote_url, bare, work_dir)))

    code = 0
    if args.mode == "check" and not claimed:
        # Nobody claims this head, so nothing can be released on this result. With the switch off the
        # evidence is not read at all; with it on, a read that fails is reported and does not fail a
        # pull request that asks for nothing.
        if not enabled:
            result = unread_result(base=args.base, head=args.head, enabled=False, reason="the helper switch is off")
        else:
            try:
                result = read_and_decide()
            except (VerifyError, runner.RunnerError, OSError, subprocess.SubprocessError) as exc:
                result = unread_result(base=args.base, head=args.head, enabled=True, reason=type(exc).__name__)
    else:
        result = read_and_decide()
    if args.mode == "check":
        code = 0 if result["ok"] else 1
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(summary_markdown(result))
    if args.out:
        Path(args.out).write_bytes(runner.canonical_json(result) + b"\n")
    print(json.dumps(result, sort_keys=True)[:4000])
    return code


if __name__ == "__main__":
    sys.exit(main())
