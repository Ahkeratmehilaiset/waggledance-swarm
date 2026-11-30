"""Rule 15 registration and evidence receipts: the records that bind a review to what was reviewed.

Status: BUILD PART, INACTIVE. Rule 15 is not in force. Nothing in the repository calls this module, it sends
nothing, and its command line reads only the files it is given. Contract: docs/architecture/RULE15_RECEIPTS_V1.md.

Four records, each a closed JSON object sealed with a SHA-256 over its canonical form:

1. Release registration. Written before the first review request under it. It fixes what is under review
   (base, head, change manifest, diff digest and byte count, path classes), under which policy and roster, and
   who may fill a seat: the requested reviewers and the alternates, with the recusals known at that time.
2. Release receipt. The registration together with every request and response, the attribution of each pass
   to its issuer and source, the full helper seat result, the required checks and the final veto scan, and
   the verdict that the gate recorded.
3. Amendment registration. The advance declaration of a large step: both policy digests, the harness, the
   outcome measure, the windows, the minimum exposure, the threshold, the guard tolerances, the platforms
   that must confirm, and the deadline.
4. Amendment receipt. Parent, candidate, envelope and signed policy digests, the drift digest, and for a large
   step the registration, every measurement run, the result and the confirmations.

This module never grants anything. Its functions return lists of problems; an empty list means that the record
is well formed and that its own evidence does not contradict what it records. Whether a reviewer is eligible,
which provider an identity belongs to, what kind an amendment is and whether a quorum exists is decided by
the gate part, which hands its facts to these functions and reads the refusals. A refusal here can only stop
a release.

Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
import unicodedata

REGISTRATION_SCHEMA = "wd.rule15.release-registration.v1"
RECEIPT_SCHEMA = "wd.rule15.release-receipt.v1"
AMENDMENT_REGISTRATION_SCHEMA = "wd.rule15.amendment-registration.v1"
AMENDMENT_RECEIPT_SCHEMA = "wd.rule15.amendment-receipt.v1"
HELPER_SEAT_SCHEMA = "wd.rule15.helper-seat.v1"       # written by tools/rule15_helper_verify.py check

# build_lead and build_tools are the two build-consensus seats of Rule 9a. rco is a recognized RCO seat.
# helper is a seat that only the pinned runner can fill, never a lane session.
ROLES = ("build_lead", "build_tools", "rco", "helper")
BUILD_ROLES = ("build_lead", "build_tools")
STANDINGS = ("requested", "alternate")
RECUSAL_REASONS = ("author", "wrote", "proposed", "advised", "design_source", "measurement_source",
                   "concept_source", "unknown_eligibility")
PATH_CLASSES = ("a", "b")
AMENDMENT_KINDS = ("tightening", "small_step", "large_step")
REQUEST_KINDS = ("bridge", "helper")
OUTCOMES = ("pass", "negative", "invalid", "timeout", "recusal", "retraction")
CONFIRMATION_OUTCOMES = ("pass", "negative", "invalid", "timeout")
ATTRIBUTION_RESULTS = ("verified", "missing", "stale", "revoked", "mismatched")
DECISIONS = ("release", "wait")
DIRECTIONS = ("higher", "lower")
RUN_STATES = ("completed", "aborted", "failed")
TRIAL_PHASES = ("trial", "confirmed", "expired", "ended_early")
STAGES = ("apply", "trial", "confirm")
# The guard metrics that every large step carries (rule text, "Guard metrics that every large step carries").
GUARDS = ("veto_refuses_release", "stale_head_refused", "positive_control_passes", "rollback_succeeds",
          "operator_hold_honoured", "helper_deny_list_refuses", "planted_defects_not_admitted")
MIN_PLATFORMS = 3
MAX_INT = 2 ** 53 - 1
MAX_RECORD_BYTES = 4 * 1024 * 1024

COMMIT_ID = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
IDENTITY = re.compile(r"[a-z][a-z0-9-]{1,39}")
PROVIDER = re.compile(r"[a-z][a-z0-9-]{1,23}")
LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
REFERENCE = re.compile(r"[A-Za-z0-9.][A-Za-z0-9._:/#=?&%+~@,-]{0,399}")
CHECK_NAME = re.compile(r"[\x21-\x7e]([\x20-\x7e]{0,198}[\x21-\x7e])?")     # as the host shows it
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

_REGISTRATION_KEYS = {
    "schema", "repository", "pull_request", "base", "head", "change_manifest_sha256", "changed_paths",
    "diff_sha256", "diff_bytes", "classifier_sha256", "paths", "policy_sha256", "envelope_sha256",
    "roster_sha256", "amendment_kind", "amendment_registration_sha256", "author", "reviewers", "recusals",
    "supersedes_receipt_sha256", "carried_negatives", "created_utc", "registration_sha256"}
_PATH_KEYS = {"path", "scope", "class"}
_CHANGE_KEYS = {"change_manifest_sha256", "diff_sha256", "diff_bytes", "paths"}
_INSTALLED_KEYS = ("classifier_sha256", "policy_sha256", "envelope_sha256", "roster_sha256")
_REVIEWER_KEYS = {"identity", "provider", "role", "standing"}
_RECUSAL_KEYS = {"identity", "reason"}
_NEGATIVE_KEYS = {"identity", "provider", "head", "source_sha256"}
_RECEIPT_KEYS = {"schema", "registration", "requests", "responses", "attribution", "helper_result", "ci",
                 "veto_scan", "verdict", "created_utc", "receipt_sha256"}
_REQUEST_KEYS = {"identity", "kind", "request_id", "source_sha256", "registration_sha256", "head"}
_RESPONSE_KEYS = {"identity", "outcome", "request_id", "source_sha256", "head", "reason", "retracts"}
_ATTRIBUTION_KEYS = {"identity", "provider", "issuer", "source", "source_sha256", "result"}
_CI_KEYS = {"head", "checks"}
_CHECK_KEYS = {"name", "app", "conclusion", "source_sha256"}
_VETO_KEYS = {"head", "tool_sha256", "exit_code", "ok", "clear", "queue_complete", "output_sha256"}
_VERDICT_KEYS = {"decision", "counted", "platforms"}
_EVIDENCE_KEYS = {"outcome", "run", "signer_commit", "row_sha256", "request_sha256", "response_sha256", "model",
                  "diff_sha256", "diff_bytes"}
_AMENDMENT_REGISTRATION_KEYS = {
    "schema", "parent_policy_sha256", "candidate_policy_sha256", "envelope_sha256", "harness_sha256", "measure",
    "direction", "cohort_rule_sha256", "baseline_start_utc", "baseline_end_utc", "observation_start_utc",
    "observation_end_utc", "minimum_exposure", "threshold_numerator", "threshold_denominator",
    "guard_tolerances", "confirmers", "trial_deadline_utc", "registered_utc", "registration_sha256"}
_TOLERANCE_KEYS = {"guard", "max_failures"}
_CONFIRMER_KEYS = {"identity", "provider"}
_AMENDMENT_RECEIPT_KEYS = {
    "schema", "kind", "parent_policy_sha256", "candidate_policy_sha256", "envelope_sha256",
    "signed_policy_sha256", "drift_sha256", "release_receipt_sha256", "registration", "runs", "result",
    "confirmations", "trial_phase", "created_utc", "receipt_sha256"}
_RUN_KEYS = {"run_index", "run_sha256", "registration_sha256", "harness_sha256", "state", "issuer", "source",
             "source_sha256", "data_start_utc", "data_end_utc"}
_RESULT_KEYS = {"exposure", "baseline_numerator", "baseline_denominator", "candidate_numerator",
                "candidate_denominator", "failures", "refusals", "timeouts", "missing", "rollbacks", "guards",
                "planted_cases", "planted_baseline_caught", "planted_candidate_admitted", "harms"}
_GUARD_RESULT_KEYS = {"guard", "failures"}
_HARM_KEYS = {"harm", "moved_wrong"}
_CONFIRMATION_KEYS = {"identity", "provider", "outcome", "subject_sha256", "row_sha256", "request_sha256",
                      "response_sha256", "run", "signer_commit"}


# --------------------------------------------------------------------------------------------------
# canonical form, strict reading, small checks
# --------------------------------------------------------------------------------------------------


def canonical_json(value: object) -> bytes:
    """The one byte form that every digest in these records is taken over.

    Sorted keys, no whitespace, ASCII escapes, no NaN or Infinity: the same bytes as the helper runner's
    canonical_json and as waggledance.core.magma.canonical.canonical_json_bytes.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_of(value: object) -> str:
    return sha256_hex(canonical_json(value))


def sealed(record: dict, field: str) -> dict:
    """The record with `field` set to the digest of everything else in it."""
    body = {key: value for key, value in record.items() if key != field}
    return {**body, field: digest_of(body)}


def loads_strict(text: str) -> object:
    """JSON with no duplicate key, no NaN or Infinity and no fractional number."""
    def pairs(items: list[tuple[str, object]]) -> dict:
        result: dict = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate key in a record: " + key)
            result[key] = value
        return result

    def constant(name: str) -> object:
        raise ValueError("not a JSON value: " + name)

    def fraction(text: str) -> object:
        raise ValueError("a record holds whole numbers only: " + text)

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant, parse_float=fraction)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_text(value: object, pattern: re.Pattern) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _are_texts(value: object, pattern: re.Pattern) -> bool:
    return type(value) is list and all(_is_text(item, pattern) for item in value)


def _is_count(value: object, least: int = 0) -> bool:
    return type(value) is int and least <= value <= MAX_INT


def _is_utc(value: object) -> bool:
    if not _is_text(value, UTC):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _closed(value: object, keys: set, name: str, problems: list[str]) -> bool:
    """True when `value` is an object with exactly `keys`; otherwise one problem is added."""
    if type(value) is not dict:
        problems.append(f"{name} is not an object")
        return False
    if set(value) != keys:
        missing, extra = sorted(keys - set(value)), sorted(set(value) - keys, key=str)
        problems.append(f"{name} has the wrong keys (missing {missing}, unknown {extra})")
        return False
    return True


def _closed_list(value: object, keys: set, name: str, problems: list[str]) -> list[dict]:
    """The items of a list of closed objects, or [] with a problem when the list or any item is not that."""
    if type(value) is not list:
        problems.append(f"{name} is not a list")
        return []
    before = len(problems)
    for index, item in enumerate(value):
        _closed(item, keys, f"{name}[{index}]", problems)
    return value if len(problems) == before else []


def _field(record: dict, key: str, ok: bool, problems: list[str], name: str) -> None:
    if not ok:
        problems.append(f"{name}.{key} is not valid")


def _seal_problem(record: dict, field: str, name: str) -> list[str]:
    try:
        expected = digest_of({key: value for key, value in record.items() if key != field})
    except (TypeError, ValueError, RecursionError):
        return [f"{name} cannot be put into canonical form"]
    return [] if record.get(field) == expected else [f"{name}.{field} does not match the record"]


def path_problem(path: object) -> str:
    """Why a repository path cannot stand in a record, or '' when it can."""
    if type(path) is not str or not path or len(path.encode("utf-8", "replace")) > 400:
        return "not a path of 1 to 400 bytes"
    if path.startswith("/") or path.endswith("/") or "\\" in path:
        return "not a relative forward-slash path"
    if any(part in ("", ".", "..") for part in path.split("/")):
        return "an empty, '.' or '..' part"
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") for ch in path):
        return "a control or format character"
    if unicodedata.normalize("NFC", path) != path:
        return "not in normal form C"
    return ""


def _negative_ok(entry: dict) -> bool:
    return (_is_text(entry["identity"], IDENTITY) and _is_text(entry["provider"], PROVIDER)
            and _is_text(entry["head"], COMMIT_ID) and _is_text(entry["source_sha256"], SHA256_HEX))


def _negative_key(entry: dict) -> tuple[str, str, str]:
    return (entry["identity"], entry["head"], entry["source_sha256"])


# --------------------------------------------------------------------------------------------------
# release registration
# --------------------------------------------------------------------------------------------------


def not_independent(registration: dict) -> set[str]:
    """The identities that wrote the change or are recused from it. None of them can be a counted reviewer."""
    return {registration["author"]} | {entry["identity"] for entry in registration["recusals"]}


def registration_problems(registration: object) -> list[str]:
    """Why this is not a registration that a review can be bound to. Empty when it is one."""
    problems: list[str] = []
    name = "registration"
    if not _closed(registration, _REGISTRATION_KEYS, name, problems):
        return problems
    reg = registration
    _field(reg, "schema", reg["schema"] == REGISTRATION_SCHEMA, problems, name)
    _field(reg, "repository", _is_text(reg["repository"], REPOSITORY), problems, name)
    _field(reg, "pull_request", _is_count(reg["pull_request"], 1), problems, name)
    for key in ("base", "head"):
        _field(reg, key, _is_text(reg[key], COMMIT_ID), problems, name)
    for key in ("change_manifest_sha256", "diff_sha256", "classifier_sha256", "policy_sha256", "envelope_sha256",
                "roster_sha256"):
        _field(reg, key, _is_text(reg[key], SHA256_HEX), problems, name)
    _field(reg, "changed_paths", _is_count(reg["changed_paths"], 1), problems, name)
    _field(reg, "diff_bytes", _is_count(reg["diff_bytes"], 1), problems, name)
    _field(reg, "author", _is_text(reg["author"], IDENTITY), problems, name)
    _field(reg, "created_utc", _is_utc(reg["created_utc"]), problems, name)
    _field(reg, "amendment_kind", reg["amendment_kind"] == "" or reg["amendment_kind"] in AMENDMENT_KINDS,
           problems, name)
    large_step = reg["amendment_kind"] == "large_step"
    _field(reg, "amendment_registration_sha256",
           _is_text(reg["amendment_registration_sha256"], SHA256_HEX) if large_step
           else reg["amendment_registration_sha256"] == "", problems, name)
    _field(reg, "supersedes_receipt_sha256", reg["supersedes_receipt_sha256"] == ""
           or _is_text(reg["supersedes_receipt_sha256"], SHA256_HEX), problems, name)
    if problems:
        return problems
    if reg["base"] == reg["head"]:
        problems.append("registration.base and registration.head are the same commit")

    paths = _closed_list(reg["paths"], _PATH_KEYS, "registration.paths", problems)
    names = []
    for index, entry in enumerate(paths):
        reason = path_problem(entry["path"])
        if reason:
            problems.append(f"registration.paths[{index}].path is {reason}")
        if not _is_text(entry["scope"], LABEL):
            problems.append(f"registration.paths[{index}].scope is not a rule label")
        if entry["class"] not in PATH_CLASSES:
            problems.append(f"registration.paths[{index}].class is not a or b")
        names.append(entry["path"] if type(entry["path"]) is str else "")
    if names != sorted(set(names)):
        problems.append("registration.paths is not sorted by path without repeats")
    if paths and len(paths) != reg["changed_paths"]:
        problems.append("registration.paths does not classify every changed path")
    if type(reg["paths"]) is list and not reg["paths"]:
        problems.append("registration.paths is empty")

    reviewers = _closed_list(reg["reviewers"], _REVIEWER_KEYS, "registration.reviewers", problems)
    for index, entry in enumerate(reviewers):
        if not _is_text(entry["identity"], IDENTITY):
            problems.append(f"registration.reviewers[{index}].identity is not valid")
        if not _is_text(entry["provider"], PROVIDER):
            problems.append(f"registration.reviewers[{index}].provider is not valid")
        if entry["role"] not in ROLES:
            problems.append(f"registration.reviewers[{index}].role is not valid")
        if entry["standing"] not in STANDINGS:
            problems.append(f"registration.reviewers[{index}].standing is not valid")
    recusals = _closed_list(reg["recusals"], _RECUSAL_KEYS, "registration.recusals", problems)
    for index, entry in enumerate(recusals):
        if not _is_text(entry["identity"], IDENTITY):
            problems.append(f"registration.recusals[{index}].identity is not valid")
        if entry["reason"] not in RECUSAL_REASONS:
            problems.append(f"registration.recusals[{index}].reason is not valid")
    carried = _closed_list(reg["carried_negatives"], _NEGATIVE_KEYS, "registration.carried_negatives", problems)
    for index, entry in enumerate(carried):
        if not _negative_ok(entry):
            problems.append(f"registration.carried_negatives[{index}] is not valid")
    if problems:
        return problems

    identities = [entry["identity"] for entry in reviewers]
    if len(identities) != len(set(identities)):
        problems.append("a reviewer is listed twice")
    recused = [entry["identity"] for entry in recusals]
    if len(recused) != len(set(recused)):
        problems.append("a recusal is listed twice")
    dependent = not_independent(reg)
    for entry in reviewers:
        if entry["identity"] in dependent and entry["role"] not in BUILD_ROLES:
            problems.append(f"{entry['identity']} wrote the change or is recused and is listed as an independent "
                            f"reviewer")
    requested = [entry for entry in reviewers if entry["standing"] == "requested"]
    for role in BUILD_ROLES:
        if sum(1 for entry in requested if entry["role"] == role) != 1:
            problems.append(f"exactly one requested {role} is needed")
        if any(entry["role"] == role and entry["standing"] == "alternate" for entry in reviewers):
            problems.append(f"{role} has no alternates")
    requested_rcos = sum(1 for entry in requested if entry["role"] == "rco")
    has_class_a = any(entry["class"] == "a" for entry in paths)
    if requested_rcos < (2 if has_class_a else 1):
        problems.append("a class a path needs two requested RCO reviewers" if has_class_a
                        else "at least one requested RCO reviewer is needed")
    countable = [entry for entry in requested if entry["identity"] not in dependent]
    if large_step:
        countable = [entry for entry in countable if entry["role"] == "helper"]
    if len({entry["provider"] for entry in countable}) < MIN_PLATFORMS:
        problems.append(f"the requested runner seats cover fewer than {MIN_PLATFORMS} platforms" if large_step
                        else f"the requested independent reviewers cover fewer than {MIN_PLATFORMS} platforms")
    if carried and not reg["supersedes_receipt_sha256"]:
        problems.append("carried negatives need the receipt they come from")
    keys = [_negative_key(entry) for entry in carried]
    if keys != sorted(set(keys)):
        problems.append("registration.carried_negatives is not sorted without repeats")
    return problems + _seal_problem(reg, "registration_sha256", "registration")


def build_registration(**fields: object) -> dict:
    """A sealed registration from its fields. Raises ValueError with every problem when it is not valid."""
    record = sealed({"schema": REGISTRATION_SCHEMA, "amendment_kind": "", "amendment_registration_sha256": "",
                     "recusals": [], "supersedes_receipt_sha256": "", "carried_negatives": [], **fields},
                    "registration_sha256")
    problems = registration_problems(record)
    if problems:
        raise ValueError("; ".join(problems))
    return record


# --------------------------------------------------------------------------------------------------
# release receipt
# --------------------------------------------------------------------------------------------------


def _receipt_shape(receipt: object) -> list[str]:
    problems: list[str] = []
    if not _closed(receipt, _RECEIPT_KEYS, "receipt", problems):
        return problems
    problems += registration_problems(receipt["registration"])
    if receipt["schema"] != RECEIPT_SCHEMA:
        problems.append("receipt.schema is not valid")
    if not _is_utc(receipt["created_utc"]):
        problems.append("receipt.created_utc is not valid")
    for index, entry in enumerate(_closed_list(receipt["requests"], _REQUEST_KEYS, "receipt.requests", problems)):
        if not (_is_text(entry["identity"], IDENTITY) and entry["kind"] in REQUEST_KINDS
                and _is_text(entry["request_id"], REFERENCE) and _is_text(entry["source_sha256"], SHA256_HEX)
                and (entry["registration_sha256"] == "" or _is_text(entry["registration_sha256"], SHA256_HEX))
                and _is_text(entry["head"], COMMIT_ID)):
            problems.append(f"receipt.requests[{index}] is not valid")
    for index, entry in enumerate(_closed_list(receipt["responses"], _RESPONSE_KEYS, "receipt.responses", problems)):
        if not (_is_text(entry["identity"], IDENTITY) and entry["outcome"] in OUTCOMES
                and (entry["request_id"] == "" or _is_text(entry["request_id"], REFERENCE))
                and _is_text(entry["source_sha256"], SHA256_HEX) and _is_text(entry["head"], COMMIT_ID)
                and (entry["reason"] == "" or _is_text(entry["reason"], LABEL))
                and (entry["retracts"] == "" or _is_text(entry["retracts"], SHA256_HEX))):
            problems.append(f"receipt.responses[{index}] is not valid")
    for index, entry in enumerate(_closed_list(receipt["attribution"], _ATTRIBUTION_KEYS, "receipt.attribution",
                                               problems)):
        if not (_is_text(entry["identity"], IDENTITY) and _is_text(entry["provider"], PROVIDER)
                and _is_text(entry["issuer"], REFERENCE) and _is_text(entry["source"], REFERENCE)
                and _is_text(entry["source_sha256"], SHA256_HEX) and entry["result"] in ATTRIBUTION_RESULTS):
            problems.append(f"receipt.attribution[{index}] is not valid")
    if _closed(receipt["ci"], _CI_KEYS, "receipt.ci", problems):
        if not _is_text(receipt["ci"]["head"], COMMIT_ID):
            problems.append("receipt.ci.head is not valid")
        for index, entry in enumerate(_closed_list(receipt["ci"]["checks"], _CHECK_KEYS, "receipt.ci.checks",
                                                   problems)):
            if not (_is_text(entry["name"], CHECK_NAME) and _is_text(entry["app"], LABEL)
                    and _is_text(entry["conclusion"], LABEL) and _is_text(entry["source_sha256"], SHA256_HEX)):
                problems.append(f"receipt.ci.checks[{index}] is not valid")
    if _closed(receipt["veto_scan"], _VETO_KEYS, "receipt.veto_scan", problems):
        scan = receipt["veto_scan"]
        if not (_is_text(scan["head"], COMMIT_ID) and _is_text(scan["tool_sha256"], SHA256_HEX)
                and type(scan["exit_code"]) is int and all(type(scan[key]) is bool
                                                           for key in ("ok", "clear", "queue_complete"))
                and _is_text(scan["output_sha256"], SHA256_HEX)):
            problems.append("receipt.veto_scan is not valid")
    if _closed(receipt["verdict"], _VERDICT_KEYS, "receipt.verdict", problems):
        verdict = receipt["verdict"]
        if verdict["decision"] not in DECISIONS:
            problems.append("receipt.verdict.decision is not valid")
        for key, pattern in (("counted", IDENTITY), ("platforms", PROVIDER)):
            if not _are_texts(verdict[key], pattern):
                problems.append(f"receipt.verdict.{key} is not valid")
            elif verdict[key] != sorted(set(verdict[key])):
                problems.append(f"receipt.verdict.{key} is not sorted without repeats")
    helper = receipt["helper_result"]
    if helper is not None and (type(helper) is not dict or helper.get("schema") != HELPER_SEAT_SCHEMA):
        problems.append("receipt.helper_result is not a helper seat result")
    return problems or _seal_problem(receipt, "receipt_sha256", "receipt")


def _binding_problems(receipt: dict) -> list[str]:
    """What must hold in every well-formed receipt, whatever its verdict."""
    problems: list[str] = []
    reg = receipt["registration"]
    frozen = {entry["identity"]: entry for entry in reg["reviewers"]}
    asked: set[tuple[str, str]] = set()
    for index, request in enumerate(receipt["requests"]):
        reviewer = frozen.get(request["identity"])
        where = f"receipt.requests[{index}]"
        if reviewer is None:
            problems.append(f"{where} asks {request['identity']}, who is not in the registered reviewer set")
            continue
        if (request["kind"] == "helper") != (reviewer["role"] == "helper"):
            problems.append(f"{where} has the wrong kind for a {reviewer['role']}")
        wanted = "" if request["kind"] == "helper" else reg["registration_sha256"]
        if request["registration_sha256"] != wanted:
            problems.append(f"{where} does not quote this registration")
        if request["head"] != reg["head"]:
            problems.append(f"{where} names another head")
        if (request["identity"], request["request_id"]) in asked:
            problems.append(f"{where} repeats a request")
        asked.add((request["identity"], request["request_id"]))
    sources = [response["source_sha256"] for response in receipt["responses"]]
    if len(sources) != len(set(sources)):
        problems.append("two responses cite the same source")
    negatives = {(response["identity"], response["source_sha256"]) for response in receipt["responses"]
                 if response["outcome"] == "negative"}
    negatives |= {(entry["identity"], entry["source_sha256"]) for entry in reg["carried_negatives"]}
    for index, response in enumerate(receipt["responses"]):
        where = f"receipt.responses[{index}]"
        reviewer = frozen.get(response["identity"])
        if reviewer is None:
            problems.append(f"{where} is from {response['identity']}, who is not in the registered reviewer set")
            continue
        if response["head"] != reg["head"]:
            problems.append(f"{where} names another head")
        unasked = (response["identity"], response["request_id"]) not in asked
        if response["outcome"] == "recusal":
            if response["reason"] not in RECUSAL_REASONS:
                problems.append(f"{where} gives no recusal reason")
            if response["request_id"] and unasked:
                problems.append(f"{where} answers a request that is not recorded")
        elif unasked:
            problems.append(f"{where} answers a request that is not recorded")
        if response["outcome"] == "retraction":
            if reviewer["role"] == "helper":
                problems.append(f"{where}: a helper answer at a head is final and cannot be retracted")
            if (response["identity"], response["retracts"]) not in negatives:
                problems.append(f"{where} retracts nothing that {response['identity']} answered negative")
        elif response["retracts"]:
            problems.append(f"{where} names a retracted source and is not a retraction")
    attributed = [entry["identity"] for entry in receipt["attribution"]]
    if len(attributed) != len(set(attributed)):
        problems.append("an identity has two attribution entries")
    for index, entry in enumerate(receipt["attribution"]):
        reviewer = frozen.get(entry["identity"])
        if reviewer is None:
            problems.append(f"receipt.attribution[{index}] names an identity outside the registered reviewer set")
        elif reviewer["provider"] != entry["provider"]:
            problems.append(f"receipt.attribution[{index}] names another provider than the registration")
    for identity in receipt["verdict"]["counted"]:
        if identity not in frozen:
            problems.append(f"{identity} is counted and is not in the registered reviewer set")
    helper = receipt["helper_result"]
    if helper is not None and (helper.get("base") != reg["base"] or helper.get("head") != reg["head"]):
        problems.append("the helper seat result is for another base or head")
    return problems


def _helper_seat(receipt: dict, provider: str) -> dict | None:
    helper = receipt["helper_result"]
    seats = helper.get("seats") if type(helper) is dict else None
    seat = seats.get(provider) if type(seats) is dict else None
    return seat if type(seat) is dict else None


def _helper_problems(receipt: dict, reviewer: dict, passes: list[dict], attribution: dict | None) -> list[str]:
    """Why the recorded helper seat result does not support the pass of this runner seat."""
    reg, helper, who = receipt["registration"], receipt["helper_result"], reviewer["identity"]
    if helper is None:
        return [f"{who} is a runner seat and the receipt holds no helper seat result"]
    problems: list[str] = []
    if helper.get("claimed") is not True or helper.get("enabled") is not True:
        problems.append(f"{who}: the helper seat result is not claimed and enabled")
    if "unread" in helper:
        problems.append(f"{who}: the helper evidence was not read")
    if helper.get("change_manifest_sha256") != reg["change_manifest_sha256"]:
        problems.append(f"{who}: the helper seat result is for another change manifest")
    seat = _helper_seat(receipt, reviewer["provider"])
    if seat is None or seat.get("state") != "pass":
        return problems + [f"{who}: the helper seat of {reviewer['provider']} is not a pass"]
    counted = helper.get("counted_platforms")
    if type(counted) is not list or seat.get("platform") not in counted:
        problems.append(f"{who}: the helper verifier did not count this platform")
    evidence = seat.get("evidence")
    if (type(evidence) is not list or len(evidence) != 1 or type(evidence[0]) is not dict
            or set(evidence[0]) != _EVIDENCE_KEYS or evidence[0]["outcome"] != "pass"):
        return problems + [f"{who}: the helper seat does not rest on exactly one pass row"]
    row = evidence[0]
    if not (_is_text(row["run"], REFERENCE) and _is_text(row["signer_commit"], COMMIT_ID)
            and all(_is_text(row[key], SHA256_HEX)
                    for key in ("row_sha256", "request_sha256", "response_sha256", "diff_sha256"))
            and _is_count(row["diff_bytes"], 1)):
        return problems + [f"{who}: the helper evidence row is not complete"]
    if row["diff_sha256"] != reg["diff_sha256"] or row["diff_bytes"] != reg["diff_bytes"]:
        problems.append(f"{who}: the helper reviewed another diff than the registered one")
    if len(passes) == 1 and (passes[0]["source_sha256"] != row["row_sha256"]
                             or passes[0]["request_id"] != row["request_sha256"]):
        problems.append(f"{who}: the recorded pass is not the row that the helper verifier counted")
    if attribution is not None and (attribution["source"] != row["run"]
                                    or attribution["source_sha256"] != row["row_sha256"]):
        problems.append(f"{who}: the attribution does not point at the counted run and row")
    return problems


def open_negatives(receipt: dict) -> list[dict]:
    """The negative answers that a well-formed receipt still carries, sorted.

    A lane's negative is resolved only by that lane's own retraction of it. A negative carried from an earlier
    head is also resolved by an explicit pass of the same identity at the head under review. A runner seat's
    negative at a head is final for that head: nothing recorded at the same head resolves it.
    """
    reg = receipt["registration"]
    frozen = {entry["identity"]: entry for entry in reg["reviewers"]}
    responses = receipt["responses"]
    retracted = {(response["identity"], response["retracts"]) for response in responses
                 if response["outcome"] == "retraction"}
    passed = {response["identity"] for response in responses if response["outcome"] == "pass"}
    found: dict[tuple[str, str, str], dict] = {}
    for entry in reg["carried_negatives"]:
        reviewer = frozen.get(entry["identity"])
        final = reviewer is not None and reviewer["role"] == "helper" and entry["head"] == reg["head"]
        withdrawn = (entry["identity"], entry["source_sha256"]) in retracted
        passed_since = entry["head"] != reg["head"] and entry["identity"] in passed
        if final or not (withdrawn or passed_since):
            found[_negative_key(entry)] = dict(entry)
    for response in responses:
        if response["outcome"] == "negative" and (response["identity"], response["source_sha256"]) not in retracted:
            entry = {"identity": response["identity"],
                     "provider": frozen.get(response["identity"], {}).get("provider", ""),
                     "head": response["head"], "source_sha256": response["source_sha256"]}
            found[_negative_key(entry)] = entry
    for reviewer in reg["reviewers"]:
        seat = _helper_seat(receipt, reviewer["provider"]) if reviewer["role"] == "helper" else None
        if seat is None or seat.get("state") != "negative":
            continue
        rows = seat.get("evidence") if type(seat.get("evidence")) is list else []
        digests = [row["row_sha256"] for row in rows if type(row) is dict and row.get("outcome") == "negative"
                   and _is_text(row.get("row_sha256"), SHA256_HEX)]
        for digest in digests or [digest_of(seat)]:
            entry = {"identity": reviewer["identity"], "provider": reviewer["provider"], "head": reg["head"],
                     "source_sha256": digest}
            found[_negative_key(entry)] = entry
    return [found[key] for key in sorted(found)]


def _pass_problems(receipt: dict, reviewer: dict, what: str) -> list[str]:
    """Why this reviewer's record is not one explicit pass, attributed to its issuer and source."""
    who, responses = reviewer["identity"], receipt["responses"]
    mine = [response for response in responses if response["identity"] == who]
    passes = [response for response in mine if response["outcome"] == "pass"]
    retracted = {response["retracts"] for response in mine if response["outcome"] == "retraction"}
    problems: list[str] = []
    if len(passes) != 1:
        problems.append(f"{who} {what} and has {len(passes)} explicit passes under this registration")
    if any(response["outcome"] == "invalid" for response in mine):
        problems.append(f"{who} {what} and gave an answer that is not a valid verdict")
    if any(response["outcome"] == "negative" and response["source_sha256"] not in retracted for response in mine):
        problems.append(f"{who} {what} and has an unretracted negative")
    proof = next((entry for entry in receipt["attribution"] if entry["identity"] == who), None)
    if proof is None or proof["result"] != "verified":
        problems.append(f"{who} {what} without verified attribution to its issuer and source")
    if reviewer["role"] == "helper":
        problems += _helper_problems(receipt, reviewer, passes, proof)
    return problems


def _evidence_refusals(receipt: dict) -> list[str]:
    """Why the receipt's own evidence does not support a release. No outside fact is used."""
    refusals: list[str] = []
    reg = receipt["registration"]
    frozen = {entry["identity"]: entry for entry in reg["reviewers"]}
    responses = receipt["responses"]
    for entry in open_negatives(receipt):
        refusals.append(f"an unresolved negative from {entry['identity']} at {entry['head'][:12]} blocks the release")
    helper = receipt["helper_result"]
    if helper is not None:
        seats = helper.get("seats") if type(helper.get("seats")) is dict else {}
        if (helper.get("blocked") is not False or helper.get("anomalies") != []
                or any(type(seat) is not dict or seat.get("state") in ("negative", "anomaly")
                       for seat in seats.values())):
            refusals.append("the helper seat result is blocked, negative or anomalous at this head")
    dependent = not_independent(reg)
    dependent |= {response["identity"] for response in responses if response["outcome"] == "recusal"}
    counted = [frozen[identity] for identity in receipt["verdict"]["counted"] if identity in frozen]
    counted_ids = {reviewer["identity"] for reviewer in counted}
    for reviewer in counted:
        if reviewer["identity"] in dependent:
            refusals.append(f"{reviewer['identity']} is counted and wrote the change or is recused")
        refusals += _pass_problems(receipt, reviewer, "is counted")
    for reviewer in reg["reviewers"]:
        if (reviewer["role"] in BUILD_ROLES and reviewer["standing"] == "requested"
                and reviewer["identity"] not in counted_ids):
            refusals += _pass_problems(receipt, reviewer, f"holds the {reviewer['role']} seat")
    large_step = reg["amendment_kind"] == "large_step"
    voices = [reviewer for reviewer in counted if reviewer["role"] == "helper"] if large_step else counted
    platforms = sorted({reviewer["provider"] for reviewer in voices})
    if receipt["verdict"]["platforms"] != platforms:
        refusals.append("the recorded platforms are not the providers of the reviewers that count as platforms")
    if len(platforms) < MIN_PLATFORMS:
        refusals.append(f"{len(platforms)} platforms are counted; {MIN_PLATFORMS} are needed"
                        + (" from runner seats on a large step" if large_step else ""))
    counted_rcos = sum(1 for reviewer in counted if reviewer["role"] == "rco")
    has_class_a = any(entry["class"] == "a" for entry in reg["paths"])
    if counted_rcos < (2 if has_class_a else 1):
        refusals.append("a class a path needs two counted RCO passes" if has_class_a
                        else "no RCO pass is counted")
    if reg["amendment_kind"]:
        # Asked for a review: every requested reviewer and every alternate that got a request. A build seat
        # that wrote the change or is recused in the registration concurs; it is not asked for a review.
        named = {entry["identity"] for entry in reg["reviewers"] if entry["standing"] == "requested"}
        named |= {request["identity"] for request in receipt["requests"]}
        asked = {frozen[identity]["provider"] for identity in named - not_independent(reg) if identity in frozen}
        # On a large step a platform's pass is a runner pass: a lane pass does not answer for its provider.
        passed = {reviewer["provider"] for reviewer in voices}
        for provider in sorted(asked - passed):
            refusals.append(f"an amendment needs a pass from every asked platform; {provider} has none"
                            + (" from a runner seat" if large_step else ""))
    if receipt["ci"]["head"] != reg["head"]:
        refusals.append("the recorded checks are for another head")
    scan = receipt["veto_scan"]
    if scan["head"] != reg["head"]:
        refusals.append("the veto scan is for another head")
    if scan["exit_code"] != 0 or not (scan["ok"] and scan["clear"] and scan["queue_complete"]):
        refusals.append("the veto scan is not clear, complete and successful")
    return refusals


def receipt_problems(receipt: object) -> list[str]:
    """Why this is not a well-formed receipt. A receipt that records a wait can be well formed."""
    problems = _receipt_shape(receipt) or _binding_problems(receipt)
    if not problems and receipt["verdict"]["decision"] == "release":
        problems = ["the recorded release is not supported by the recorded evidence: " + text
                    for text in _evidence_refusals(receipt)]
    return problems


def _succession_refusals(receipt: dict, earlier: list, first_registration_sha256: str) -> list[str]:
    """Why the open negatives of the superseded registrations are not all accounted for."""
    refusals: list[str] = []
    current = receipt
    for index, before in enumerate(earlier, start=1):
        wanted = current["registration"]["supersedes_receipt_sha256"]
        if not wanted:
            return refusals + ["more earlier receipts were supplied than the registrations supersede"]
        if _receipt_shape(before) or _binding_problems(before):
            return refusals + [f"earlier receipt {index} is not well formed"]
        if before["receipt_sha256"] != wanted:
            return refusals + [f"earlier receipt {index} is not the one that the registration after it supersedes"]
        old, new = before["registration"], current["registration"]
        if (old["repository"], old["pull_request"]) != (new["repository"], new["pull_request"]):
            refusals.append(f"earlier receipt {index} is for another pull request")
        for entry in open_negatives(before):
            if entry not in new["carried_negatives"]:
                refusals.append(f"an open negative from {entry['identity']} at {entry['head'][:12]} was not carried "
                                f"over from earlier receipt {index}")
        current = before
    if current["registration"]["supersedes_receipt_sha256"]:
        refusals.append("the receipt of a superseded registration was not supplied, so its open negatives cannot "
                        "be checked")
    elif current["registration"]["registration_sha256"] != first_registration_sha256:
        refusals.append("the receipts do not start at the first registration that the caller's own history names "
                        "for this pull request")
    return refusals


def _change_ok(value: object) -> bool:
    return (type(value) is dict and set(value) == _CHANGE_KEYS
            and _is_text(value["change_manifest_sha256"], SHA256_HEX) and _is_text(value["diff_sha256"], SHA256_HEX)
            and _is_count(value["diff_bytes"], 1) and type(value["paths"]) is list
            and all(type(row) is dict and set(row) == _PATH_KEYS and all(type(row[key]) is str for key in row)
                    for row in value["paths"]))


def _installed_ok(value: object) -> bool:
    return (type(value) is dict and set(value) == set(_INSTALLED_KEYS)
            and all(_is_text(value[key], SHA256_HEX) for key in _INSTALLED_KEYS))


def _roster_ok(value: object) -> bool:
    return type(value) is dict and all(_is_text(identity, IDENTITY) and _is_text(provider, PROVIDER)
                                       for identity, provider in value.items())


def release_refusals(receipt: object, *, actual_base: object, actual_head: object, actual_change: object,
                     installed: object, roster_providers: object, first_registration_sha256: object,
                     required_checks: object, source_digests: object, earlier: object = None) -> list[str]:
    """Why this receipt does not support a release right now. Empty only when nothing contradicts one.

    actual_base, actual_head: the two commits as the caller reads them immediately before the merge.
    actual_change: the change manifest digest, the full diff digest and byte count, and one {path, scope, class}
        row per changed path, as the caller derives them from base and head under the installed scope policy and
        classifier. Never copied from the receipt.
    installed: the digests of the classifier, policy, envelope and roster that are installed now.
    roster_providers: identity -> provider, as the signed installed roster resolves them.
    first_registration_sha256: the first registration that the caller's own receipt history names for this
        repository and pull request. It is this registration's own digest when no earlier one exists.
    required_checks: [name, app] of every check the installed policy requires at the head.
    source_digests: the digests of the sources (bridge events, helper rows, check runs, scan output) that the
        caller re-read from their trusted stores for this decision. A recorded source that is not among them
        was not re-read and supports nothing.
    earlier: every earlier receipt that the caller's own authoritative history holds for this repository and
        pull request, complete and newest first. Never a chain handed in together with the receipt: with the
        whole history here, a receipt that is no longer the newest is refused, because the newest earlier
        receipt is then not the one its registration supersedes. Knowing the current end of that history, and
        refusing when it is unknown, is the caller's part.
    """
    earlier = [] if earlier is None else earlier
    if not (_is_text(actual_base, COMMIT_ID) and _is_text(actual_head, COMMIT_ID)
            and type(required_checks) is list
            and all(type(check) is list and len(check) == 2 and _is_text(check[0], CHECK_NAME)
                    and _is_text(check[1], LABEL) for check in required_checks)
            and _are_texts(source_digests, SHA256_HEX) and type(earlier) is list
            and _change_ok(actual_change) and _installed_ok(installed) and _roster_ok(roster_providers)
            and _is_text(first_registration_sha256, SHA256_HEX)):
        return ["the caller's facts are not usable"]
    problems = _receipt_shape(receipt) or _binding_problems(receipt)
    if problems:
        return problems
    refusals = _evidence_refusals(receipt)
    reg = receipt["registration"]
    if receipt["verdict"]["decision"] != "release":
        refusals.append("the receipt records a wait, not a release")
    if actual_base != reg["base"] or actual_head != reg["head"]:
        refusals.append("the actual base or head is not the registered one")
    for key, what in (("change_manifest_sha256", "change manifest"), ("diff_sha256", "full diff"),
                      ("diff_bytes", "size of the full diff")):
        if actual_change[key] != reg[key]:
            refusals.append(f"the {what} read now is not the registered one")
    if sorted(actual_change["paths"], key=lambda row: row["path"]) != reg["paths"]:
        refusals.append("the caller's own path, scope and class rows are not the registered ones")
    for key in _INSTALLED_KEYS:
        if installed[key] != reg[key]:
            refusals.append(f"the installed {key[:-7]} is not the registered one")
    for entry in reg["reviewers"]:
        if roster_providers.get(entry["identity"]) != entry["provider"]:
            refusals.append(f"the installed roster does not give {entry['identity']} the provider "
                            f"{entry['provider']}")
    recorded = {(check["name"], check["app"]): check for check in receipt["ci"]["checks"]}
    for name, app in required_checks:
        check = recorded.get((name, app))
        if check is None or check["conclusion"] != "success":
            refusals.append(f"the required check {name} is not recorded as a success from its app")
    if not required_checks:
        refusals.append("no required check was named")
    seated = set(receipt["verdict"]["counted"])
    seated |= {entry["identity"] for entry in reg["reviewers"]
               if entry["role"] in BUILD_ROLES and entry["standing"] == "requested"}
    cited = [(f"a request to {entry['identity']}", entry["source_sha256"])
             for entry in receipt["requests"] if entry["identity"] in seated]
    cited += [(f"a {entry['outcome']} from {entry['identity']}", entry["source_sha256"])
              for entry in receipt["responses"]
              if entry["identity"] in seated or entry["outcome"] in ("pass", "retraction")]
    cited += [(f"the attribution of {entry['identity']}", entry["source_sha256"])
              for entry in receipt["attribution"] if entry["identity"] in seated]
    cited += [(f"the check {check['name']}", check["source_sha256"]) for check in receipt["ci"]["checks"]]
    cited.append(("the veto scan", receipt["veto_scan"]["output_sha256"]))
    known = set(source_digests)
    for what, digest in cited:
        if digest not in known:
            refusals.append(f"{what} cites a source that was not re-read for this decision")
    return refusals + _succession_refusals(receipt, earlier, first_registration_sha256)


def build_receipt(registration: dict, **fields: object) -> dict:
    """A sealed receipt. Raises ValueError with every problem when it is not well formed."""
    record = sealed({"schema": RECEIPT_SCHEMA, "registration": registration, "helper_result": None, **fields},
                    "receipt_sha256")
    problems = receipt_problems(record)
    if problems:
        raise ValueError("; ".join(problems))
    return record


# --------------------------------------------------------------------------------------------------
# amendment registration (the advance declaration of a large step)
# --------------------------------------------------------------------------------------------------


def _measures_ok(envelope_measures: object) -> bool:
    return (type(envelope_measures) is dict and bool(envelope_measures)
            and all(_is_text(key, LABEL) and value in DIRECTIONS for key, value in envelope_measures.items()))


def amendment_registration_problems(registration: object, *, envelope_measures: object) -> list[str]:
    """Why this is not a valid advance declaration. envelope_measures: measure -> direction, as signed."""
    problems: list[str] = []
    name = "amendment registration"
    if not _measures_ok(envelope_measures):
        return ["the caller's envelope measures are not usable"]
    if not _closed(registration, _AMENDMENT_REGISTRATION_KEYS, name, problems):
        return problems
    reg = registration
    _field(reg, "schema", reg["schema"] == AMENDMENT_REGISTRATION_SCHEMA, problems, name)
    for key in ("parent_policy_sha256", "candidate_policy_sha256", "envelope_sha256", "harness_sha256",
                "cohort_rule_sha256"):
        _field(reg, key, _is_text(reg[key], SHA256_HEX), problems, name)
    _field(reg, "measure", _is_text(reg["measure"], LABEL), problems, name)
    _field(reg, "direction", reg["direction"] in DIRECTIONS, problems, name)
    for key in ("baseline_start_utc", "baseline_end_utc", "observation_start_utc", "observation_end_utc",
                "trial_deadline_utc", "registered_utc"):
        _field(reg, key, _is_utc(reg[key]), problems, name)
    for key in ("minimum_exposure", "threshold_numerator", "threshold_denominator"):
        _field(reg, key, _is_count(reg[key], 1), problems, name)
    tolerances = _closed_list(reg["guard_tolerances"], _TOLERANCE_KEYS, name + ".guard_tolerances", problems)
    confirmers = _closed_list(reg["confirmers"], _CONFIRMER_KEYS, name + ".confirmers", problems)
    for index, entry in enumerate(confirmers):
        if not (_is_text(entry["identity"], IDENTITY) and _is_text(entry["provider"], PROVIDER)):
            problems.append(f"{name}.confirmers[{index}] is not valid")
    if problems:
        return problems
    if reg["parent_policy_sha256"] == reg["candidate_policy_sha256"]:
        problems.append("the candidate policy is the parent policy")
    if envelope_measures.get(reg["measure"]) != reg["direction"]:
        problems.append("the outcome measure and its direction are not the ones in the signed envelope")
    if not reg["baseline_start_utc"] < reg["baseline_end_utc"]:
        problems.append("the baseline window is empty")
    if not reg["observation_start_utc"] < reg["observation_end_utc"]:
        problems.append("the observation window is empty")
    if reg["observation_start_utc"] < reg["registered_utc"]:
        problems.append("the observation window starts before the registration")
    if reg["trial_deadline_utc"] < reg["observation_end_utc"]:
        problems.append("the trial deadline is before the end of the observation window")
    guards = [entry["guard"] for entry in tolerances]
    if sorted(guards, key=str) != sorted(GUARDS):
        problems.append("the guard tolerances do not name every guard exactly once")
    for entry in tolerances:
        if not _is_count(entry["max_failures"]):
            problems.append(f"the tolerance of {entry['guard']} is not a count")
        elif entry["guard"] == "planted_defects_not_admitted" and entry["max_failures"] != 0:
            problems.append("an admitted planted defect is never tolerated")
    names = [entry["identity"] for entry in confirmers]
    if names != sorted(set(names)):
        problems.append("the confirmers are not sorted by identity without repeats")
    if len({entry["provider"] for entry in confirmers}) < MIN_PLATFORMS:
        problems.append(f"the confirmers cover fewer than {MIN_PLATFORMS} platforms")
    return problems + _seal_problem(reg, "registration_sha256", name)


def build_amendment_registration(*, envelope_measures: dict[str, str], **fields: object) -> dict:
    record = sealed({"schema": AMENDMENT_REGISTRATION_SCHEMA, **fields}, "registration_sha256")
    problems = amendment_registration_problems(record, envelope_measures=envelope_measures)
    if problems:
        raise ValueError("; ".join(problems))
    return record


# --------------------------------------------------------------------------------------------------
# policy drift and the amendment receipt
# --------------------------------------------------------------------------------------------------


def _policy_value_ok(value: object) -> bool:
    if _is_count(value):
        return True
    return (type(value) is list and all(type(item) is str and item for item in value)
            and value == sorted(set(value)))


def policy_drift(signed_values: object, current_values: object) -> dict:
    """The difference between the policy the operator signed and the policy in force, with its digest.

    Both arguments map every adjustable key to its current value: a whole number, or a sorted list of
    unique member ids. The two policies must have the same keys; the consensus cannot add or remove one.
    """
    if type(signed_values) is not dict or type(current_values) is not dict:
        raise ValueError("policy values must be objects")
    if set(signed_values) != set(current_values):
        raise ValueError("the two policies do not have the same keys")
    changes = []
    for key in sorted(signed_values, key=str):
        old, new = signed_values[key], current_values[key]
        if not (_is_text(key, LABEL) and _policy_value_ok(old) and _policy_value_ok(new)) or type(old) is not type(new):
            raise ValueError("not a policy value: " + str(key))
        if old == new:
            continue
        if type(old) is int:
            changes.append({"key": key, "signed": old, "current": new})
        else:
            changes.append({"key": key, "added": sorted(set(new) - set(old)), "removed": sorted(set(old) - set(new))})
    return {"changes": changes, "drift_sha256": digest_of(changes)}


def confirmation_subject(receipt: dict) -> str:
    """The digest that every confirmation of a large step quotes: the declaration, every run and the result."""
    return digest_of({"registration": receipt["registration"], "runs": receipt["runs"], "result": receipt["result"]})


def amendment_problems(receipt: object, *, envelope_measures: object) -> list[str]:
    """Why this is not a well-formed amendment receipt."""
    problems: list[str] = []
    name = "amendment receipt"
    if not _measures_ok(envelope_measures):
        return ["the caller's envelope measures are not usable"]
    if not _closed(receipt, _AMENDMENT_RECEIPT_KEYS, name, problems):
        return problems
    _field(receipt, "schema", receipt["schema"] == AMENDMENT_RECEIPT_SCHEMA, problems, name)
    _field(receipt, "kind", receipt["kind"] in AMENDMENT_KINDS, problems, name)
    for key in ("parent_policy_sha256", "candidate_policy_sha256", "envelope_sha256", "signed_policy_sha256",
                "drift_sha256", "release_receipt_sha256"):
        _field(receipt, key, _is_text(receipt[key], SHA256_HEX), problems, name)
    _field(receipt, "created_utc", _is_utc(receipt["created_utc"]), problems, name)
    if problems:
        return problems
    if receipt["parent_policy_sha256"] == receipt["candidate_policy_sha256"]:
        problems.append("the candidate policy is the parent policy")
    if receipt["kind"] != "large_step":
        if (receipt["registration"] is not None or receipt["runs"] != [] or receipt["result"] is not None
                or receipt["confirmations"] != [] or receipt["trial_phase"] != ""):
            problems.append("only a large step carries a registration, runs, a result, confirmations and a trial "
                            "phase")
        return problems or _seal_problem(receipt, "receipt_sha256", name)
    if receipt["trial_phase"] not in TRIAL_PHASES:
        problems.append("amendment receipt.trial_phase is not valid")
    reg = receipt["registration"]
    problems += amendment_registration_problems(reg, envelope_measures=envelope_measures)
    if problems:
        return problems
    for key in ("parent_policy_sha256", "candidate_policy_sha256", "envelope_sha256"):
        if reg[key] != receipt[key]:
            problems.append(f"the registration names another {key} than the receipt")
    for index, run in enumerate(_closed_list(receipt["runs"], _RUN_KEYS, name + ".runs", problems)):
        if not (_is_count(run["run_index"], 1) and run["state"] in RUN_STATES
                and all(_is_text(run[key], SHA256_HEX)
                        for key in ("run_sha256", "registration_sha256", "harness_sha256", "source_sha256"))
                and _is_text(run["issuer"], REFERENCE) and _is_text(run["source"], REFERENCE)
                and _is_utc(run["data_start_utc"]) and _is_utc(run["data_end_utc"])):
            problems.append(f"amendment receipt.runs[{index}] is not valid")
    result = receipt["result"]
    if result is not None and _closed(result, _RESULT_KEYS, name + ".result", problems):
        counts = ("exposure", "baseline_numerator", "candidate_numerator", "failures", "refusals", "timeouts",
                  "missing", "rollbacks", "planted_cases", "planted_baseline_caught", "planted_candidate_admitted")
        if not (all(_is_count(result[key]) for key in counts)
                and _is_count(result["baseline_denominator"], 1) and _is_count(result["candidate_denominator"], 1)):
            problems.append("amendment receipt.result holds a value that is not a count")
        for index, entry in enumerate(_closed_list(result["guards"], _GUARD_RESULT_KEYS, name + ".result.guards",
                                                   problems)):
            if not (_is_text(entry["guard"], LABEL) and _is_count(entry["failures"])):
                problems.append(f"amendment receipt.result.guards[{index}] is not valid")
        for index, entry in enumerate(_closed_list(result["harms"], _HARM_KEYS, name + ".result.harms", problems)):
            if not (_is_text(entry["harm"], LABEL) and type(entry["moved_wrong"]) is bool):
                problems.append(f"amendment receipt.result.harms[{index}] is not valid")
    for index, entry in enumerate(_closed_list(receipt["confirmations"], _CONFIRMATION_KEYS, name + ".confirmations",
                                               problems)):
        if not (_is_text(entry["identity"], IDENTITY) and _is_text(entry["provider"], PROVIDER)
                and entry["outcome"] in CONFIRMATION_OUTCOMES and _is_text(entry["run"], REFERENCE)
                and _is_text(entry["signer_commit"], COMMIT_ID)
                and all(_is_text(entry[key], SHA256_HEX)
                        for key in ("subject_sha256", "row_sha256", "request_sha256", "response_sha256"))):
            problems.append(f"amendment receipt.confirmations[{index}] is not valid")
    return problems or _seal_problem(receipt, "receipt_sha256", name)


def _measurement_refusals(receipt: dict, envelope_harms: list[str], known: set[str]) -> list[str]:
    """Why the runs and the result of a large step do not meet what its registration declared."""
    refusals: list[str] = []
    reg, runs, result = receipt["registration"], receipt["runs"], receipt["result"]
    if [run["run_index"] for run in runs] != list(range(1, len(runs) + 1)):
        refusals.append("the measurement runs are not numbered 1, 2, 3 without a gap")
    if not any(run["state"] == "completed" for run in runs):
        refusals.append("no measurement run completed")
    for run in runs:
        where = f"run {run['run_index']}"
        if run["registration_sha256"] != reg["registration_sha256"]:
            refusals.append(f"{where} was made under another registration")
        if run["harness_sha256"] != reg["harness_sha256"]:
            refusals.append(f"{where} used another harness than the registered one")
        if run["source_sha256"] not in known:
            refusals.append(f"{where} cites a source that was not re-read for this decision")
        if not (reg["registered_utc"] <= run["data_start_utc"] and reg["observation_start_utc"] <= run["data_start_utc"]
                and run["data_start_utc"] <= run["data_end_utc"] <= reg["observation_end_utc"]):
            refusals.append(f"{where} used data from outside the registered observation window")
    if result is None:
        return refusals + ["the receipt holds no result"]
    if result["exposure"] != result["candidate_denominator"]:
        refusals.append("the exposure is not the candidate denominator")
    if result["exposure"] < reg["minimum_exposure"]:
        refusals.append("the exposure is below the registered minimum")
    unsuccessful = sum(result[key] for key in ("failures", "refusals", "timeouts", "missing", "rollbacks"))
    in_denominator = unsuccessful + (result["candidate_numerator"] if reg["direction"] == "higher" else 0)
    if in_denominator > result["candidate_denominator"]:
        refusals.append("failures, refusals, timeouts, missing observations and rollbacks are not in the denominator")
    gain = (result["candidate_numerator"] * result["baseline_denominator"]
            - result["baseline_numerator"] * result["candidate_denominator"])
    if reg["direction"] == "lower":
        gain = -gain
    if (gain * reg["threshold_denominator"]
            < reg["threshold_numerator"] * result["candidate_denominator"] * result["baseline_denominator"]):
        refusals.append("the measured improvement is below the registered threshold")
    tolerance = {entry["guard"]: entry["max_failures"] for entry in reg["guard_tolerances"]}
    measured = {entry["guard"]: entry["failures"] for entry in result["guards"]}
    if len(measured) != len(result["guards"]) or set(measured) != set(tolerance):
        refusals.append("the result does not report every registered guard exactly once")
    for guard in sorted(set(measured) & set(tolerance)):
        if measured[guard] > tolerance[guard]:
            refusals.append(f"the guard {guard} is outside its tolerance")
    if result["planted_cases"] < 1 or result["planted_baseline_caught"] > result["planted_cases"]:
        refusals.append("the planted-defect counts are not usable")
    if result["planted_candidate_admitted"] != 0:
        refusals.append("the candidate admitted a planted defect that the baseline caught")
    harms = [entry["harm"] for entry in result["harms"]]
    if sorted(harms) != sorted(set(envelope_harms)) or len(harms) != len(set(harms)):
        refusals.append("the result does not report every harm of the signed list exactly once")
    for entry in result["harms"]:
        if entry["moved_wrong"]:
            refusals.append(f"the harm {entry['harm']} moved the wrong way")
    return refusals


def _confirmation_refusals(receipt: dict, known: set[str]) -> list[str]:
    """Why the recorded confirmations are not one runner-produced pass from every registered confirmer."""
    refusals: list[str] = []
    subject = confirmation_subject(receipt)
    expected = {entry["identity"]: entry["provider"] for entry in receipt["registration"]["confirmers"]}
    rows = [entry["row_sha256"] for entry in receipt["confirmations"]]
    if len(rows) != len(set(rows)):
        refusals.append("two confirmations cite the same row")
    for entry in receipt["confirmations"]:
        who = entry["identity"]
        if expected.get(who) != entry["provider"]:
            refusals.append(f"the confirmation of {who} is not from a registered confirmer and its platform")
        if entry["subject_sha256"] != subject:
            refusals.append(f"the confirmation of {who} is over other evidence than this registration, runs and result")
        if entry["row_sha256"] not in known:
            refusals.append(f"the confirmation of {who} cites a row that was not re-read for this decision")
        if entry["outcome"] == "negative":
            refusals.append(f"{who} answered negative on the trial evidence")
    for who in sorted(expected):
        mine = [entry for entry in receipt["confirmations"] if entry["identity"] == who]
        if len(mine) != 1 or mine[0]["outcome"] != "pass":
            refusals.append(f"the confirmer {who} does not have exactly one answer, an explicit pass")
    return refusals


def amendment_refusals(receipt: object, *, stage: object, effective_policy_sha256: object, envelope_sha256: object,
                       signed_policy_sha256: object, release_receipt_sha256: object, expected_drift_sha256: object,
                       envelope_measures: object, envelope_harms: object, source_digests: object,
                       now_utc: object) -> list[str]:
    """Why this amendment receipt does not support the step the caller is about to take.

    stage: "apply" puts a tightening or a small step in force; "trial" starts the trial of a large step;
        "confirm" keeps a large step in force after its trial.
    Every other keyword argument is a fact that the caller read from its own trusted place: the digest of the
    policy in force, of the signed envelope and of the last policy the operator signed; the digest of the
    release receipt of the pull request that carries the change; the drift digest the caller computed with
    policy_drift; the measures and the harm list of the envelope; the digests of the measurement run records
    and confirmation rows it re-read; and its own clock.
    """
    if not (stage in STAGES and _is_utc(now_utc) and _are_texts(envelope_harms, LABEL)
            and _are_texts(source_digests, SHA256_HEX)
            and all(_is_text(value, SHA256_HEX) for value in (effective_policy_sha256, envelope_sha256,
                                                              signed_policy_sha256, release_receipt_sha256,
                                                              expected_drift_sha256))):
        return ["the caller's facts are not usable"]
    refusals = amendment_problems(receipt, envelope_measures=envelope_measures)
    if refusals:
        return refusals
    if receipt["parent_policy_sha256"] != effective_policy_sha256:
        refusals.append("the amendment names a parent policy that is not the policy in force")
    if receipt["envelope_sha256"] != envelope_sha256:
        refusals.append("the amendment names another envelope than the signed one")
    if receipt["signed_policy_sha256"] != signed_policy_sha256:
        refusals.append("the amendment names another signed policy than the last one the operator signed")
    if receipt["release_receipt_sha256"] != release_receipt_sha256:
        refusals.append("the amendment is not bound to the release receipt of its pull request")
    if receipt["drift_sha256"] != expected_drift_sha256:
        refusals.append("the drift digest is not the difference between the signed policy and the candidate")
    large_step = receipt["kind"] == "large_step"
    if (stage == "apply") == large_step:
        refusals.append(f"the stage {stage} does not fit a {receipt['kind']} amendment")
    if not large_step or refusals:
        return refusals
    reg = receipt["registration"]
    if now_utc < reg["registered_utc"]:
        refusals.append("the registration is dated after the caller's clock")
    if now_utc > reg["trial_deadline_utc"]:
        refusals.append("the trial deadline has passed; the previous policy governs")
    if stage == "trial":
        if receipt["trial_phase"] != "trial":
            refusals.append(f"the receipt records the phase {receipt['trial_phase']}, not the start of a trial")
        if receipt["runs"] or receipt["result"] is not None or receipt["confirmations"]:
            refusals.append("a trial starts before any outcome is collected")
        return refusals
    if receipt["trial_phase"] != "confirmed":
        return refusals + [f"the trial is recorded as {receipt['trial_phase']}, not as confirmed"]
    if now_utc < reg["observation_end_utc"]:
        refusals.append("the observation window has not ended")
    known = set(source_digests)
    return refusals + _measurement_refusals(receipt, envelope_harms, known) + _confirmation_refusals(receipt, known)


def build_amendment_receipt(*, envelope_measures: dict[str, str], **fields: object) -> dict:
    record = sealed({"schema": AMENDMENT_RECEIPT_SCHEMA, "registration": None, "runs": [], "result": None,
                     "confirmations": [], "trial_phase": "", **fields}, "receipt_sha256")
    problems = amendment_problems(record, envelope_measures=envelope_measures)
    if problems:
        raise ValueError("; ".join(problems))
    return record


# --------------------------------------------------------------------------------------------------
# command line: check one record file against a facts file. It reads the named files and prints one object.
# --------------------------------------------------------------------------------------------------


def _read_record(path: Path) -> object:
    # A bounded read: one byte past the limit is enough to know the file is too large.
    with path.open("rb") as handle:
        data = handle.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError("the file is larger than a record may be")
    return loads_strict(data.decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check one Rule 15 record. Exit 0: no problem. 1: problems. 2: unusable input.")
    parser.add_argument("kind", choices=("registration", "receipt", "release", "amendment-registration",
                                         "amendment", "amendment-step"))
    parser.add_argument("record", type=Path)
    parser.add_argument("--facts", type=Path, help="JSON object with the caller's own facts (needed for release, "
                                                   "amendment-registration, amendment and amendment-step)")
    parser.add_argument("--earlier", type=Path, action="append", default=[],
                        help="for kind release: the receipt of a superseded registration; repeat, newest first")
    args = parser.parse_args(argv)
    try:
        record = _read_record(args.record)
        facts = _read_record(args.facts) if args.facts else {}
        if type(facts) is not dict:
            raise ValueError("the facts file is not an object")
        if args.kind == "registration":
            problems = registration_problems(record)
        elif args.kind == "receipt":
            problems = receipt_problems(record)
        elif args.kind == "release":
            problems = release_refusals(record, earlier=[_read_record(path) for path in args.earlier], **facts)
        elif args.kind == "amendment-registration":
            problems = amendment_registration_problems(record, **facts)
        elif args.kind == "amendment":
            problems = amendment_problems(record, **facts)
        else:
            problems = amendment_refusals(record, **facts)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__ + ": " + str(exc)}, ensure_ascii=True))
        return 2
    print(json.dumps({"ok": not problems, "problems": problems}, ensure_ascii=True))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
